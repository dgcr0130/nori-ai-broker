import asyncio
import json
import os
import secrets
import socket
import threading
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep, time_ns
from typing import NamedTuple

import httpx
import psycopg
import pytest
import uvicorn
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa, utils
from psycopg import sql
from psycopg.rows import dict_row

from nori_ai_broker.api import create_app
from nori_ai_broker.json_codec import encode_base64url, read_json
from nori_ai_broker.registration import HostRegistration, RegistrationRevision, ToolContract, _workflow


class Signer:
    kid = "test-actor"

    def __init__(self, system):
        self.system = system
        self.issuer = f"urn:broker-tests:{system}"
        self.service = secrets.token_urlsafe(32)
        self.private = ec.generate_private_key(ec.SECP256R1())

    def jwks(self):
        point = self.private.public_key().public_numbers()
        alternate = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_numbers()
        return {"keys": [
            {"kty": "EC", "crv": "P-256", "kid": self.kid, "alg": "ES256",
             "x": encode_base64url(point.x.to_bytes(32)), "y": encode_base64url(point.y.to_bytes(32))},
            {"kty": "RSA", "kid": "alternate", "alg": "RS256",
             "n": encode_base64url(alternate.n.to_bytes(256)), "e": "AQAB"},
        ]}

    def claims(self, subject="actor", delegation=False, now_ns=None, duration_ns=60_000_000_000):
        now = time_ns() - 1_000_000 if now_ns is None else now_ns
        claims = {
            "iss": self.issuer, "aud": "ai-gateway", "sys": self.system,
            "sub": subject, "scope": "READ", "perm": ["AI_READ"], "pdg": sha256(b"test").hexdigest(),
            "iat": format(Decimal(now).scaleb(-9), "f"),
            "exp": format(Decimal(now + duration_ns).scaleb(-9), "f"),
        }
        if delegation:
            claims["dlg"] = secrets.token_urlsafe(24)
        return claims

    def sign(self, claims=None, *, header=None, payload=None):
        header = {"alg": "ES256", "kid": self.kid, **(header or {})}
        if payload is None:
            claims = dict(self.claims() if claims is None else claims)
            dates = {n: claims.pop(n) for n in ("iat", "exp") if n in claims}
            payload = "{" + ",".join(
                [f'"{n}":{value}' for n, value in dates.items()]
                + [json.dumps(claims, separators=(",", ":"))[1:-1]]
            ) + "}"
        body = encode_base64url(payload.encode("utf-8") if isinstance(payload, str) else payload)
        head = encode_base64url(json.dumps(header).encode("utf-8"))
        raw = self.private.sign(f"{head}.{body}".encode("ascii"), ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(raw)
        return f"{head}.{body}." + encode_base64url(r.to_bytes(32) + s.to_bytes(32))

    def headers(self, *, subject="actor", job=False, key=None, claims=None):
        return {
            "Authorization": f"Bearer {self.service}",
            "X-Actor-Assertion": self.sign(self.claims(subject, job) if claims is None else claims),
        } | ({"Idempotency-Key": key} if key is not None else {})


@pytest.fixture(scope="session")
def signers():
    return Signer("system-a"), Signer("system-b")


@pytest.fixture
def registration_files(tmp_path, signers):
    configs = {}
    for signer in signers:
        system = signer.system
        (tmp_path / f"{system}.hash").write_text(sha256(signer.service.encode()).hexdigest(), "utf-8")
        (tmp_path / f"{system}.jwks").write_text(json.dumps(signer.jwks()), "utf-8")
        configs[system] = {
            "issuer": signer.issuer, "serviceTokenSha256File": f"{system}.hash",
            "actorJwksFile": f"{system}.jwks", "revision": "test-" + secrets.token_hex(8),
            "queueLimit": 10, "admissionEnabled": True,
        }
    path = tmp_path / "registration.json"
    raw = {"queueLimit": 10, "systems": configs}
    path.write_text(json.dumps(raw), "utf-8")
    return path, raw


@pytest.fixture
def registration(registration_files):
    path, _ = registration_files
    return RegistrationRevision.from_file(path)


@pytest.fixture
def two_system_registration(registration_files, signers):
    def build(tmp_path, *, b_change=None):
        path, raw = registration_files
        if b_change:
            b_change(raw["systems"][signers[1].system])
            raw["systems"][signers[1].system]["revision"] += "-b"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return RegistrationRevision.from_file(path)

    return build


class TestDatabase(NamedTuple):
    app: str
    admin: psycopg.Connection

    def __repr__(self):
        return "TestDatabase(격리 DB)"


@pytest.fixture
def database():
    app = os.getenv("NORI_BROKER_TEST_APP_DSN")
    migrator = os.getenv("NORI_BROKER_TEST_MIGRATOR_DSN")
    if not app or not migrator:
        pytest.skip("격리 시험 DB의 앱·마이그레이션 DSN이 필요합니다")
    with psycopg.connect(migrator, autocommit=True, row_factory=dict_row, connect_timeout=8) as db:
        identity = db.execute("SELECT current_database() AS db, current_user AS role").fetchone()
        assert identity == {"db": "nori_ai_broker", "role": "nori_broker_migrator"}
        reset_test_database(db)
        yield TestDatabase(app, db)


def reset_test_database(db):
    db.execute("UPDATE broker.admission_gate SET runtime_revision = NULL")
    db.execute("""
            TRUNCATE broker.admission, broker.audit_event, broker.registration_revision, broker.system_revision,
                broker.conversation, broker.message, broker.job, broker.reservation, broker.job_event,
                broker.runtime_change, broker.runtime_revocation, broker.model_group, broker.model_identity,
                broker.model_fence, broker.scheduler_turn, broker.job_stage, broker.model_call, broker.host_query,
                broker.workflow_model_approval, broker.rag_model_approval, broker.rag_job_index,
                broker.rag_runtime_switch, broker.rag_ingest, broker.rag_input, broker.rag_vector,
                broker.rag_index, broker.rag_document, broker.rag_rejection, broker.rag_object, broker.rag_state,
                broker.answer_snapshot, broker.answer_diagnostic, broker.answer_feedback,
                broker.answer_review, broker.answer_review_artifact
            RESTART IDENTITY
        """)
    db.execute("DELETE FROM broker.runtime_revision")


@pytest.fixture
def monitor(database):
    with psycopg.connect(database.app, autocommit=True, row_factory=dict_row) as connection:
        yield connection


def wait_for(predicate, seconds=4):
    deadline = monotonic() + seconds
    while not predicate():
        if monotonic() >= deadline:
            pytest.fail("시험에서 기다리던 상태에 도달하지 않았습니다")
        sleep(0.01)


class LiveBroker:
    def __init__(
        self, conninfo, registration, cursor_key, heartbeat, clock, phase_one_admission=True, *,
        admission_concurrency=8, stream_limit=64,
    ):
        self.app = create_app(
            conninfo=conninfo, registration=registration, cursor_key=cursor_key,
            admission_concurrency=admission_concurrency, stream_limit=stream_limit,
            heartbeat=heartbeat, phase_one_admission=phase_one_admission, **({"clock": clock} if clock is not None else {}),
        )
        config = uvicorn.Config(
            self.app, log_level="error", lifespan="on", access_log=False, timeout_graceful_shutdown=2
        )
        self.server = uvicorn.Server(config)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.addr = self.sock.getsockname()
        self.thread = threading.Thread(
            target=lambda: asyncio.run(self.serve(), loop_factory=asyncio.SelectorEventLoop),
            daemon=True,
        )
        self.client = httpx.Client(base_url=f"http://{self.addr[0]}:{self.addr[1]}", timeout=8, trust_env=False)

    async def serve(self):
        self.loop = asyncio.get_running_loop()
        await self.server.serve(sockets=[self.sock])

    def run(self, coroutine, timeout=8):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout=timeout)

    def __enter__(self):
        self.thread.start()
        wait_for(lambda: self.server.started or not self.thread.is_alive(), seconds=8)
        assert self.server.started
        return self

    def __exit__(self, *exception):
        self.server.should_exit = True
        self.client.close()
        self.thread.join(timeout=5)
        self.sock.close()
        assert not self.thread.is_alive()


