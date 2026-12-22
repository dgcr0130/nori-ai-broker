import asyncio
import logging
import re
import secrets
import socket
import sqlite3
import ssl
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from queue import Queue
from threading import Event, Thread
from time import monotonic, sleep
from types import FunctionType, MethodType, SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from nori_ai_broker import model_receiver
from nori_ai_broker.json_codec import decode_base64url, read_json
from nori_ai_broker.model_contract import canonical, fingerprint, proof_time, verify_proof
from nori_ai_broker.model_egress import _terminal
from nori_ai_broker.model_receiver import CallBinding, ModelReceiver, ReceiverConfig, create_app

GROUP = "gpu-test"
MODEL = "isolated-model"
PATH = "/qwen/v1/chat/completions"
CONTROL_PATH = f"/nori-control/v1/groups/{GROUP}"
INTERVAL = 1


@contextmanager
def live_server(app, cert, key, *, listener=None):
    if listener is not None:
        with _serve(app, cert, key, listener) as port:
            yield port
        return
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        with _serve(app, cert, key, listener) as port:
            yield port


@contextmanager
def _serve(app, cert, key, listener):
    listener.listen()
    port = listener.getsockname()[1]
    # 종료 유예가 끝나면 진행 중인 상류 관측도 취소되어 원장에 미종결 행이 남습니다.
    server = uvicorn.Server(uvicorn.Config(
        app, ssl_certfile=cert, ssl_keyfile=key, access_log=False, timeout_graceful_shutdown=1,
    ))
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = monotonic() + 5
        while not server.started and thread.is_alive() and monotonic() < deadline:
            sleep(0.02)
        assert server.started
        yield port
    finally:
        server.should_exit = True
        thread.join(5)
        assert not thread.is_alive()


class Upstream:
    def __init__(self, port):
        self.requests = []
        self.arrived = Event()
        self.allow = Event()
        self.allow.set()
        self.mode = "complete"
        self.chat_content = "{}"
        self.token = secrets.token_urlsafe(32)
        self.written = []
        # 엔진 실행·대기 지표와 배출 조회 응답입니다.
        self.probe = "vllm-metrics"
        self.running = 0
        self.waiting = 0
        self.probe_status = 200
        self.probe_body = None
        self.probe_bearer = False
        self.probes = []
        self.call_gates = {}
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                authorized = self.headers.get("Authorization") == f"Bearer {upstream.token}"
                upstream.probes.append((self.path, authorized))
                status, result = upstream.probe_response(self.path, authorized)
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(result)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(result)

            def do_POST(self):
                assert self.headers["Authorization"] == f"Bearer {upstream.token}"
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                upstream.requests.append((self.path, self.headers["X-Request-Id"], raw))
                upstream.arrived.set()
                upstream.call_gates.get(self.headers["X-Request-Id"], upstream.allow).wait(10)
                data = read_json(raw)
                if self.path.endswith("/embeddings"):
                    value = {"model": data["model"], "data": [
                        {"index": index, "embedding": [1.0, 0.0]} for index, _ in enumerate(data["input"])
                    ]}
                else:
                    value = {
                        "model": data["model"],
                        "choices": [{"finish_reason": "stop",
                                     "message": {"role": "assistant", "content": upstream.chat_content}}],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 4},
                    }
                result = canonical(value)
                mode = upstream.mode
                if mode == "truncated":
                    result = result[:-1]
                elif mode == "invalid":
                    result = b'{"unexpected":"diagnostic-private-response"}'
                upstream.written.append(result)
                try:
                    self.send_response(500 if mode == "error" else 200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(result) + (mode == "truncated")))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(result)
                except ConnectionError:
                    self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)

    def probe_response(self, path, authorized):
        if self.probe_bearer and not authorized:
            return 401, b"unauthorized"
        if self.probe_status != 200 or self.probe_body is not None:
            return self.probe_status, self.probe_body or b""
        if self.probe == "llama-slots" and path == "/slots":
            return 200, canonical([{"id": slot, "is_processing": slot < self.running} for slot in range(2)])
        if self.probe == "llama-metrics" and path == "/metrics":
            return 200, (
                "# TYPE llamacpp:requests_processing gauge\n"
                f"llamacpp:requests_processing {self.running}\nllamacpp:requests_deferred {self.waiting}\n"
            ).encode("ascii")
        if self.probe == "vllm-metrics" and path == "/metrics":
            labels = f'{{engine="0",model_name="{MODEL}"}}'
            return 200, (
                "# HELP vllm:num_requests_running Number of requests in model execution batches.\n"
                f"vllm:num_requests_running{labels} {float(self.running)}\n"
                f"vllm:num_requests_waiting{labels} {float(self.waiting)}\n"
            ).encode("ascii")
        return 404, b""

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.allow.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


