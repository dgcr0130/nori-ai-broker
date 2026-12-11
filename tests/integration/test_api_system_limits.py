import asyncio
import json
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest
from psycopg import sql
from psycopg_pool import PoolTimeout
from starlette.responses import StreamingResponse

from nori_ai_broker import api
from nori_ai_broker.db import API_SYSTEM_CONNECTIONS, BrokerConnection
from nori_ai_broker.registration import RegistrationRevision

from test_admission_sse import (
    QUESTION,
    RESPONSE_DEADLINE,
    blocked_requests,
    count,
    job_path,
    observe_asgi_response,
    record_frames,
    request_with_delayed_body,
    submit,
)

pytestmark = pytest.mark.postgres
AUDIT_LOCK = 829407
EVENTS_LOCK = 829408
AUDIT_INSERT = "%INSERT INTO broker.audit_event%"


def assert_queue_full(response):
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    response.read()
    assert response.json() == {"error": "QUEUE_FULL"}


@contextmanager
def advisory_lock(db, key):
    db.execute("SELECT pg_advisory_lock(%s)", (key,))
    try:
        yield
    finally:
        db.execute("SELECT pg_advisory_unlock(%s)", (key,))


@contextmanager
def block_audit_for(db, system, *, event="API_REQUEST"):
    db.execute(sql.SQL("""
        CREATE FUNCTION broker.test_block_api_audit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.event_type = {} AND NEW.owner_system IS NOT DISTINCT FROM {} THEN
                PERFORM pg_advisory_xact_lock({});
            END IF;
            RETURN NEW;
        END;
        $$
    """).format(sql.Literal(event), sql.Literal(system), sql.Literal(AUDIT_LOCK)))
    db.execute("""
        CREATE TRIGGER test_block_api_audit BEFORE INSERT ON broker.audit_event
        FOR EACH ROW EXECUTE FUNCTION broker.test_block_api_audit()
    """)
    try:
        yield
    finally:
        db.execute("DROP TRIGGER test_block_api_audit ON broker.audit_event")
        db.execute("DROP FUNCTION broker.test_block_api_audit()")


@pytest.fixture
def ingress_without_postgres(registration, monkeypatch):
    monkeypatch.setenv("NORI_BROKER_PRE_MODEL", "false")
    app = api.create_app(admission_concurrency=8, stream_limit=64, registration=registration, cursor_key=b"t" * 32)
    app.state.pool = object()
    app.state.registration = registration
    app.state.ingress_tasks = set()
    app.state.ingress_validation = api.IngressValidation(registration.systems)
    app.state.notifications = api.EventNotifications()
    audits, admissions, cursors = [], [], []

    async def write_audit(_pool, event, _request_id, *, system, **_):
        audits.append((event, system))

    async def admit_job(actor, data, *_):
        admissions.append((actor.system_id, data.masked_question))
        return {"status": "QUEUED"}

    async def validate_cursor(_pool, actor, *_):
        cursors.append(actor.system_id)
        return 0

    app.state.jobs = SimpleNamespace(admit_job=admit_job)
    monkeypatch.setattr(api, "write_audit", write_audit)
    monkeypatch.setattr(api, "validate_cursor", validate_cursor)
    try:
        yield SimpleNamespace(app=app), audits, admissions, cursors
    finally:
        app.state.ingress_validation.executor.shutdown()


def assert_deadline_response(sent, times):
    assert [message["type"] for message in sent] == ["http.response.start", "http.response.body"]
    assert sent[0]["status"] == 503
    assert dict(sent[0]["headers"])[b"retry-after"] == b"1"
    response = json.loads(sent[1]["body"])
    assert response.keys() == {"message", "requestId"}
    assert response["message"] == api.UNAVAILABLE_MESSAGE and response["requestId"]
    # 운영 기한 3초를 유지하고 기존 ASGI 타이머 관측 여유만 사용합니다.
    assert 2.95 <= times["headers"] - times["entry"] <= RESPONSE_DEADLINE