@pytest.fixture
def launch(database, registration):
    cursor_key = secrets.token_bytes(32)

    def launch_server(
        revision=registration, *, heartbeat=0.1, clock=None, phase_one_admission=True,
        admission_concurrency=8, stream_limit=64,
    ):
        return LiveBroker(
            database[0], revision, cursor_key, heartbeat, clock, phase_one_admission,
            admission_concurrency=admission_concurrency, stream_limit=stream_limit,
        )

    return launch_server


@pytest.fixture
def broker(launch):
    with launch() as running:
        yield running


@pytest.fixture
def fail_audit(database):
    _, db = database

    @contextmanager
    def fail(event_type):
        db.execute(sql.SQL("""
            CREATE FUNCTION broker.test_fail_audit() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.event_type = {} THEN
                    RAISE EXCEPTION '시험 감사 커밋 실패';
                END IF;
                RETURN NEW;
            END;
            $$;
        """).format(sql.Literal(event_type)))
        db.execute("""
            CREATE CONSTRAINT TRIGGER test_audit_commit AFTER INSERT ON broker.audit_event
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION broker.test_fail_audit()
        """)
        try:
            yield
        finally:
            db.execute("DROP TRIGGER test_audit_commit ON broker.audit_event")
            db.execute("DROP FUNCTION broker.test_fail_audit()")

    return fail


