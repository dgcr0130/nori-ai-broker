import secrets
import socket
import sqlite3
import ssl
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from threading import Event, Thread
from time import monotonic, sleep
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


@contextmanager
def live_server(app, cert, key):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, ssl_certfile=cert, ssl_keyfile=key, access_log=False))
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
    def __init__(self):
        self.requests = []
        self.arrived = Event()
        self.allow = Event()
        self.allow.set()
        self.mode = "complete"
        self.token = secrets.token_urlsafe(32)
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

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
                    value = {"model": data["model"], "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
                result = canonical(value)
                mode = upstream.mode
                if mode == "truncated":
                    result = result[:-1]
                elif mode == "invalid":
                    result = b'{"unexpected":"diagnostic-private-response"}'
                try:
                    self.send_response(500 if mode == "error" else 200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(result) + (mode == "truncated")))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(result)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)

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
    def __init__(self, path, upstream):
        self.state = path / "ledger.sqlite3"
        self.config = ReceiverConfig.model_validate({
            "base_url": "https://receiver.test:8443",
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
    def run(self):
        app = create_app(self.new_receiver())
        with live_server(app, self.cert_path, self.cert_key_path) as port:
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


@pytest.fixture
def receivers(tmp_path):
    with Upstream() as upstream:
        yield ReceiverTest(tmp_path, upstream), upstream


def test_exact_registration_and_receipt_survive_restart(receivers):
    receiver, upstream = receivers
    runtime = {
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
            assert receiver.terminal(client, call).status_code == 404
            assert client.post(PATH, content=next_body, headers=next_headers).status_code == 409
            assert upstream.requests == [("/v1/chat/completions", call["call_id"], body)]
        finally:
            upstream.allow.set()
        deadline = monotonic() + 2
        while (proof := receiver.terminal(client, call)).status_code == 404 and monotonic() < deadline:
            sleep(0.02)
        assert proof.status_code == 200
        verify_proof(receiver.key, proof.json(), {**call, "kind": "terminal", "sealed": True, "state": "ended"})
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 200


@pytest.mark.parametrize(("failure", "phase", "status"), [
    ("truncated", "response_body", 200),
    ("error", "response_headers", 500),
    ("timeout", "await_headers", None),
    ("invalid", "response_contract", 200),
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
        assert receiver.terminal(client, call).status_code == 404
        assert client.post(PATH, content=body, headers=headers).status_code == 409
        assert client.post(PATH, content=next_body, headers=next_headers).status_code == 409
        assert receiver.control(client, "fence", {"generation": 2}).status_code == 409
    assert upstream.requests == [("/v1/chat/completions", call["call_id"], body)]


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