class ReceiverTest:
    def __init__(self, path, upstream, *, base_url="https://receiver.test:8443", secondary=None):
        self.state = path / "ledger.sqlite3"
        self.config = ReceiverConfig.model_validate({
            "base_url": base_url,
            "groups": {GROUP: {"physical_identity": GROUP, "limit": 1, "control_credential": "controller"}},
            "endpoints": {"qwen": {
                "group": GROUP, "server_identity": "server-qwen", "credential": "qwen",
                "upstream_url": upstream.url, "upstream_credential": "provider.1",
                "operations": {"chat/completions": [MODEL], "embeddings": [MODEL]}, "timeout_seconds": 5,
            }},
            "sender_generations": [1, 2, 3],
        })
        self.send_dir, self.control_dir, self.upstream_dir = (path / name for name in ("send", "control", "upstream"))
        for directory in (self.send_dir, self.control_dir, self.upstream_dir):
            directory.mkdir()
        (self.upstream_dir / "provider.1").write_text(upstream.token, encoding="ascii")
        self.sender = {generation: secrets.token_urlsafe(32) for generation in (1, 2, 3)}
        for generation, token in self.sender.items():
            (self.send_dir / f"qwen.{generation}").write_text(token, encoding="ascii")
        self.secondary_sender = {}
        if secondary is not None:
            raw = self.config.model_dump()
            raw["endpoints"]["bge"] = {
                **raw["endpoints"]["qwen"], "server_identity": "server-bge", "credential": "bge",
                "upstream_url": secondary.url, "upstream_credential": "provider.2", "drain_probe": "vllm-metrics",
            }
            self.config = ReceiverConfig.model_validate(raw)
            (self.upstream_dir / "provider.2").write_text(secondary.token, encoding="ascii")
            self.secondary_sender = {generation: secrets.token_urlsafe(32) for generation in (1, 2, 3)}
            for generation, token in self.secondary_sender.items():
                (self.send_dir / f"bge.{generation}").write_text(token, encoding="ascii")
        self.controller = secrets.token_urlsafe(32)
        (self.control_dir / "controller").write_text(self.controller, encoding="ascii")
        self.signing_key = Ed25519PrivateKey.generate()
        self.key = self.new_receiver().public_key
        self.new_receiver().ledger.initialize(self.config.groups)

        self.cert_path, self.cert_key_path = str(path / "tls.crt"), str(path / "tls.key")
        tls_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "수신 경계 격리 시험")])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(tls_key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
            .sign(tls_key, hashes.SHA256())
        )
        (path / "tls.crt").write_bytes(cert.public_bytes(Encoding.PEM))
        (path / "tls.key").write_bytes(tls_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
        self.verify = ssl.create_default_context(cafile=self.cert_path)

    def new_receiver(self):
        return ModelReceiver(
            self.config, self.state, self.send_dir, self.control_dir, self.upstream_dir, self.signing_key,
        )

    @contextmanager
    def run(self, instance=None, *, listener=None):
        app = create_app(self.new_receiver() if instance is None else instance)
        with live_server(app, self.cert_path, self.cert_key_path, listener=listener) as port:
            with httpx.Client(
                base_url=f"https://127.0.0.1:{port}", verify=self.verify, trust_env=False, timeout=10,
            ) as client:
                yield client, port

    def call(self, generation=1, *, endpoint="qwen"):
        body = {"model": MODEL, "stream": False, "n": 1, "messages": [{"role": "user", "content": "시험"}]}
        binding = {
            "group": GROUP, "generation": generation, "sender": f"{GROUP}:{generation}", "call_id": str(uuid4()),
            "attempt": 1, "ownership": 1, "digest": fingerprint({"path": "/chat/completions", "body": body}),
            "deadline": (datetime.now(UTC) + timedelta(seconds=20)).isoformat(),
        }
        sender = self.sender if endpoint == "qwen" else self.secondary_sender
        headers = {
            "Content-Type": "application/json", "Authorization": f"Bearer {sender[generation]}",
            "X-Nori-Group": GROUP, "X-Nori-Generation": str(generation), "X-Nori-Call": binding["call_id"],
            "X-Nori-Attempt": "1", "X-Nori-Ownership": "1", "X-Nori-Digest": binding["digest"],
            "X-Nori-Deadline": binding["deadline"],
        }
        return binding, headers, canonical(body)

    def control(self, client, operation, body, token=None):
        return client.post(
            f"{CONTROL_PATH}/{operation}", json=body, headers={"Authorization": f"Bearer {token or self.controller}"},
        )

    def terminal(self, client, call, **updates):
        path = f"calls/{call['call_id']}/{call['attempt']}"
        return self.control(client, path, {**call, **updates})

    def reconfigure(self, endpoint, **settings):
        # 이미 초기화한 원장은 그대로 두고 다음 수신기 기동의 구성만 바꿉니다.
        raw = self.config.model_dump()
        raw["endpoints"]["qwen"].update(endpoint)
        raw.update(settings)
        self.config = ReceiverConfig.model_validate(raw)

    def drain(self, probe):
        self.reconfigure({"drain_probe": probe}, drain_interval_seconds=INTERVAL)

    def capacity(self, limit):
        raw = self.config.model_dump()
        raw["groups"][GROUP]["limit"] = limit
        self.config = ReceiverConfig.model_validate(raw)


@pytest.fixture
def receivers(tmp_path):
    with Upstream(0) as upstream:
        yield ReceiverTest(tmp_path, upstream), upstream


def runtime_for(receiver):
    return {
        "revision": "test", "registration_revision": "host", "running": 1, "waiting": 0,
        "systems": {"host": {"running": 1, "waiting": 0, "call_budget": 1, "routes": {"classification": ["qwen"]}}},
        "routing": {"method": "utilization"},
        "groups": {GROUP: {
            "physical_identity": GROUP, "limit": 1, "batch_turn": 1, "control_url": receiver.config.base_url,
            "controller_key": receiver.key, "control_credential": "controller",
        }},
        "pools": {"pool": {"group": GROUP, "server_identity": "server-qwen", "limit": 1}},
        "endpoints": {"qwen": {"url": receiver.config.base_url + "/qwen/v1", "pool": "pool", "limit": 1,
                               "credential": "qwen"}},
        "profiles": {"qwen": {
            "transport": "vllm-openai", "role": "classification", "model": MODEL, "endpoint": "qwen",
            "quality": "test", "timeout_seconds": 2, "tokenizer": "test", "input_tokens": 128,
            "output_tokens": 32, "evidence_tokens": 0, "context_tokens": 160, "template": "test",
            "template_token_overhead": 32, "prompt": "분류 시험", "output_schema": {"type": "object"},
        }},
    }


def test_exact_registration_and_receipt_survive_restart(receivers):
    receiver, upstream = receivers
    # 서명 조건(MR8)을 만족하는 구성입니다. 공용 구성은 배출 조회 없이 둡니다.
    receiver.drain("vllm-metrics")
    runtime = runtime_for(receiver)
    registration = receiver.new_receiver().registration(runtime)
    verify_proof(receiver.key, registration[GROUP], {
        "kind": "registration", "group": GROUP, "fingerprint": fingerprint(runtime),
        "one_shot": True, "generation_fence": True, "per_call_termination": True,
        "input_token_bound": "utf8_bytes_plus_registered_overhead",
    })
    runtime["endpoints"]["qwen"]["credential"] = "other"
    with pytest.raises(ValueError):
        receiver.new_receiver().registration(runtime)

    call, headers, body = receiver.call()
    started = datetime.now(UTC)
    with receiver.run() as (client, _):
        assert client.post(PATH, content=body, headers={**headers, "Authorization": f"Bearer {receiver.controller}"}).status_code == 403
        assert client.post(PATH, content=body + b" ", headers=headers).status_code == 400
        result = client.post(PATH, content=body, headers=headers)
        assert result.status_code == 200
        proof = read_json(decode_base64url(result.headers["X-Nori-Terminal"]))
        assert proof["body"]["response_sha256"] == sha256(result.content).hexdigest()
        approval = {**call, "group_id": GROUP, "consumed_at": started, "deadline": proof_time(call["deadline"])}
        assert _terminal(proof, receiver.key, approval, datetime.now(UTC))["state"] == "ended"
        assert client.post(PATH, content=body, headers=headers).status_code == 409
        assert receiver.terminal(client, call).json() == proof
        assert receiver.terminal(client, call, digest="0" * 64).status_code == 404
        assert receiver.control(client, "fence", {"generation": 1}, receiver.sender[1]).status_code == 403
    with receiver.run() as (client, _):
        assert client.post(PATH, content=body, headers=headers).status_code == 409
        assert receiver.terminal(client, call).json() == proof
    assert upstream.requests == [("/v1/chat/completions", call["call_id"], body)]


def test_fence_blocks_existing_new_and_queued_requests(receivers):
    receiver, upstream = receivers
    queued, queued_headers, queued_body = receiver.call()
    _, next_headers, next_body = receiver.call(2)
    with receiver.run() as (client, port):
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 409
        with receiver.verify.wrap_socket(socket.create_connection(("127.0.0.1", port)), server_hostname="127.0.0.1") as stream:
            stream.settimeout(5)
            with stream.makefile("rb") as response:
                stream.sendall(b"GET /health/ready HTTP/1.1\r\nHost: receiver\r\n\r\n")
                assert response.readline().startswith(b"HTTP/1.1 204")
                for line in response:
                    if line == b"\r\n":
                        break
                else:
                    pytest.fail("기존 TLS 연결의 응답 헤더가 닫혔습니다")
                headers = "".join(f"{name}: {value}\r\n" for name, value in queued_headers.items())
                prefix = f"POST {PATH} HTTP/1.1\r\nHost: receiver\r\nContent-Length: {len(queued_body)}\r\n{headers}\r\n"
                stream.sendall(prefix.encode("ascii") + queued_body[:1])
                fence = receiver.control(client, "fence", {"generation": 1}).json()
                stream.sendall(queued_body[1:])
                assert response.readline().startswith(b"HTTP/1.1 409")
        body = verify_proof(receiver.key, fence, {
            "kind": "fence", "group": GROUP, "generation": 1, "sender": f"{GROUP}:1",
            "new_connections_blocked": True, "existing_connections_blocked": True, "queued_sends_blocked": True,
        })
        assert receiver.control(client, "fence", {"generation": 1}).json() == fence
        assert client.post(PATH, content=queued_body, headers=queued_headers).status_code == 409
        not_started = receiver.terminal(client, queued).json()
        terminal = verify_proof(receiver.key, not_started, {
            **queued, "kind": "terminal", "sealed": True, "state": "not_started",
        })
        assert proof_time(terminal["observed_at"]) >= proof_time(body["effective_at"])
        assert upstream.requests == []
    with receiver.run() as (client, _):
        assert client.post(PATH, content=queued_body, headers=queued_headers).status_code == 409
        assert receiver.control(client, "fence", {"generation": 1}).json() == fence
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 200


def test_downstream_response_loss_preserves_exact_upstream_evidence(receivers):
    receiver, upstream = receivers
    upstream.allow.clear()
    call, headers, body = receiver.call()
    _, next_headers, next_body = receiver.call(2)
    with receiver.run() as (client, _), ThreadPoolExecutor() as executor:
        request = executor.submit(client.post, PATH, content=body, headers=headers, timeout=httpx.Timeout(5, read=0.35))
        try:
            assert upstream.arrived.wait(2)
            with pytest.raises(httpx.ReadTimeout):
                request.result(timeout=2)
            assert client.post(PATH, content=body, headers=headers).status_code == 409
            fence = receiver.control(client, "fence", {"generation": 1})
            assert fence.status_code == 200
            assert receiver.terminal(client, call).status_code == 409
            assert client.post(PATH, content=next_body, headers=next_headers).status_code == 409
            assert upstream.requests == [("/v1/chat/completions", call["call_id"], body)]
        finally:
            upstream.allow.set()
        deadline = monotonic() + 2
        while (proof := receiver.terminal(client, call)).status_code == 409 and monotonic() < deadline:
            sleep(0.02)
        assert proof.status_code == 200
        verify_proof(receiver.key, proof.json(), {**call, "kind": "terminal", "sealed": True, "state": "ended"})
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 200


@pytest.mark.parametrize(("failure", "phase", "status"), [
    ("error", "response_headers", 500),
    ("timeout", "await_headers", None),
])
def test_incomplete_upstream_cannot_release_after_restart(receivers, caplog, failure, phase, status):
    receiver, upstream = receivers
    upstream.mode = failure
    if failure == "timeout":
        upstream.allow.clear()
    call, headers, body = receiver.call()
    _, next_headers, next_body = receiver.call(2)
    with receiver.run() as (client, _):
        result = client.post(PATH, content=body, headers=headers)
        assert result.status_code == 502
        assert "X-Nori-Terminal" not in result.headers
        diagnostics = [record.getMessage() for record in caplog.records if record.name == "nori_ai_broker.model_receiver"]
        assert len(diagnostics) == 1
        assert f"call_id={call['call_id']} attempt=1 endpoint=qwen phase={phase} upstream_status={status}" in diagnostics[0]
        assert upstream.token not in diagnostics[0] and "diagnostic-private-response" not in diagnostics[0]
        assert receiver.control(client, "fence", {"generation": 1}).status_code == 200
    upstream.allow.set()
    with receiver.run() as (client, _):
        assert receiver.terminal(client, call).status_code == 409
        assert client.post(PATH, content=body, headers=headers).status_code == 409
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 409
        assert receiver.control(client, "fence", {"generation": 2}).status_code == 409
    assert upstream.requests == [("/v1/chat/completions", call["call_id"], body)]


def _proof(result):
    return read_json(decode_base64url(result.headers["X-Nori-Terminal"]))


def _approval(call, started):
    return {**call, "group_id": GROUP, "consumed_at": started, "deadline": proof_time(call["deadline"])}


def _receiver_logs(caplog):
    return [record.getMessage() for record in caplog.records if record.name == "nori_ai_broker.model_receiver"]


def _with_globals(function, **overrides):
    # 다른 수신기·집행기와 이벤트 루프에는 시험 시계가 전파되지 않게 합니다.
    return FunctionType(function.__code__, {**function.__globals__, **overrides},
                        function.__name__, function.__defaults__, function.__closure__)


class DrainClock:
    interval = timedelta(seconds=INTERVAL)

    def __init__(self, instance, start=None):
        self.now = start or datetime.now(UTC)
        self.booted_at = self.now
        self._barriers = Queue()
        clock = SimpleNamespace(now=lambda tz: self.now.astimezone(tz))
        instance.drain = MethodType(_with_globals(
            type(instance).drain, asyncio=SimpleNamespace(sleep=self._sleep, to_thread=asyncio.to_thread), datetime=clock,
        ), instance)
        instance.observe = MethodType(_with_globals(type(instance).observe, datetime=clock), instance)
        instance.ledger._group = _with_globals(type(instance.ledger)._group, datetime=clock)

    async def _sleep(self, seconds):
        assert seconds == INTERVAL
        loop = asyncio.get_running_loop()
        ticket = loop.create_future()
        self._barriers.put((loop, ticket))
        await ticket

    def synchronize(self):
        self._loop, self._ticket = self._barriers.get(timeout=8)

    def tick(self, observed_at):
        assert observed_at >= self.now
        self.now = observed_at
        self._loop.call_soon_threadsafe(self._ticket.set_result, None)
        # 다음 대기에 도달하면 조회 응답과 그에 따른 SQLite 커밋이 끝났습니다.
        self.synchronize()


def _drained(receiver, result, call, started, *, since, first_idle, second_idle):
    assert result.status_code == 200, "두 번째 유휴 관측 및 3D 상한까지 배출 증거가 필요합니다"
    terminal = verify_proof(receiver.key, result.json(), {
        **call, "kind": "terminal", "sealed": True, "state": "ended", "outcome": "pool_drained",
    })
    assert terminal["upstream_status"] is None and terminal["response_sha256"] is None
    assert terminal["ended_at"] == terminal["observed_at"]
    assert _terminal(result.json(), receiver.key, _approval(call, started), second_idle) == terminal
    observed = proof_time(terminal["observed_at"])
    assert first_idle >= since + DrainClock.interval
    assert observed == second_idle and observed >= first_idle + DrainClock.interval
    assert observed <= since + 3 * DrainClock.interval
    return terminal


@pytest.mark.parametrize(("failure", "phase", "outcome"), [
    ("truncated", "response_body", "truncated"),
    ("invalid", "response_contract", "contract_invalid"),
])
def test_upstream_failure_after_success_headers_records_terminal(receivers, caplog, failure, phase, outcome):
    receiver, upstream = receivers
    upstream.mode = failure
    call, headers, body = receiver.call()
    next_call, next_headers, next_body = receiver.call()
    started = datetime.now(UTC)
    with receiver.run() as (client, _):
        result = client.post(PATH, content=body, headers=headers)
        assert result.status_code == 502
        proof = _proof(result)
        terminal = verify_proof(receiver.key, proof, {
            **call, "kind": "terminal", "sealed": True, "state": "ended", "outcome": outcome, "upstream_status": 200,
        })
        # 절단 응답은 전송 계층이 넘겨준 바이트까지의 해시이므로 형식만, 계약 위반은 전체 본문의 해시를 확인합니다.
        assert re.fullmatch(r"[0-9a-f]{64}", terminal["response_sha256"])
        if failure == "invalid":
            assert terminal["response_sha256"] == sha256(upstream.written[0]).hexdigest()
        assert _terminal(proof, receiver.key, _approval(call, started), datetime.now(UTC)) == terminal
        diagnostics = _receiver_logs(caplog)
        assert len(diagnostics) == 1
        assert f"phase={phase} upstream_status=200" in diagnostics[0] and f"outcome={outcome}" in diagnostics[0]
        assert upstream.token not in diagnostics[0] and "diagnostic-private-response" not in diagnostics[0]
    upstream.mode = "complete"
    with receiver.run() as (client, _):
        assert receiver.terminal(client, call).json() == proof
        assert client.post(PATH, content=body, headers=headers).status_code == 409
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 200
    assert [request[1] for request in upstream.requests] == [call["call_id"], next_call["call_id"]]


def test_upstream_unreachable_records_terminal(receivers, caplog):
    receiver, upstream = receivers
    port = upstream.server.server_port
    upstream.server.shutdown()
    upstream.server.server_close()
    call, headers, body = receiver.call()
    next_call, next_headers, next_body = receiver.call()
    with receiver.run() as (client, _):
        result = client.post(PATH, content=body, headers=headers)
        assert result.status_code == 502
        terminal = verify_proof(receiver.key, _proof(result), {
            **call, "kind": "terminal", "sealed": True, "state": "ended", "outcome": "upstream_unreachable",
        })
        assert terminal["upstream_status"] is None and terminal["response_sha256"] is None
        diagnostics = _receiver_logs(caplog)
        assert len(diagnostics) == 1
        assert "phase=await_headers upstream_status=None" in diagnostics[0]
        assert "outcome=upstream_unreachable" in diagnostics[0]
        with Upstream(port) as revived:
            revived.token = upstream.token
            assert client.post(PATH, content=next_body, headers=next_headers).status_code == 200
        assert revived.requests == [("/v1/chat/completions", next_call["call_id"], next_body)]
    assert upstream.requests == []


def test_terminal_query_distinguishes_pending_and_unknown(receivers):
    receiver, upstream = receivers
    upstream.allow.clear()
    call, headers, body = receiver.call()
    unsent, _, _ = receiver.call()
    with receiver.run() as (client, _), ThreadPoolExecutor() as executor:
        request = executor.submit(client.post, PATH, content=body, headers=headers)
        try:
            assert upstream.arrived.wait(2)
            assert receiver.terminal(client, call).status_code == 409
            assert receiver.terminal(client, unsent).status_code == 404
            assert receiver.control(client, "fence", {"generation": 1}).status_code == 200
            assert receiver.terminal(client, call).status_code == 409
            verify_proof(receiver.key, receiver.terminal(client, unsent).json(), {
                **unsent, "kind": "terminal", "sealed": True, "state": "not_started",
            })
        finally:
            upstream.allow.set()
        assert request.result(timeout=5).status_code == 200
        assert receiver.terminal(client, call).json()["body"]["state"] == "ended"


@pytest.mark.parametrize(("failure", "phase"), [("silent", "await_headers"), ("error", "response_headers")])
def test_detached_call_settles_after_isolated_drain(receivers, caplog, failure, phase):
    receiver, upstream = receivers
    caplog.set_level(logging.INFO, logger="nori_ai_broker.model_receiver")
    receiver.drain("vllm-metrics")
    if failure == "silent":
        receiver.reconfigure({"timeout_seconds": 1})
        upstream.allow.clear()
    else:
        upstream.mode = "error"
    upstream.running = 1
    call, headers, body = receiver.call()
    next_call, next_headers, next_body = receiver.call()
    started = datetime.now(UTC)
    instance = receiver.new_receiver()
    clock = DrainClock(instance)
    with receiver.run(instance) as (client, _):
        clock.synchronize()
        result = client.post(PATH, content=body, headers=headers)
        assert result.status_code == 502 and "X-Nori-Terminal" not in result.headers
        assert f"phase={phase}" in _receiver_logs(caplog)[0]
        detached = instance.detached[call["call_id"], call["attempt"]]
        interval = clock.interval
        clock.tick(detached + interval)
        assert receiver.terminal(client, call).status_code == 409
        assert client.post(PATH, content=body, headers=headers).status_code == 409
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 409
        assert len(upstream.requests) == 1
        upstream.running = 0
        for index, interruption in enumerate(("probe_error", "busy", "active"), start=1):
            first = detached + (2 * index) * interval
            clock.tick(first)
            assert receiver.terminal(client, call).status_code == 409
            if interruption == "probe_error":
                upstream.probe_status = 500
            elif interruption == "busy":
                upstream.waiting = 1
            else:
                instance.active["another-observation", 1] = "qwen"
            clock.tick(first + interval)
            assert receiver.terminal(client, call).status_code == 409
            upstream.probe_status, upstream.waiting = 200, 0
            if interruption == "active":
                del instance.active["another-observation", 1]
        since = first + interval
        _drain_at_boundary(receiver, clock, client, call, started, since)
        assert "drain_settled endpoint=qwen calls=1" in _receiver_logs(caplog)
        upstream.mode = "complete"
        upstream.allow.set()
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 200
    assert [request[1] for request in upstream.requests] == [call["call_id"], next_call["call_id"]]


def test_restart_detached_call_settles_after_drain(receivers):
    receiver, upstream = receivers
    receiver.drain("vllm-metrics")
    upstream.allow.clear()
    upstream.running = 1
    call, headers, body = receiver.call()
    next_call, next_headers, next_body = receiver.call()
    started = datetime.now(UTC)
    with ThreadPoolExecutor() as executor:
        with receiver.run() as (client, _):
            request = executor.submit(client.post, PATH, content=body, headers=headers)
            assert upstream.arrived.wait(2)
        # 상류 처리 중 수신기가 종료되어 이 호출의 관측이 끊깁니다.
        request.exception(timeout=10)
    with closing(sqlite3.connect(receiver.state)) as db:
        assert db.execute("SELECT call_id, terminal FROM receiver_call").fetchall() == [(call["call_id"], None)]
    instance = receiver.new_receiver()
    clock = DrainClock(instance)
    with receiver.run(instance) as (client, _):
        clock.synchronize()
        assert receiver.terminal(client, call).status_code == 409
        assert client.post(PATH, content=body, headers=headers).status_code == 409
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 409
        assert len(upstream.requests) == 1
        upstream.running = 0
        clock.tick(clock.booted_at + clock.interval - timedelta(microseconds=1))
        assert receiver.terminal(client, call).status_code == 409
        _drain_at_boundary(receiver, clock, client, call, started, clock.booted_at)
        upstream.allow.set()
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 200
    assert [request[1] for request in upstream.requests] == [call["call_id"], next_call["call_id"]]


def _drain_at_boundary(receiver, clock, client, call, started, since):
    first = since + clock.interval
    second = first + clock.interval
    clock.tick(first)
    assert receiver.terminal(client, call).status_code == 409, "유휴 한 번으로 보류를 풀 수 없습니다"
    clock.tick(second - timedelta(microseconds=1))
    assert receiver.terminal(client, call).status_code == 409, "두 유휴 관측 간격이 D보다 짧습니다"
    clock.tick(second)
    return _drained(receiver, receiver.terminal(client, call), call, started,
                    since=since, first_idle=first, second_idle=second)


@pytest.mark.parametrize(("status", "content"), [
    (401, b"diagnostic-private-metrics"),
    (500, b"diagnostic-private-metrics"),
    (200, b"diagnostic-private-metrics vllm:num_requests_running"),
])
def test_drain_probe_failure_keeps_hold(receivers, caplog, status, content):
    receiver, upstream = receivers
    receiver.drain("vllm-metrics")
    upstream.mode = "error"
    upstream.probe_status = status
    upstream.probe_body = content
    call, headers, body = receiver.call()
    with receiver.run() as (client, _):
        assert client.post(PATH, content=body, headers=headers).status_code == 502
        sleep(4 * INTERVAL)
        assert receiver.terminal(client, call).status_code == 409
    logs = _receiver_logs(caplog)
    failures = [line for line in logs if line.startswith("drain_probe_failed endpoint=qwen error_type=")]
    assert len(failures) >= 2
    assert all(upstream.token not in line and "diagnostic-private-metrics" not in line for line in logs)
    assert upstream.probes and all(path == "/metrics" for path, _ in upstream.probes)


def test_drain_probe_config_keeps_ledger_identity(receivers):
    receiver, _ = receivers
    receiver.drain("vllm-metrics")
    assert receiver.new_receiver().ledger.ready()
    with receiver.run() as (client, _):
        assert client.get("/health/ready").status_code == 204


def _with_models(receiver, *models):
    raw = receiver.config.model_dump()
    raw["endpoints"]["qwen"]["operations"]["chat/completions"] = list(models)
    return raw


def test_model_replacement_keeps_ledger_and_closes_previous_configuration(receivers):
    receiver, upstream = receivers
    first, headers, body = receiver.call()
    with receiver.run() as (client, _):
        assert client.post(PATH, content=body, headers=headers).status_code == 200
    previous, following = receiver.config, ReceiverConfig.model_validate(_with_models(receiver, "another-model"))
    receiver.config = following
    assert not receiver.new_receiver().ledger.ready()

    receiver.config = previous
    serving = receiver.new_receiver()
    receiver.new_receiver().replace_models(following.model_dump())
    # 새 구성으로 재기동하기 전의 수신기는 호출을 받지 않습니다.
    assert not serving.ledger.ready()
    with pytest.raises(sqlite3.DatabaseError):
        serving.ledger.unterminated()

    receiver.config = following
    with receiver.run() as (client, _):
        assert client.get("/health/ready").status_code == 204
        saved = receiver.terminal(client, first)
        assert saved.status_code == 200 and saved.json()["body"]["state"] == "ended"
        _, headers, body = receiver.call()
        assert client.post(PATH, content=body, headers=headers).status_code == 400
    assert len(upstream.requests) == 1

    receiver.new_receiver().replace_models(previous.model_dump())
    receiver.config = previous
    with receiver.run() as (client, _):
        _, headers, body = receiver.call()
        assert client.post(PATH, content=body, headers=headers).status_code == 200


@pytest.mark.parametrize("change", [
    {"upstream_url": "http://127.0.0.1:9/v1"}, {"server_identity": "another-server"}, {"timeout_seconds": 6},
    {"operations": {"chat/completions": ["another-model"]}},
])
def test_model_replacement_rejects_other_changes(receivers, change):
    receiver, _ = receivers
    raw = _with_models(receiver, "another-model")
    raw["endpoints"]["qwen"].update(change)
    with pytest.raises(ValueError):
        receiver.new_receiver().replace_models(raw)
    assert receiver.new_receiver().ledger.ready()


def test_model_replacement_waits_for_open_calls(receivers):
    receiver, _ = receivers
    binding, _, _ = receiver.call()
    instance = receiver.new_receiver()
    call = CallBinding.model_validate({key: value for key, value in binding.items() if key != "sender"})
    assert instance.ledger.accept(call, binding["deadline"], 1, "qwen", lambda pending: True)
    with pytest.raises(sqlite3.DatabaseError):
        instance.replace_models(_with_models(receiver, "another-model"))
    assert instance.ledger.ready() and instance.ledger.unterminated()


@pytest.mark.parametrize("limit", [1, 2, 3, 7, 100_000])
def test_registration_requires_drain_probe_and_respects_group_limit(receivers, limit):
    receiver, _ = receivers
    receiver.capacity(limit)
    runtime = runtime_for(receiver)
    with pytest.raises(ValueError):
        receiver.new_receiver().registration(runtime)
    receiver.drain("vllm-metrics")
    runtime["groups"][GROUP]["limit"] = limit
    runtime["pools"]["pool"]["limit"] = limit
    runtime["endpoints"]["qwen"]["limit"] = limit
    registration = receiver.new_receiver().registration(runtime)
    verify_proof(receiver.key, registration[GROUP], {
        "kind": "registration", "group": GROUP, "fingerprint": fingerprint(runtime),
    })
    runtime["groups"][GROUP]["limit"] += 1
    with pytest.raises(ValueError):
        receiver.new_receiver().registration(runtime)


@pytest.mark.parametrize("limit", [1, 2, 3, 7])
def test_concurrent_capacity_duplicate_fence_and_individual_proofs(receivers, limit):
    receiver, upstream = receivers
    receiver.capacity(limit)
    receiver.drain("vllm-metrics")
    calls = [receiver.call() for _ in range(limit)]
    extra = receiver.call()
    following = receiver.call(2)
    upstream.allow.clear()
    started = datetime.now(UTC)
    with receiver.run() as (client, _), ThreadPoolExecutor(max_workers=limit) as executor:
        futures = [executor.submit(client.post, PATH, headers=headers, content=body) for _, headers, body in calls]
        try:
            deadline = monotonic() + 4
            while len(upstream.requests) < limit and monotonic() < deadline:
                sleep(0.01)
            assert len(upstream.requests) == limit
            assert all(not future.done() for future in futures)
            for call, headers, body in calls:
                assert receiver.terminal(client, call).status_code == 409
                assert client.post(PATH, headers=headers, content=body).status_code == 409
            assert client.post(PATH, headers=extra[1], content=extra[2]).status_code == 409
            assert receiver.control(client, "fence", {"generation": 1}).status_code == 200
            assert client.post(PATH, headers=following[1], content=following[2]).status_code == 409
        finally:
            upstream.allow.set()
        proofs = []
        for (call, _, _), future in zip(calls, futures):
            result = future.result(timeout=5)
            assert result.status_code == 200
            proof = _proof(result)
            terminal = _terminal(proof, receiver.key, _approval(call, started), datetime.now(UTC))
            assert terminal["response_sha256"] == sha256(result.content).hexdigest()
            assert receiver.terminal(client, call).json() == proof
            proofs.append(proof)
        assert client.post(PATH, headers=extra[1], content=extra[2]).status_code == 409
        assert client.post(PATH, headers=following[1], content=following[2]).status_code == 200
    with receiver.run() as (client, _):
        for (call, headers, body), proof in zip(calls, proofs):
            assert receiver.terminal(client, call).json() == proof
            assert client.post(PATH, headers=headers, content=body).status_code == 409
    assert sorted(row[1] for row in upstream.requests) == sorted(
        [call["call_id"] for call, _, _ in calls] + [following[0]["call_id"]]
    )


@pytest.mark.parametrize("limit", [2, 3])
@pytest.mark.parametrize("failure", ["error", "timeout"])
def test_detached_group_isolates_remaining_capacity_across_restart(receivers, limit, failure):
    receiver, upstream = receivers
    receiver.capacity(limit)
    receiver.drain("vllm-metrics")
    upstream.mode = "error"
    if failure == "timeout":
        receiver.reconfigure({"timeout_seconds": 1})
        upstream.allow.clear()
    call, headers, body = receiver.call()
    sibling = receiver.call()
    started = datetime.now(UTC)
    with receiver.run() as (client, _):
        try:
            assert client.post(PATH, headers=headers, content=body).status_code == 502
            assert client.post(PATH, headers=sibling[1], content=sibling[2]).status_code == 409
        finally:
            upstream.allow.set()
        deadline = monotonic() + 2
        while not upstream.written and monotonic() < deadline:
            sleep(0.01)
        assert upstream.written
    instance = receiver.new_receiver()
    clock = DrainClock(instance)
    with receiver.run(instance) as (client, _):
        clock.synchronize()
        first = clock.booted_at + clock.interval
        clock.tick(first)
        assert receiver.terminal(client, call).status_code == 409
        assert client.post(PATH, headers=sibling[1], content=sibling[2]).status_code == 409
        assert len(upstream.requests) == 1
        clock.tick(first + clock.interval)
        proof = _drained(receiver, receiver.terminal(client, call), call, started,
                         since=clock.booted_at, first_idle=first, second_idle=clock.now)
        assert receiver.terminal(client, call).json()["body"] == proof
        upstream.mode = "complete"
        assert client.post(PATH, headers=sibling[1], content=sibling[2]).status_code == 200
        assert client.post(PATH, headers=headers, content=body).status_code == 409
    assert [row[1] for row in upstream.requests] == [call["call_id"], sibling[0]["call_id"]]


def test_drain_commit_rejects_stale_acceptance_even_after_sibling_completed(receivers):
    receiver, _ = receivers
    receiver.capacity(2)
    instance = receiver.new_receiver()
    ledger = instance.ledger
    original, sibling = [
        CallBinding.model_validate({key: value for key, value in receiver.call()[0].items() if key != "sender"})
        for _ in range(2)
    ]
    # 같은 시각의 수락이라도 별도 호출이 끼어들었음을 원장 이력으로 확인합니다.
    clock = DrainClock(instance)
    assert ledger.accept(original, original.deadline, 2, "qwen", lambda pending: not pending)
    epoch, pending = ledger.drain_snapshot(GROUP)
    assert pending == {(original.call_id, original.attempt): "qwen"}
    assert ledger.accept(sibling, sibling.deadline, 2, "qwen", lambda calls: calls.issubset(pending))
    ledger.complete(sibling, clock.now.isoformat(), instance.sign, outcome="completed",
                    upstream_status=200, response_digest="a" * 64)
    assert ledger.settle_drained(GROUP, list(pending), epoch, clock.now.isoformat(), instance.sign) == 0
    assert ledger.terminal(original, instance.sign) == ("pending", None)
    current, remaining = ledger.drain_snapshot(GROUP)
    assert current.generation == epoch.generation and current.last_accept_at == epoch.last_accept_at
    assert current != epoch and remaining == pending
    assert ledger.settle_drained(GROUP, list(remaining), current, clock.now.isoformat(), instance.sign) == 1
    assert ledger.settle_drained(GROUP, list(remaining), current, clock.now.isoformat(), instance.sign) == 0


def test_drain_restarts_idle_window_if_late_acceptance_commits_during_probe(receivers, monkeypatch):
    receiver, upstream = receivers
    receiver.capacity(2)
    receiver.drain("vllm-metrics")
    upstream.mode = "error"
    instance = receiver.new_receiver()
    call, headers, body = receiver.call()
    sibling = CallBinding.model_validate({
        key: value for key, value in receiver.call()[0].items() if key != "sender"
    })
    probe = model_receiver.drain_load
    samples = []

    async def late_probe(*args):
        load = await probe(*args)
        samples.append(load)
        if len(samples) == 2:
            # 이전 수락 대기 취소로 남은 트랜잭션이 두 번째 표본 도중 커밋되는 경쟁을 재현합니다.
            assert instance.ledger.accept(
                sibling, sibling.deadline, 2, "qwen",
                lambda pending: pending.issubset({(call["call_id"], call["attempt"])}),
            )
            instance.ledger.complete(sibling, clock.now.isoformat(), instance.sign, outcome="completed",
                                     upstream_status=200, response_digest="a" * 64)
        return load

    monkeypatch.setattr(model_receiver, "drain_load", late_probe)
    clock = DrainClock(instance)
    started = datetime.now(UTC)
    with receiver.run(instance) as (client, _):
        clock.synchronize()
        assert client.post(PATH, headers=headers, content=body).status_code == 502
        first = instance.detached[call["call_id"], call["attempt"]] + clock.interval
        clock.tick(first)
        assert receiver.terminal(client, call).status_code == 409
        clock.tick(first + clock.interval)
        assert samples == [0, 0]
        assert receiver.terminal(client, call).status_code == 409
        _drain_at_boundary(receiver, clock, client, call, started, clock.now)


@pytest.mark.parametrize("endpoint", ["qwen", "bge"])
def test_active_sibling_blocks_drain_with_shared_capacity(tmp_path, endpoint):
    with Upstream(0) as upstream, Upstream(0) as secondary:
        receiver = ReceiverTest(tmp_path, upstream, secondary=secondary)
        receiver.capacity(3)
        receiver.drain("vllm-metrics")
        instance = receiver.new_receiver()
        clock = DrainClock(instance)
        call, headers, body = receiver.call()
        sibling, sibling_headers, sibling_body = receiver.call(endpoint=endpoint)
        sibling_upstream = upstream if endpoint == "qwen" else secondary
        gate = Event()
        sibling_upstream.call_gates[sibling["call_id"]] = gate
        upstream.mode = "error"
        started = datetime.now(UTC)
        with receiver.run(instance) as (client, _), ThreadPoolExecutor() as executor:
            clock.synchronize()
            future = executor.submit(client.post, PATH.replace("qwen", endpoint),
                                     headers=sibling_headers, content=sibling_body)
            try:
                assert sibling_upstream.arrived.wait(2)
                assert client.post(PATH, headers=headers, content=body).status_code == 502
                detached = instance.detached[call["call_id"], call["attempt"]]
                _, extra_headers, extra_body = receiver.call(endpoint="bge")
                assert client.post("/bge/v1/chat/completions", headers=extra_headers, content=extra_body).status_code == 409
                clock.tick(detached + clock.interval)
                clock.tick(detached + 2 * clock.interval)
                assert not upstream.probes and not secondary.probes
                assert receiver.terminal(client, call).status_code == 409
                assert receiver.terminal(client, sibling).status_code == 409
            finally:
                upstream.mode = "complete"
                gate.set()
            assert future.result(timeout=5).status_code == 200
            _drain_at_boundary(receiver, clock, client, call, started, clock.now)
            assert receiver.terminal(client, sibling).json()["body"]["outcome"] == "completed"
            assert client.post("/bge/v1/chat/completions", headers=extra_headers, content=extra_body).status_code == 200


def test_concurrent_detached_calls_have_individual_proofs_and_shared_group_isolation(tmp_path):
    with Upstream(0) as upstream, Upstream(0) as secondary:
        receiver = ReceiverTest(tmp_path, upstream, secondary=secondary)
        receiver.capacity(3)
        receiver.drain("vllm-metrics")
        instance = receiver.new_receiver()
        clock = DrainClock(instance)
        calls = [(name, *receiver.call(endpoint=name)) for name in ("qwen", "qwen", "bge")]
        upstream.mode = secondary.mode = "error"
        upstream.allow.clear()
        secondary.allow.clear()
        secondary.running = 1
        started = datetime.now(UTC)
        with receiver.run(instance) as (client, _), ThreadPoolExecutor(max_workers=3) as executor:
            clock.synchronize()
            futures = [
                executor.submit(client.post, f"/{name}/v1/chat/completions", headers=headers, content=body)
                for name, _, headers, body in calls
            ]
            try:
                deadline = monotonic() + 4
                while (len(upstream.requests), len(secondary.requests)) != (2, 1) and monotonic() < deadline:
                    sleep(0.01)
                assert (len(upstream.requests), len(secondary.requests)) == (2, 1)
            finally:
                upstream.allow.set()
                secondary.allow.set()
            assert all(future.result(timeout=5).status_code == 502 for future in futures)
            since = max(instance.detached.values())
            first = since + clock.interval
            clock.tick(first)
            assert all(receiver.terminal(client, call).status_code == 409 for _, call, _, _ in calls)
            clock.tick(first + clock.interval)
            for _, call, _, _ in calls[:2]:
                _drained(receiver, receiver.terminal(client, call), call, started, since=since,
                         first_idle=first, second_idle=clock.now)
            assert receiver.terminal(client, calls[2][1]).status_code == 409
            _, extra_headers, extra_body = receiver.call()
            assert client.post(PATH, headers=extra_headers, content=extra_body).status_code == 409
            secondary.running = 0
            _drain_at_boundary(receiver, clock, client, calls[2][1], started, clock.now)
            upstream.mode = "complete"
            assert client.post(PATH, headers=extra_headers, content=extra_body).status_code == 200
            for _, call, _, _ in calls:
                assert receiver.terminal(client, call).json()["body"]["outcome"] == "pool_drained"
            assert instance.ledger.unterminated() == {}


@pytest.mark.parametrize("fence_before_commit", [False, True])
def test_late_acceptance_after_cancellation_is_held_and_fence_is_atomic(receivers, fence_before_commit):
    receiver, upstream = receivers
    receiver.capacity(3)
    receiver.drain("vllm-metrics")
    instance = receiver.new_receiver()
    app = create_app(instance)
    accept = instance.ledger.accept
    entered, release, finished = Event(), Event(), Event()
    results = []

    def delayed_accept(*args):
        entered.set()
        try:
            assert release.wait(5)
            accepted = accept(*args)
            results.append(accepted)
            return accepted
        finally:
            finished.set()

    instance.ledger.accept = delayed_accept
    call, headers, body = receiver.call()
    next_call, next_headers, next_body = receiver.call(2)

    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            control = {"Authorization": f"Bearer {receiver.controller}"}
            request = asyncio.create_task(client.post(PATH, headers=headers, content=body))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
                if fence_before_commit:
                    assert (await client.post(CONTROL_PATH + "/fence", json={"generation": 1},
                                              headers=control)).status_code == 200
            finally:
                release.set()
            assert await asyncio.to_thread(finished.wait, 2)
            assert results == [not fence_before_commit]
            pending = {} if fence_before_commit else {(call["call_id"], call["attempt"]): "qwen"}
            assert instance.ledger.unterminated() == pending
            assert (await client.post(CONTROL_PATH + "/fence", json={"generation": 1}, headers=control)).status_code == 200
            instance.ledger.accept = accept
            assert (await client.post(PATH, headers=headers, content=body)).status_code == 409
            terminal_path = f"{CONTROL_PATH}/calls/{call['call_id']}/{call['attempt']}"
            if not fence_before_commit:
                assert (await client.post(PATH, headers=next_headers, content=next_body)).status_code == 409
                assert (await client.post(terminal_path, json=call, headers=control)).status_code == 409
                deadline = monotonic() + 5
                while (await client.post(terminal_path, json=call, headers=control)).status_code == 409:
                    assert monotonic() < deadline
                    await asyncio.sleep(0.05)
            terminal = (await client.post(terminal_path, json=call, headers=control)).json()
            expected = {"state": "not_started"} if fence_before_commit else {"state": "ended", "outcome": "pool_drained"}
            verify_proof(receiver.key, terminal, {**call, "kind": "terminal", "sealed": True, **expected})
            assert (await client.post(PATH, headers=next_headers, content=next_body)).status_code == 200
            assert instance.ledger.unterminated() == {}

    asyncio.run(run())
    assert [row[1] for row in upstream.requests] == [next_call["call_id"]]


@pytest.mark.parametrize("pause", ["before_accept", "after_accept"])
def test_observation_loss_blocks_pending_acceptance_and_forwarding(receivers, pause):
    receiver, upstream = receivers
    receiver.capacity(3)
    receiver.drain("vllm-metrics")
    instance = receiver.new_receiver()
    app = create_app(instance)
    first, first_headers, first_body = receiver.call()
    second, second_headers, second_body = receiver.call()
    first_gate, entered, release = Event(), Event(), Event()
    upstream.call_gates[first["call_id"]] = first_gate
    upstream.mode = "error"
    upstream.running = 1
    accept = instance.ledger.accept

    def delayed_accept(binding, *args):
        if binding.call_id != second["call_id"]:
            return accept(binding, *args)
        if pause == "after_accept":
            accepted = accept(binding, *args)
        entered.set()
        assert release.wait(5)
        return accept(binding, *args) if pause == "before_accept" else accepted

    instance.ledger.accept = delayed_accept

    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            first_request = asyncio.create_task(client.post(PATH, headers=first_headers, content=first_body))
            second_request = None
            try:
                assert await asyncio.to_thread(upstream.arrived.wait, 2)
                second_request = asyncio.create_task(client.post(PATH, headers=second_headers, content=second_body))
                assert await asyncio.to_thread(entered.wait, 2)
                first_gate.set()
                assert (await first_request).status_code == 502
                assert (first["call_id"], first["attempt"]) in instance.detached
                upstream.mode = "complete"
            finally:
                first_gate.set()
                release.set()
            assert second_request is not None
            second_result = await second_request
            assert (second_result.status_code, len(upstream.requests)) == (409, 1)
            pending = {(first["call_id"], first["attempt"]): "qwen"}
            if pause == "after_accept":
                pending[(second["call_id"], second["attempt"])] = "qwen"
            assert instance.ledger.unterminated() == pending
            upstream.running = 0
            deadline = monotonic() + 5
            while instance.ledger.unterminated():
                assert monotonic() < deadline
                await asyncio.sleep(0.05)
            for call in (first, second) if pause == "after_accept" else (first,):
                control = {"Authorization": f"Bearer {receiver.controller}"}
                terminal = await client.post(f"{CONTROL_PATH}/calls/{call['call_id']}/{call['attempt']}",
                                             headers=control, json=call)
                assert terminal.status_code == 200
                verify_proof(receiver.key, terminal.json(), {
                    **call, "kind": "terminal", "sealed": True, "state": "ended", "outcome": "pool_drained",
                })
            assert len(upstream.requests) == 1

    asyncio.run(run())


@pytest.mark.parametrize(("probe", "path"), [("llama-slots", "/slots"), ("llama-metrics", "/metrics")])
def test_llama_probes_read_idle_state(receivers, probe, path):
    receiver, upstream = receivers
    receiver.drain(probe)
    upstream.probe = probe
    upstream.probe_bearer = True
    upstream.mode = "error"
    upstream.running = 1
    assert httpx.get(upstream.url.removesuffix("/v1") + path, trust_env=False).status_code == 401
    call, headers, body = receiver.call()
    next_call, next_headers, next_body = receiver.call()
    started = datetime.now(UTC)
    instance = receiver.new_receiver()
    clock = DrainClock(instance)
    with receiver.run(instance) as (client, _):
        clock.synchronize()
        assert client.post(PATH, content=body, headers=headers).status_code == 502
        busy_at = instance.detached[call["call_id"], call["attempt"]] + clock.interval
        clock.tick(busy_at)
        assert receiver.terminal(client, call).status_code == 409
        assert client.post(PATH, content=body, headers=headers).status_code == 409
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 409
        assert len(upstream.requests) == 1
        upstream.running = 0
        _drain_at_boundary(receiver, clock, client, call, started, busy_at)
        upstream.mode = "complete"
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 200
    assert len(upstream.probes) > 2
    assert all(seen == path and authorized for seen, authorized in upstream.probes[1:])
    assert [request[1] for request in upstream.requests] == [call["call_id"], next_call["call_id"]]


def test_next_generation_can_fence_before_its_first_request(receivers):
    receiver, upstream = receivers
    call, headers, data = receiver.call(2)
    with receiver.run() as (client, _):
        assert receiver.control(client, "fence", {"generation": 2}).status_code == 409
        assert receiver.control(client, "fence", {"generation": 1}).status_code == 200
        assert receiver.control(client, "fence", {"generation": 2}).status_code == 200
        assert receiver.terminal(client, call).json()["body"]["state"] == "not_started"
        assert client.post(PATH, content=data, headers=headers).status_code == 409
    assert upstream.requests == []


def test_framed_embedding_response_is_bound_to_the_call(receivers):
    receiver, upstream = receivers
    call, headers, _ = receiver.call()
    data = {"model": MODEL, "input": ["시험 데이터"], "encoding_format": "float"}
    call["digest"] = fingerprint({"path": "/embeddings", "body": data})
    headers["X-Nori-Digest"] = call["digest"]
    with receiver.run() as (client, _):
        result = client.post("/qwen/v1/embeddings", content=canonical(data), headers=headers)
        assert result.status_code == 200
        assert result.json()["data"] == [{"index": 0, "embedding": [1.0, 0.0]}]
        verify_proof(receiver.key, receiver.terminal(client, call).json(), {
            **call, "kind": "terminal", "sealed": True, "state": "ended",
            "response_sha256": sha256(result.content).hexdigest(),
        })
    assert upstream.requests == [("/v1/embeddings", call["call_id"], canonical(data))]


def test_ledger_initialization_and_sender_reuse_fail_closed(receivers, tmp_path):
    receiver, _ = receivers
    current = receiver.new_receiver()
    current.bind_credentials()
    before = receiver.state.read_bytes()
    with pytest.raises(FileExistsError):
        current.ledger.initialize(receiver.config.groups)
    assert receiver.state.read_bytes() == before

    (receiver.send_dir / "qwen.2").write_text(receiver.sender[1], encoding="ascii")
    retired = ModelReceiver(
        receiver.config.model_copy(update={"sender_generations": [2, 3]}), receiver.state,
        receiver.send_dir, receiver.control_dir, receiver.upstream_dir, receiver.signing_key,
    )
    with pytest.raises(sqlite3.DatabaseError):
        retired.bind_credentials()

    missing = ModelReceiver(
        receiver.config.model_copy(update={"sender_generations": [2, 3]}), tmp_path / "missing.sqlite3",
        receiver.send_dir, receiver.control_dir, receiver.upstream_dir, receiver.signing_key,
    )
    with pytest.raises(sqlite3.DatabaseError):
        missing.ledger.ready()
    assert not missing.ledger.path.exists()
