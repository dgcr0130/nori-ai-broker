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

from nori_ai_broker.json_codec import decode_base64url, read_json
from nori_ai_broker.model_contract import canonical, fingerprint, proof_time, verify_proof
from nori_ai_broker.model_egress import _terminal
from nori_ai_broker.model_receiver import ModelReceiver, ReceiverConfig, create_app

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
                upstream.allow.wait(10)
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
    def __init__(self, path, upstream, *, base_url="https://receiver.test:8443"):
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

    def call(self, generation=1):
        body = {"model": MODEL, "stream": False, "n": 1, "messages": [{"role": "user", "content": "시험"}]}
        binding = {
            "group": GROUP, "generation": generation, "sender": f"{GROUP}:{generation}", "call_id": str(uuid4()),
            "attempt": 1, "ownership": 1, "digest": fingerprint({"path": "/chat/completions", "body": body}),
            "deadline": (datetime.now(UTC) + timedelta(seconds=20)).isoformat(),
        }
        headers = {
            "Content-Type": "application/json", "Authorization": f"Bearer {self.sender[generation]}",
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


def test_registration_requires_drain_probe_and_unit_group_limit(receivers):
    receiver, _ = receivers
    runtime = runtime_for(receiver)
    with pytest.raises(ValueError):
        receiver.new_receiver().registration(runtime)
    receiver.drain("vllm-metrics")
    raw = receiver.config.model_dump()
    raw["groups"][GROUP]["limit"] = 2
    wide = ModelReceiver(
        ReceiverConfig.model_validate(raw), receiver.state, receiver.send_dir, receiver.control_dir,
        receiver.upstream_dir, receiver.signing_key,
    )
    with pytest.raises(ValueError):
        wide.registration(runtime)
    registration = receiver.new_receiver().registration(runtime)
    verify_proof(receiver.key, registration[GROUP], {
        "kind": "registration", "group": GROUP, "fingerprint": fingerprint(runtime),
    })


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
