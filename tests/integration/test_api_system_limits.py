import asyncio
import json
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from threading import Event
from time import monotonic

import pytest
from psycopg import sql

from nori_ai_broker.db import BrokerConnection
from nori_ai_broker.registration import RegistrationRevision

from test_admission_sse import blocked_requests, job_path, record_frames, submit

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
    from nori_ai_broker import api

    a, b = signers
    db = database.admin
    block_events = Event()
    handshake_count = 0
    handshakes_entered = Event()
    initial = 6
    waiting = 64 - initial
    execute = BrokerConnection.execute
    verify = api.verify_actor

    async def block_a_events(self, query, params=None, **kwargs):
        if block_events.is_set() and isinstance(query, str) and a.system in (params or ()):
            if "SELECT 1 FROM broker.job j" in query or "SELECT j.terminal_at, e.id" in query:
                await execute(self, "SELECT pg_advisory_xact_lock(%s)", (EVENTS_LOCK,))
        return await execute(self, query, params, **kwargs)

    def observe_actor(assertion, service, **kwargs):
        nonlocal handshake_count
        actor = verify(assertion, service, **kwargs)
        if block_events.is_set() and actor.system_id == a.system:
            handshake_count += 1
            if handshake_count == waiting:
                handshakes_entered.set()
        return actor

    monkeypatch.setattr(BrokerConnection, "execute", block_a_events)
    monkeypatch.setattr(api, "verify_actor", observe_actor)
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


def test_pool_exhaustion_fails_fast_then_recovers(launch, signers, database, monitor, eventually):
    b = signers[1]
    db = database.admin
    with launch(admission_concurrency=1) as broker, ThreadPoolExecutor(max_workers=1) as workers:
        with block_audit_for(db, b.system), db.transaction():
            db.execute("SELECT 1 FROM broker.admission_gate FOR UPDATE")
            with advisory_lock(db, AUDIT_LOCK):
                started = monotonic()
                pending = workers.submit(submit, broker, b, "pool-b")
                eventually(lambda: blocked_requests(monitor, AUDIT_INSERT) == 1)
                # 감사에서 예산 일부를 사용한 뒤 공용 gate에서 남은 예산을 소비합니다.
                assert not Event().wait(0.75)
            eventually(lambda: blocked_requests(monitor, "%broker.admission_gate%") == 1)
            unavailable = pending.result(timeout=6)
            assert unavailable.status_code == 503
            assert unavailable.headers["retry-after"] == "1"
            assert unavailable.json()["requestId"]
            assert monotonic() - started <= 3.25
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
    execute = BrokerConnection.execute

    async def locked_poll(self, query, params=None, **kwargs):
        if block_poll.is_set() and isinstance(query, str) and "SELECT j.terminal_at, e.id" in query:
            await execute(self, "SELECT pg_advisory_xact_lock(%s)", (EVENTS_LOCK,))
        return await execute(self, query, params, **kwargs)

    monkeypatch.setattr(BrokerConnection, "execute", locked_poll)
    with launch(heartbeat=0.1, stream_limit=1) as broker:
        path = job_path(submit(broker, a, "poll-timeout").json()) + "/events"
        with open_events(broker, path, a) as lines:
            assert next(lines) == ":connected"
            cursor = next(record_frames(lines))["id"]
            with advisory_lock(db, EVENTS_LOCK):
                block_poll.set()
                eventually(lambda: blocked_requests(monitor, "%pg_advisory_xact_lock%") == 1)
                started = monotonic()
                assert not list(record_frames(lines))
                assert monotonic() - started <= 3.25
                assert blocked_requests(monitor, "%pg_advisory_xact_lock%") == 0
                block_poll.clear()
        with open_events(broker, path, a, last_id=cursor) as lines:
            assert next(lines) == ":connected"


def test_admission_deadline_does_not_wait_for_cancelled_db_cleanup(launch, signers, monkeypatch):
    a = signers[0]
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
            started = monotonic()
            response = submit(broker, a, "cleanup")
            assert (response.status_code, response.headers["retry-after"]) == (503, "1")
            assert monotonic() - started <= 3.25
            assert cleaning.wait(1) and not returned.is_set()
        finally:
            broker.loop.call_soon_threadsafe(release.set)
        assert returned.wait(2)
        monkeypatch.setattr(store, "admit_job", admit)
        assert submit(broker, a, "cleanup").status_code == 202
