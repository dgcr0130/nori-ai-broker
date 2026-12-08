import asyncio
import json
import os
import secrets
import socket
import threading
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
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
from nori_ai_broker.json_codec import encode_base64url
from nori_ai_broker.registration import RegistrationRevision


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
            "actorJwksFile": f"{system}.jwks", "reviewPermission": "AI_REVIEW",
            "queueLimit": 10, "admissionEnabled": True,
        }
    path = tmp_path / "registration.json"
    raw = {"revision": "test-" + secrets.token_hex(8), "queueLimit": 10, "systems": configs}
    path.write_text(json.dumps(raw), "utf-8")
    return path, raw


@pytest.fixture
def registration(registration_files):
    path, _ = registration_files
    return RegistrationRevision.from_file(path)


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
    with psycopg.connect(migrator, autocommit=True, row_factory=dict_row, connect_timeout=3) as db:
        identity = db.execute("SELECT current_database() AS db, current_user AS role").fetchone()
        assert identity == {"db": "nori_ai_broker", "role": "nori_broker_migrator"}
        db.execute("""
            TRUNCATE broker.admission, broker.audit_event, broker.registration_revision,
                broker.conversation, broker.message, broker.job, broker.reservation, broker.job_event
            RESTART IDENTITY
        """)
        yield TestDatabase(app, db)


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
    def __init__(self, conninfo, registration, cursor_key, heartbeat, clock):
        self.app = create_app(
            conninfo=conninfo, registration=registration, cursor_key=cursor_key,
            heartbeat=heartbeat, **({"clock": clock} if clock is not None else {}),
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

    def run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout=8)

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

    def launch_server(revision=registration, *, heartbeat=0.1, clock=None):
        return LiveBroker(database[0], revision, cursor_key, heartbeat, clock)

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