@pytest.mark.parametrize("stage", ["verify_service", "read_json", "verify_actor", "admission_input"])
def test_sync_validation_reaches_asgi_deadline_before_work_finishes(
    stage, ingress_without_postgres, signers, monkeypatch,
):
    broker, audits, admissions, _ = ingress_without_postgres
    signer = signers[0]
    path = "/v1/query"
    times = observe_asgi_response(monkeypatch, "POST", path)
    started, release, finished = Event(), Event(), Event()
    operation = getattr(api, stage)
    slow_service = stage == "verify_service"

    def slow_operation(*args, **kwargs):
        started.set()
        release.wait(4 if slow_service else 1)
        try:
            return operation(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(api, stage, slow_operation)
    try:
        sent, body_finished = asyncio.run(request_with_delayed_body(
            broker, "POST", path, signer.headers(job=True), json.dumps({"query": QUESTION}).encode(), 2.85,
        ))
        assert_deadline_response(sent, times)
        assert started.is_set() and not finished.is_set()
        if slow_service:
            assert body_finished is None
        else:
            assert 2.8 <= body_finished - times["entry"] < 3
    finally:
        release.set()
    assert finished.wait(1)
    assert not admissions
    assert audits == ([("API_REQUEST", signer.system)] if stage == "admission_input" else [])


@pytest.mark.parametrize("spec_version", ["2.0", "2.4"])
def test_sse_handshake_deadline_sends_one_response_before_stream_headers(
    spec_version, ingress_without_postgres, signers, monkeypatch,
):
    broker, audits, _, cursors = ingress_without_postgres
    signer = signers[0]
    path = "/v1/analyses/00000000-0000-0000-0000-000000000001/events"
    times = observe_asgi_response(monkeypatch, "GET", path)
    stream_response = StreamingResponse.stream_response
    entered = False

    async def delay_headers(self, send):
        nonlocal entered
        entered = True
        await asyncio.sleep(0.4)
        await stream_response(self, send)

    async def call(scope, receive, send):
        scope["asgi"]["spec_version"] = spec_version
        await broker.app(scope, receive, send)

    monkeypatch.setattr(StreamingResponse, "stream_response", delay_headers)
    sent, body_finished = asyncio.run(request_with_delayed_body(
        SimpleNamespace(app=call), "GET", path, signer.headers(), b"{}", 2.85,
    ))
    assert_deadline_response(sent, times)
    assert entered and body_finished is not None
    assert audits == [("API_REQUEST", signer.system)]
    assert cursors == [signer.system]
    assert not broker.app.state.ingress_tasks


def test_admission_masks_adjacent_emails_after_long_plain_text(ingress_without_postgres, signers, monkeypatch):
    broker, audits, admissions, _ = ingress_without_postgres
    signer = signers[0]
    path = "/v1/query"
    times = observe_asgi_response(monkeypatch, "POST", path)
    plain_text = "a" * 30_000
    sent, body_finished = asyncio.run(request_with_delayed_body(
        broker, "POST", path, signer.headers(job=True),
        json.dumps({"query": f"{plain_text} a@b.c+d@e.f"}).encode(), 2.5,
    ))
    assert body_finished is not None
    assert sent[0]["status"] == 202
    assert times["headers"] - times["entry"] <= RESPONSE_DEADLINE
    assert audits == [("API_REQUEST", signer.system)]
    assert admissions == [(signer.system, plain_text + " [마스킹][마스킹]")]


def test_running_validation_keeps_its_system_slots_after_request_timeout():
    validation = api.IngressValidation(("system-a", "system-b"))
    started, release = Event(), Event()
    calls = []

    def wait_for_release(call):
        calls.append(call)
        if len(calls) == 2:
            started.set()
        release.wait(2)

    async def exercise():
        loop = asyncio.get_running_loop()
        running = [asyncio.create_task(validation.run(
            loop.time() + 0.5, wait_for_release, call, system="system-a",
        )) for call in range(2)]
        try:
            assert await asyncio.to_thread(started.wait, 1)
            for request in running:
                with pytest.raises(PoolTimeout):
                    await request
            with pytest.raises(PoolTimeout):
                await validation.run(loop.time() + 0.05, wait_for_release, "excess", system="system-a")
            assert sorted(calls) == [0, 1]
            end = loop.time() + 0.5
            assert await validation.run(end, str, "service") == "service"
            assert await validation.run(end, str, "system-b", system="system-b") == "system-b"
        finally:
            release.set()
            await asyncio.gather(*running, return_exceptions=True)
        assert await validation.run(loop.time() + 0.5, str, "system-a", system="system-a") == "system-a"

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        validation.executor.shutdown()


@pytest.mark.parametrize("limit", [8, 2])
def test_admission_storm_from_a_keeps_b_admission(
    limit, launch, registration_files, signers, database, monitor, eventually,
):
    a, b = signers
    db = database.admin
    storm_size = 30
    path, raw = registration_files
    raw["queueLimit"] = storm_size + 2
    raw["systems"][a.system]["queueLimit"] = storm_size + 1
    path.write_text(json.dumps(raw), encoding="utf-8")

    with (
        launch(RegistrationRevision.from_file(path), admission_concurrency=limit) as broker,
        ThreadPoolExecutor(max_workers=storm_size) as workers,
        block_audit_for(db, a.system),
    ):
        with advisory_lock(db, AUDIT_LOCK):
            a_held = [workers.submit(submit, broker, a, f"storm-a-{i}") for i in range(limit)]
            eventually(lambda: blocked_requests(monitor, AUDIT_INSERT) >= min(6, limit))
            a_excess = [
                workers.submit(submit, broker, a, f"storm-a-{i}")
                for i in range(limit, storm_size)
            ]
            started = monotonic()
            accepted = submit(broker, b, "storm-b")
            assert accepted.status_code == 202
            assert monotonic() - started <= 3
            for pending in a_excess:
                assert_queue_full(pending.result(timeout=3))
            assert blocked_requests(monitor, AUDIT_INSERT) == min(6, limit)

        assert [pending.result().status_code for pending in a_held] == [202] * limit
        rows = db.execute("""
            SELECT owner_system, count(*) AS n FROM broker.audit_event
            WHERE event_type = 'API_REQUEST' GROUP BY owner_system
        """).fetchall()
        assert {row["owner_system"]: row["n"] for row in rows} == {a.system: limit, b.system: 1}
        assert db.execute(
            "SELECT count(*) AS n FROM broker.job WHERE owner_system = %s", (b.system,),
        ).fetchone()["n"] == 1
        assert submit(broker, a, "storm-a-recovered").status_code == 202


@contextmanager
def open_events(broker, path, signer, *, last_id=None):
    headers = signer.headers()
    if last_id is not None:
        headers["Last-Event-ID"] = last_id
    with broker.client.stream("GET", path, headers=headers) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        yield response.iter_lines()


def test_stream_storm_from_a_is_capped_per_system(launch, signers, database, monitor, eventually, monkeypatch):
    a, b = signers
    db = database.admin
    seen_cursors = []
    block_cursors = Event()
    execute = BrokerConnection.execute

    async def observe_cursor(self, query, params=None, **kwargs):
        if isinstance(query, str) and "SELECT 1 FROM broker.job j" in query and params[1] == a.system:
            seen_cursors.append(params[0])
            if block_cursors.is_set():
                await execute(self, "SELECT pg_advisory_xact_lock(%s)", (EVENTS_LOCK,))
        return await execute(self, query, params, **kwargs)

    monkeypatch.setattr(BrokerConnection, "execute", observe_cursor)
    with launch(stream_limit=2) as broker, ThreadPoolExecutor(max_workers=2) as workers:
        a_jobs = [submit(broker, a, f"stream-a-{i}").json() for i in range(2)]
        a_paths = [job_path(job) + "/events" for job in a_jobs]
        b_path = job_path(submit(broker, b, "stream-b").json()) + "/events"

        def read_first(path):
            with open_events(broker, path, a) as lines:
                return next(lines)

        with advisory_lock(db, EVENTS_LOCK):
            block_cursors.set()
            pending = [workers.submit(read_first, path) for path in a_paths]
            eventually(lambda: blocked_requests(monitor, "%pg_advisory_xact_lock%") >= 2)
            with broker.client.stream("GET", a_paths[0], headers=a.headers()) as excess:
                assert_queue_full(excess)
            assert len(seen_cursors) == 2
            with open_events(broker, b_path, b) as lines:
                assert next(lines) == ":connected"
            block_cursors.clear()
        assert [request.result() for request in pending] == [":connected"] * 2

        with open_events(broker, a_paths[0], a) as first, open_events(broker, a_paths[1], a) as second:
            assert next(first) == next(second) == ":connected"
            cursor_calls = len(seen_cursors)
            with broker.client.stream("GET", a_paths[0], headers=a.headers()) as excess:
                assert_queue_full(excess)
            assert len(seen_cursors) == cursor_calls

        eventually(lambda: not broker.app.state.notifications.waiters)
        with open_events(broker, a_paths[1], a) as reopened:
            assert next(reopened) == ":connected"


def test_stream_database_budget_covers_open_polls_and_new_cursors(
    launch, signers, database, monitor, eventually, monkeypatch,
):
    a, b = signers
    db = database.admin
    block_events = Event()
    handshake_count = 0
    handshakes_entered = Event()
    initial = 6
    waiting = 64 - initial
    execute = BrokerConnection.execute
    audit = api.write_audit

    async def block_a_events(self, query, params=None, **kwargs):
        if block_events.is_set() and isinstance(query, str) and a.system in (params or ()):
            if "SELECT 1 FROM broker.job j" in query or "SELECT j.terminal_at, e.id" in query:
                await execute(self, "SELECT pg_advisory_xact_lock(%s)", (EVENTS_LOCK,))
        return await execute(self, query, params, **kwargs)

    async def observe_admitted_handshake(pool, event, request_id, *, system, **kwargs):
        nonlocal handshake_count
        if block_events.is_set() and system == a.system:
            handshake_count += 1
            if handshake_count == waiting:
                handshakes_entered.set()
        await audit(pool, event, request_id, system=system, **kwargs)

    monkeypatch.setattr(BrokerConnection, "execute", block_a_events)
    monkeypatch.setattr(api, "write_audit", observe_admitted_handshake)
    with launch() as broker, ThreadPoolExecutor(max_workers=waiting + 1) as workers, ExitStack() as streams:
        a_path = job_path(submit(broker, a, "stream-poll-a").json()) + "/events"
        b_path = job_path(submit(broker, b, "stream-poll-b").json()) + "/events"
        incoming = [streams.enter_context(open_events(broker, a_path, a)) for _ in range(initial)]
        assert [next(lines) for lines in incoming] == [":connected"] * initial

        def handshake():
            with open_events(broker, a_path, a) as lines:
                return next(lines)

        with advisory_lock(db, EVENTS_LOCK):
            block_events.set()
            eventually(lambda: blocked_requests(monitor, "%pg_advisory_xact_lock%") >= initial)
            pending = [workers.submit(handshake) for _ in range(waiting)]
            assert handshakes_entered.wait(timeout=2.5)
            with broker.client.stream("GET", a_path, headers=a.headers()) as excess:
                assert_queue_full(excess)
            started = monotonic()
            admission = workers.submit(submit, broker, b, "stream-b-concurrent")
            with open_events(broker, b_path, b) as lines:
                assert next(lines) == ":connected"
                event = next(record_frames(lines))
            with open_events(broker, b_path, b, last_id=event["id"]) as lines:
                assert next(lines) == ":connected"
            assert admission.result().status_code == 202
            assert monotonic() - started <= 3
            assert event["event"] == "job.queued"
            assert blocked_requests(monitor, "%pg_advisory_xact_lock%") == initial
            block_events.clear()
        assert [request.result() for request in pending] == [":connected"] * waiting


def test_expired_authentication_takes_precedence_over_full_stream_slots(launch, signers, database, monkeypatch):
    a = signers[0]
    auth_started = Event()
    auth_finished = Event()
    release_auth = Event()
    verify_actor = api.verify_actor

    def verify_across_deadline(*args, **kwargs):
        actor = verify_actor(*args, **kwargs)
        auth_started.set()
        release_auth.wait(1)
        auth_finished.set()
        return actor

    with launch(stream_limit=1) as broker:
        path = job_path(submit(broker, a, "expired-sse-auth").json()) + "/events"
        with open_events(broker, path, a) as held:
            assert next(held) == ":connected"
            with broker.client.stream("GET", path, headers=a.headers()) as excess:
                assert_queue_full(excess)
            audits = count(database.admin, "audit_event")

            times = observe_asgi_response(monkeypatch, "GET", path)
            monkeypatch.setattr(api, "verify_actor", verify_across_deadline)
            try:
                sent, body_finished = broker.run(
                    request_with_delayed_body(broker, "GET", path, a.headers(), b"{}", 2.9)
                )
                assert body_finished is not None and 2.85 <= body_finished - times["entry"] < 3
                assert auth_started.is_set() and not auth_finished.is_set()
                assert 2.95 <= times["headers"] - times["entry"] <= RESPONSE_DEADLINE
            finally:
                release_auth.set()
            assert auth_finished.wait(1)
            assert sent[0]["status"] == 503
            assert dict(sent[0]["headers"])[b"retry-after"] == b"1"
            response = json.loads(sent[1]["body"])
            assert response.keys() == {"message", "requestId"}
            assert response["message"] == api.UNAVAILABLE_MESSAGE and response["requestId"]
            assert count(database.admin, "audit_event") == audits


def test_slow_body_and_locked_admission_share_ingress_deadline(broker, signers, database, monitor, eventually, monkeypatch):
    a = signers[0]
    db = database.admin
    path = "/v1/query"
    times = observe_asgi_response(monkeypatch, "POST", path)
    headers = a.headers(job=True, key="slow-body-locked-admission")
    payload = json.dumps({"query": QUESTION}).encode()
    with ThreadPoolExecutor(max_workers=1) as workers, db.transaction():
        db.execute("SELECT 1 FROM broker.admission_gate FOR UPDATE")
        pending = workers.submit(
            broker.run, request_with_delayed_body(broker, "POST", path, headers, payload, 2.5),
        )
        eventually(lambda: blocked_requests(monitor, "%broker.admission_gate%") == 1)
        sent, body_finished = pending.result(timeout=6)
        assert body_finished is not None
        assert 2.45 <= body_finished - times["entry"] < 3
        assert sent[0]["status"] == 503
        assert dict(sent[0]["headers"])[b"retry-after"] == b"1"
        response = json.loads(sent[1]["body"])
        assert response["message"] == api.UNAVAILABLE_MESSAGE and response["requestId"]
        elapsed = times["headers"] - times["entry"]
        assert 2.95 <= elapsed <= RESPONSE_DEADLINE


def test_pool_exhaustion_fails_fast_then_recovers(launch, signers, database, monitor, eventually, monkeypatch):
    b = signers[1]
    db = database.admin
    times = observe_asgi_response(monkeypatch, "POST", "/v1/query")
    with launch(admission_concurrency=1) as broker, ThreadPoolExecutor(max_workers=1) as workers:
        with block_audit_for(db, b.system), db.transaction():
            db.execute("SELECT 1 FROM broker.admission_gate FOR UPDATE")
            with advisory_lock(db, AUDIT_LOCK):
                pending = workers.submit(submit, broker, b, "pool-b")
                eventually(lambda: blocked_requests(monitor, AUDIT_INSERT) == 1)
                # 감사에서 예산 일부를 사용한 뒤 공용 gate에서 남은 예산을 소비합니다.
                assert not Event().wait(0.75)
            eventually(lambda: blocked_requests(monitor, "%broker.admission_gate%") == 1)
            unavailable = pending.result(timeout=6)
            assert unavailable.status_code == 503
            assert unavailable.headers["retry-after"] == "1"
            assert unavailable.json()["requestId"]
            elapsed = times["headers"] - times["entry"]
            assert elapsed <= RESPONSE_DEADLINE
        eventually(lambda: blocked_requests(monitor, "%broker.admission_gate%") == 0)
        accepted = submit(broker, b, "pool-b")
        assert accepted.status_code == 202
        assert submit(broker, b, "pool-b").json() == accepted.json()
        assert db.execute(
            "SELECT count(*) AS n FROM broker.job WHERE owner_system = %s", (b.system,),
        ).fetchone()["n"] == 1


@pytest.mark.parametrize("verified_service", [False, True])
def test_rejected_auth_audits_have_bounded_checkouts(
    verified_service, launch, signers, database, monitor, eventually,
):
    a, b = signers
    db = database.admin
    system = a.system if verified_service else None
    requests = 8 if verified_service else 1
    limit = 6 if verified_service else 1
    bad_headers = a.headers(claims=b.claims()) if verified_service else {}
    with (
        launch() as broker, ThreadPoolExecutor(max_workers=requests) as workers,
        block_audit_for(db, system, event="AUTH_REJECTED"),
    ):
        with advisory_lock(db, AUDIT_LOCK):
            failed_auth = [
                workers.submit(broker.client.get, "/v1/conversations", headers=bad_headers) for _ in range(requests)
            ]
            eventually(lambda: blocked_requests(monitor, AUDIT_INSERT) >= limit)
            if not verified_service:
                rejected_at = monotonic()
                overloaded = broker.client.get("/v1/conversations")
                assert overloaded.status_code == 503 and overloaded.headers["retry-after"] == "1"
                assert monotonic() - rejected_at <= 1
            started = monotonic()
            assert submit(broker, b, "auth-b").status_code == 202
            assert monotonic() - started <= 3
            assert blocked_requests(monitor, AUDIT_INSERT) == limit
        assert [reply.result(timeout=5).status_code for reply in failed_auth] == [401] * requests


def test_sse_disconnect_during_cursor_query_releases_request_slot(
    launch, signers, database, monitor, eventually, monkeypatch,
):
    a = signers[0]
    db = database.admin
    execute = BrokerConnection.execute

    async def block_cursor(self, query, params=None, **kwargs):
        if isinstance(query, str) and "SELECT 1 FROM broker.job j" in query:
            await execute(self, "SELECT pg_advisory_xact_lock(%s)", (EVENTS_LOCK,))
        return await execute(self, query, params, **kwargs)

    monkeypatch.setattr(BrokerConnection, "execute", block_cursor)
    with launch(stream_limit=1) as broker:
        job = submit(broker, a, "disconnected-cursor").json()
        path = job_path(job) + "/events"
        with advisory_lock(db, EVENTS_LOCK), socket.create_connection(broker.addr) as connection:
            headers = "".join(f"{name}: {value}\r\n" for name, value in a.headers().items())
            request = f"GET {path} HTTP/1.1\r\nHost: localhost\r\n{headers}\r\n"
            connection.sendall(request.encode("ascii"))
            eventually(lambda: blocked_requests(monitor, "%pg_advisory_xact_lock%") == 1)
            connection.shutdown(socket.SHUT_RDWR)
            eventually(lambda: blocked_requests(monitor, "%pg_advisory_xact_lock%") == 0, seconds=2)
        with open_events(broker, path, a) as events:
            assert next(events) == ":connected"


def test_open_stream_poll_times_out_then_reconnects_from_cursor(
    launch, signers, database, monitor, eventually, monkeypatch,
):
    a = signers[0]
    db = database.admin
    block_poll = Event()
    cleaning = Event()
    release_cleanup = asyncio.Event()
    execute = BrokerConnection.execute
    blocked_connection = None

    async def locked_poll(self, query, params=None, **kwargs):
        nonlocal blocked_connection
        if block_poll.is_set() and isinstance(query, str) and "SELECT j.terminal_at, e.id" in query:
            blocked_connection = self
            await execute(self, "SELECT pg_advisory_xact_lock(%s)", (EVENTS_LOCK,))
        return await execute(self, query, params, **kwargs)

    monkeypatch.setattr(BrokerConnection, "execute", locked_poll)
    with launch(heartbeat=0.1, stream_limit=1) as broker:
        job = job_path(submit(broker, a, "poll-timeout").json())
        path = job + "/events"
        times = observe_asgi_response(monkeypatch, "GET", path)
        pool = broker.app.state.pool
        connection = pool.connection
        putconn = pool.putconn
        poll_started = None

        @asynccontextmanager
        async def timed_connection(*args, **kwargs):
            nonlocal poll_started
            if block_poll.is_set() and poll_started is None:
                poll_started = asyncio.get_running_loop().time()
            async with connection(*args, **kwargs) as db_connection:
                yield db_connection

        async def delay_poll_return(db_connection):
            if db_connection is blocked_connection:
                cleaning.set()
                await release_cleanup.wait()
            await putconn(db_connection)

        async def database_usage():
            stats = pool.get_stats()
            return (
                len(broker.app.state.ingress_tasks),
                stats["pool_size"] - stats["pool_available"],
                pool._api_connections[a.system]._value,
            )

        monkeypatch.setattr(pool, "connection", timed_connection)
        monkeypatch.setattr(pool, "putconn", delay_poll_return)
        with open_events(broker, path, a) as lines:
            assert next(lines) == ":connected"
            assert times["headers"] - times["entry"] <= RESPONSE_DEADLINE
            cursor = next(record_frames(lines))["id"]
            with advisory_lock(db, EVENTS_LOCK):
                block_poll.set()
                try:
                    eventually(lambda: blocked_requests(monitor, "%pg_advisory_xact_lock%") == 1)
                    assert not list(record_frames(lines))
                    # 실제 풀 반환을 지연시켜도 마지막 ASGI 프레임은 기한 안에 전송되어야 합니다.
                    assert times["end"] - poll_started <= RESPONSE_DEADLINE
                    assert cleaning.wait(2)
                    assert broker.run(database_usage()) == (1, 1, API_SYSTEM_CONNECTIONS - 1)
                finally:
                    block_poll.clear()
                    broker.loop.call_soon_threadsafe(release_cleanup.set)
                eventually(lambda: blocked_requests(monitor, "%pg_advisory_xact_lock%") == 0)
                eventually(lambda: broker.run(database_usage()) == (0, 0, API_SYSTEM_CONNECTIONS))
        assert broker.client.post(job + "/cancel", headers=a.headers()).status_code == 204
        with open_events(broker, path, a, last_id=cursor) as lines:
            assert next(lines) == ":connected"
            assert [frame["event"] for frame in record_frames(lines)] == ["job.cancelled"]


def test_admission_deadline_does_not_wait_for_cancelled_db_cleanup(launch, signers, monkeypatch):
    a = signers[0]
    times = observe_asgi_response(monkeypatch, "POST", "/v1/query")
    with launch(admission_concurrency=1) as broker:
        store = broker.app.state.jobs
        admit = store.admit_job
        release = asyncio.Event()
        cleaning = Event()
        returned = Event()

        async def lagging_commit(*args):
            try:
                async with store.pool.connection():
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        cleaning.set()
                        await release.wait()
                        raise
            finally:
                returned.set()

        monkeypatch.setattr(store, "admit_job", lagging_commit)
        try:
            response = submit(broker, a, "cleanup")
            assert (response.status_code, response.headers["retry-after"]) == (503, "1")
            elapsed = times["headers"] - times["entry"]
            assert elapsed <= RESPONSE_DEADLINE
            assert cleaning.wait(1) and not returned.is_set()
        finally:
            broker.loop.call_soon_threadsafe(release.set)
        assert returned.wait(2)
        monkeypatch.setattr(store, "admit_job", admit)
        assert submit(broker, a, "cleanup").status_code == 202