@pytest.fixture
def eventually():
    return wait_for


class ModelReceiver:
    def __init__(self, path):
        import ssl
        from datetime import UTC, datetime, timedelta
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from ipaddress import ip_address

        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
        from cryptography.x509.oid import NameOID

        from nori_ai_broker.model_contract import canonical, fingerprint, proof_time

        self.signer = Ed25519PrivateKey.generate()
        self.lock = threading.Lock()
        self.accepted, self.denied, self.completed = [], [], {}
        self.blocked, self.last, self.active, self.high_water = {}, {}, {}, {}
        self.tokens = {name: secrets.token_urlsafe(40) for name in ("a.1", "a.2", "b.1", "b.2", "controller")}
        self.path = path
        for name, token in self.tokens.items():
            (path / name).write_text(token, "utf-8")
        self.execute_gate, self.queue_gate = threading.Event(), threading.Event()
        self.execute_gate.set()
        self.queue_gate.set()
        self.queued, self.running = threading.Event(), threading.Event()
        self.drop_response = False
        self.response_mode = "valid"
        self.structured = None
        self.written = ["확인한 결과입니다."]
        self.supported = False
        self.latency = {}
        self.control_mode = "valid"
        self.clock_offset_seconds = 0
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def reply(self, status, data=None, proof=None):
                result = canonical(data) if data is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                if proof:
                    self.send_header("X-Nori-Terminal", encode_base64url(canonical(proof)))
                self.end_headers()
                if result:
                    self.wfile.write(result)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                data = json.loads(raw)
                if self.path.startswith("/nori-control/v1/groups/"):
                    self.control(data)
                else:
                    self.model(data, raw)

            def control(self, data):
                if self.headers.get("Authorization") != f"Bearer {receiver.tokens['controller']}":
                    self.reply(403)
                    return
                _, _, _, _, group, *operation = self.path.split("/")
                now = datetime.now(UTC) + timedelta(seconds=receiver.clock_offset_seconds)
                with receiver.lock:
                    if operation == ["fence"]:
                        generation = data["generation"]
                        key = (group, generation)
                        if key not in receiver.blocked:
                            last = receiver.last.get(key, now)
                            receiver.blocked[key] = {
                                "kind": "fence", "group": group, "generation": generation,
                                "sender": f"{group}:{generation}", "effective_at": now.isoformat(),
                                "last_accept_at": last.isoformat(), "new_connections_blocked": True,
                                "existing_connections_blocked": True, "queued_sends_blocked": True,
                            }
                        payload = dict(receiver.blocked[key])
                        if receiver.control_mode == "fence_wrong_group":
                            payload["group"] = "wrong"
                        if receiver.control_mode == "fence_incomplete":
                            payload["queued_sends_blocked"] = False
                        self.reply(200, receiver.signed(payload))
                        return

                    if operation[0] == "calls":
                        key = (group, operation[1], int(operation[2]))
                        if receiver.control_mode == "no_termination":
                            self.reply(404)
                            return
                        if receiver.control_mode == "pending":
                            self.reply(409)
                            return
                        if receiver.control_mode == "server_error":
                            self.reply(500)
                            return
                        done = receiver.completed.get(key)
                        received = next((entry for entry in receiver.accepted if entry["key"] == key), None)
                        if done is not None and all(done.get(k) == v for k, v in data.items()):
                            proof = dict(done)
                        elif received is None and (group, data["generation"]) in receiver.blocked:
                            proof = {
                                **data, "kind": "terminal", "sealed": True, "state": "not_started",
                                "observed_at": max(now, proof_time(receiver.blocked[
                                    (group, data["generation"])
                                ]["effective_at"])).isoformat(),
                            }
                        else:
                            self.reply(404)
                            return
                        if receiver.control_mode == "termination_wrong_call":
                            proof["call_id"] = str(__import__("uuid").uuid4())
                        if receiver.control_mode == "termination_wrong_generation":
                            proof["generation"] += 1
                        self.reply(200, receiver.signed(proof))
                        return
                self.reply(404)

            def model(self, data, raw):
                endpoint = self.path.split("/")[1]
                group = self.headers.get("X-Nori-Group")
                generation = int(self.headers.get("X-Nori-Generation", "0"))
                call_id = self.headers.get("X-Nori-Call")
                attempt = int(self.headers.get("X-Nori-Attempt", "0"))
                ownership = int(self.headers.get("X-Nori-Ownership", "0"))
                digest = self.headers.get("X-Nori-Digest")
                deadline = self.headers.get("X-Nori-Deadline")
                token = self.headers.get("Authorization")
                key = group, call_id, attempt
                conn = self.client_address[1]
                if not receiver.queue_gate.is_set():
                    receiver.queued.set()
                    receiver.queue_gate.wait(10)
                with receiver.lock:
                    now = datetime.now(UTC) + timedelta(seconds=receiver.clock_offset_seconds)
                    if (
                        token != f"Bearer {receiver.tokens.get(f'{endpoint}.{generation}')}"
                        or (group, generation) in receiver.blocked or not deadline
                        or proof_time(deadline) <= now or any(entry["key"] == key for entry in receiver.accepted)
                        or digest != fingerprint({"path": self.path.split("/v1", 1)[1], "body": data})
                    ):
                        receiver.denied.append({"key": key, "generation": generation, "connection": conn})
                        self.reply(409)
                        return
                    receiver.last[(group, generation)] = now
                    entry = {
                        "key": key, "endpoint": endpoint, "generation": generation, "connection": conn,
                        "received_at": now.isoformat(), "received_monotonic": monotonic(),
                        "data": data, "raw": raw, "path": self.path,
                    }
                    receiver.accepted.append(entry)
                    receiver.active[group] = receiver.active.get(group, 0) + 1
                    receiver.high_water[group] = max(receiver.active[group], receiver.high_water.get(group, 0))
                    mode, drop = receiver.response_mode, receiver.drop_response
                    receiver.running.set()
                receiver.execute_gate.wait(10)
                sleep(receiver.latency.get(endpoint, 0))
                if "input" in data:
                    mode = getattr(receiver, "embedding_response_mode", None) or mode
                    vectors = getattr(receiver, "embedding_vectors", ([1.0, 0.0], [0.0, 1.0]))
                    value = {"model": data["model"], "data": [
                        {"index": i, "embedding": vectors[i % 2] if mode != "dimension" else [1.0]}
                        for i in reversed(range(len(data["input"])))
                    ], "usage": {"prompt_tokens": len(data["input"])}}
                else:
                    content = {
                        "invalid_json": "[invalid", "reasoning": '{"decision":"<think>숨은 내용</think>"}',
                        "schema": '{"unexpected":123}',
                        "partial_json": '{"decision":"confirmed"',
                        "duplicate_json": '{"decision":"first","decision":"confirmed"}',
                        "markdown_json": '```json\n{"decision":"confirmed"}\n```',
                    }.get(mode, '{"decision":"confirmed"}')
                    schema = data["response_format"]["json_schema"]
                    fields = schema["schema"]["properties"]
                    if mode == "valid" and "verdicts" in fields:
                        content = canonical({"verdicts": [{"id": number, "supported": receiver.supported}
                                                          for number in fields["verdicts"]["items"]["properties"]["id"]["enum"]]}).decode("utf-8")
                    elif mode == "valid" and schema["name"] == "writing" and "sentences" in fields:
                        # 기본 문장은 값이 없어 서버가 버리고, 답은 서버 문장과 목록으로 정해집니다.
                        fact = next(fact for group in json.loads(data["messages"][-1]["content"])["groups"] for fact in group["facts"])
                        content = canonical({"sentences": [{"text": text, "facts": [fact["id"]]} for text in receiver.written]}).decode("utf-8")
                    elif receiver.structured is not None and mode == "valid":
                        content = canonical(receiver.structured(data)).decode("utf-8")
                    value = {
                        "model": data["model"],
                        "choices": [{"message": {"role": "assistant", "content": content},
                                     "finish_reason": "length" if mode == "length" else "stop"}],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 4},
                    }
                    if data["chat_template_kwargs"]["enable_thinking"]:
                        value["choices"][0]["message"]["reasoning_content"] = "분리한 추론 내용"
                        value["usage"]["completion_tokens_details"] = {"reasoning_tokens": 2}
                ended = (datetime.now(UTC) + timedelta(seconds=receiver.clock_offset_seconds)).isoformat()
                proof = {
                    "kind": "terminal", "sealed": True, "state": "ended", "group": group,
                    "sender": f"{group}:{generation}", "generation": generation, "call_id": call_id,
                    "attempt": attempt, "ownership": ownership, "digest": digest, "deadline": deadline,
                    "received_at": entry["received_at"], "ended_at": ended, "observed_at": ended,
                    "response_sha256": "0" * 64 if mode == "body_digest" else sha256(canonical(value)).hexdigest(),
                }
                if mode == "failed_terminal":
                    proof.update(outcome="truncated", upstream_status=200,
                                 response_sha256=sha256(canonical(value)[:8]).hexdigest())
                with receiver.lock:
                    receiver.active[group] -= 1
                    receiver.completed[key] = proof
                if drop:
                    self.close_connection = True
                    return
                if mode == "failed_terminal":
                    self.reply(502, proof=receiver.signed(proof))
                    return
                try:
                    self.reply(200, value, receiver.signed(proof))
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                    self.close_connection = True

        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "격리 시험 수신기")])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256())
        )
        cert_path, key_path = path / "receiver.crt", path / "receiver.key"
        cert_path.write_bytes(cert.public_bytes(Encoding.PEM))
        key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        self.client_context = ssl.create_default_context(cafile=str(cert_path))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def signed(self, body):
        from nori_ai_broker.model_contract import canonical

        return {"body": body, "signature": encode_base64url(self.signer.sign(canonical(body)))}

    def evidence(self, config):
        from nori_ai_broker.model_contract import fingerprint

        return {
            group: self.signed({
                "kind": "registration", "group": group, "fingerprint": fingerprint(config),
                "one_shot": True, "generation_fence": True, "per_call_termination": True,
                "input_token_bound": "utf8_bytes_plus_registered_overhead",
            })
            for group in config["groups"]
        }

    def config(self, registration, *, n=4, q=6, group_limit=1, batch_turn=2, shared=False, estimated=False):
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        key = encode_base64url(self.signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        groups, pools, endpoints, profiles = {}, {}, {}, {}
        for name in ("a", "b"):
            group = "gpu-a" if shared else f"gpu-{name}"
            groups[group] = {
                "physical_identity": group, "limit": group_limit, "batch_turn": batch_turn, "control_url": self.url,
                "controller_key": key, "control_credential": "controller",
            }
            pools[f"pool-{name}"] = {"group": group, "server_identity": f"server-{name}", "limit": group_limit}
            endpoints[name] = {
                "url": f"{self.url}/{name}/v1", "pool": f"pool-{name}", "limit": group_limit, "credential": name,
            }
            for role in (
                "classification", "writing", "query_embedding", "ingest_embedding", "preparation",
            ):
                profile = {
                    "transport": "vllm-openai", "role": role, "endpoint": name, "quality": "validated",
                    "model": "chat-model", "tokenizer": "test-tokenizer", "template": "test-template",
                    "timeout_seconds": 5, "input_tokens": 512, "output_tokens": 128,
                    "context_tokens": 640, "evidence_tokens": 128, "template_token_overhead": 32,
                    "prompt": "요청 내용에 맞는 JSON 객체를 작성합니다.",
                    "output_schema": {
                        "type": "object", "properties": {"decision": {"type": "string"}},
                        "required": ["decision"], "additionalProperties": False,
                    },
                }
                if role.endswith("embedding"):
                    profile.update(
                        model="embed-model", prompt="", output_schema=None, batch_size=2 if role == "ingest_embedding" else 1,
                        embedding={"weights": "a" * 64, "tokenizer": "test-tokenizer", "pooling": "cls",
                                   "normalize": True, "preprocessing": "fixed-v1", "dimensions": 2},
                    )
                if role == "writing":
                    profile.update(input_tokens=8192, evidence_tokens=7000, context_tokens=8320)
                profiles[f"{name}-{role}"] = profile
        return {
            "revision": "phase2-" + secrets.token_hex(6), "registration_revision": "signed-test-label",
            "running": n, "waiting": q,
            "groups": groups, "pools": pools, "endpoints": endpoints, "profiles": profiles,
            "routing": {"method": "estimated_completion" if estimated else "utilization", "minimum_samples": 2},
            "systems": {
                f"system-{name}": {"running": n, "waiting": q, "call_budget": 5,
                                   "routes": {p["role"]: [key] for key, p in profiles.items() if key.startswith(name)}}
                for name in ("a", "b")
            },
        }


@pytest.fixture
def receiver(tmp_path):
    model = ModelReceiver(tmp_path)
    model.thread.start()
    try:
        yield model
    finally:
        model.execute_gate.set()
        model.queue_gate.set()
        model.server.shutdown()
        model.thread.join(timeout=4)
        model.server.server_close()


@pytest.fixture
def activate(receiver, registration):
    from nori_ai_broker.db import open_pool
    from nori_ai_broker.runtime import activate_runtime

    async def apply(config, evidence=None):
        async with (open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool,
                    httpx.AsyncClient(trust_env=False) as http):
            return await activate_runtime(
                pool, http, config, receiver.evidence(config) if evidence is None else evidence, registration,
            )

    return apply


class LiveEgress(LiveBroker):
    def __init__(self, conninfo, receiver):
        from nori_ai_broker.model_egress import Secrets, create_app as create_egress

        self.credential = secrets.token_urlsafe(40)
        self.secrets = Secrets(receiver.path, self.credential)
        self.app = create_egress(conninfo=conninfo, secrets=self.secrets, verify=receiver.client_context)
        self.server = uvicorn.Server(uvicorn.Config(
            self.app, log_level="error", lifespan="on", access_log=False, timeout_graceful_shutdown=2,
        ))
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.addr = self.sock.getsockname()
        self.url = f"http://{self.addr[0]}:{self.addr[1]}"
        self.thread = threading.Thread(
            target=lambda: asyncio.run(self.serve(), loop_factory=asyncio.SelectorEventLoop), daemon=True,
        )
        self.client = httpx.Client(base_url=self.url, timeout=8, trust_env=False)


@pytest.fixture
def egress(database, receiver):
    url = os.getenv("NORI_BROKER_TEST_EGRESS_DSN")
    if not url:
        pytest.skip("격리 시험 DB의 전용 집행기 DSN이 필요합니다")
    with LiveEgress(url, receiver) as running:
        yield running


@pytest.fixture
def real_receiver_egress(database):
    from types import SimpleNamespace

    url = os.getenv("NORI_BROKER_TEST_EGRESS_DSN")
    if not url:
        pytest.skip("격리 시험 DB의 전용 집행기 DSN이 필요합니다")

    def connect(receiver):
        (receiver.send_dir / "controller").write_text(receiver.controller, encoding="ascii")
        return LiveEgress(url, SimpleNamespace(path=receiver.send_dir, client_context=receiver.verify))

    return connect


@pytest.fixture
def model_invocations(monkeypatch):
    from nori_ai_broker.model_adapter import LangChainChatModel, LangChainEmbeddings

    calls = []
    chat = LangChainChatModel.ainvoke
    query = LangChainEmbeddings.aembed_query
    documents = LangChainEmbeddings.aembed_documents

    async def observe_chat(model, call, config=None):
        calls.append((call.call_id, model.profile.role, model.profile.model, "chat"))
        return await chat(model, call, config)

    async def observe_query(model, text):
        calls.append((model.call.call_id, model.profile.role, model.profile.model, "query"))
        return await query(model, text)

    async def observe_documents(model, texts):
        calls.append((model.call.call_id, model.profile.role, model.profile.model, "documents"))
        return await documents(model, texts)

    monkeypatch.setattr(LangChainChatModel, "ainvoke", observe_chat)
    monkeypatch.setattr(LangChainEmbeddings, "aembed_query", observe_query)
    monkeypatch.setattr(LangChainEmbeddings, "aembed_documents", observe_documents)
    return calls


CONFIG_ROOT = Path(__file__).resolve().parents[1] / "config" / "systems"
CONTRACT_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "protocol-v2"


def _fixture_tools(name):
    payload = read_json((CONTRACT_FIXTURES / name).read_bytes())
    return {
        tool["toolId"]: ToolContract(tool["inputSchema"], tool["outputSchema"], frozenset(tool["requiredPermissions"]))
        for tool in payload["tools"]
    }


HEADER_TOOLS = _fixture_tools("contract-header.json")
TC_TOOLS = _fixture_tools("contract-tc.json")


def workflow(name):
    tools = TC_TOOLS if name == "tc" else HEADER_TOOLS
    return _workflow(CONFIG_ROOT / f"{name}.yaml", HostRegistration("", "", "", "", "", 8, "", tools))[0]


def span(question, excerpt, start=0):
    at = question.index(excerpt, start)
    return {"start": at, "end": at + len(excerpt)}


def explicit(question, text):
    return {"kind": "EXPLICIT", "span": span(question, text), "ref": None}


def target_ref(key, kind="REQUEST"):
    return {"kind": kind, "span": None, "ref": key}


def need(question, intent, outputs, *, text=None, target=None, period=None, ref=None, dependencies=(),
         resume=None, action="READ", missing=(), operation=None):
    return {"span": span(question, text or question), "intent": intent, "action": action,
            "target": target or {"kind": "NONE", "span": None, "ref": None},
            "periodSpan": span(question, period) if period else None, "periodRef": ref,
            "outputs": outputs, "missingFields": list(missing), "operation": operation,
            "dependsOn": list(dependencies), "resumeNeedId": resume}


def classification(*needs, overflow=None, presentation=None):
    return {"needs": list(needs), "overflowSpan": overflow, "presentation": presentation}
