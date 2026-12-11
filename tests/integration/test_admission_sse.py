import asyncio
import json
import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from time import time_ns
from uuid import UUID

import psycopg
import pytest

from nori_ai_broker.api import IngressAuthentication
from nori_ai_broker.jobs import CommitResult, Outcome, append_event

pytestmark = pytest.mark.postgres
QUESTION = "설비 통신 기록을 보여 주세요"
QUEUED = "job.queued"
# 같은 이벤트 루프의 타이머 처리에 50ms를 허용하고 3.1초 회귀는 거절합니다.
RESPONSE_DEADLINE = 3.05


def submit(instance, signer, key, body=None, *, path="/v1/query", subject="actor"):
    return instance.client.post(
        path, headers=signer.headers(job=True, key=key, subject=subject),
        json={"query": QUESTION} if body is None else body,
    )


def count(db, table):
    assert table in {"admission", "conversation", "message", "job", "reservation", "job_event", "audit_event"}
    return db.execute(f"SELECT count(*) AS n FROM broker.{table}").fetchone()["n"]


def artifacts(db):
    return {table: count(db, table) for table in (
        "conversation", "message", "job", "reservation", "job_event", "admission"
    )}


def blocked_requests(db, command):
    db.execute("SELECT pg_stat_clear_snapshot()")
    return db.execute("""
        SELECT count(*) AS n FROM pg_stat_activity
        WHERE usename = 'nori_broker_app' AND wait_event_type = 'Lock'
            AND query LIKE %s
    """, (command,)).fetchone()["n"]


def job_path(accepted):
    return f"/v1/analyses/{accepted['jobId']}"


def observe_asgi_response(monkeypatch, method, path):
    times = {}
    call = IngressAuthentication.__call__

    async def observe(self, scope, receive, send):
        if scope["type"] != "http" or (scope["method"], scope["path"]) != (method, path):
            await call(self, scope, receive, send)
            return

        async def timed_send(message):
            if message["type"] == "http.response.start":
                times["headers"] = loop.time()
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                times["end"] = loop.time()
            await send(message)

        loop = asyncio.get_running_loop()
        times.clear()
        times["entry"] = loop.time()
        await call(self, scope, receive, timed_send)

    monkeypatch.setattr(IngressAuthentication, "__call__", observe)
    return times


async def request_with_delayed_body(broker, method, path, headers, payload, delay, *, disconnect=False):
    sent = []
    first_chunk = True
    body_finished = None

    async def receive():
        nonlocal first_chunk, body_finished
        if first_chunk:
            first_chunk = False
            return {"type": "http.request", "body": payload[:1], "more_body": True}
        if body_finished is not None:
            await asyncio.Future()
        await asyncio.sleep(delay)
        if disconnect:
            return {"type": "http.disconnect"}
        body_finished = asyncio.get_running_loop().time()
        return {"type": "http.request", "body": payload[1:], "more_body": False}

    async def send(message):
        sent.append(message)

    await broker.app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": method, "path": path, "query_string": b"",
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
    }, receive, send)
    return sent, body_finished


@pytest.mark.parametrize(("method", "success_status"), [("POST", 202), ("GET", 200)], ids=["admission", "sse"])
def test_request_body_uses_ingress_deadline(broker, signers, database, monkeypatch, method, success_status):
    signer = signers[0]
    if method == "POST":
        path = "/v1/query"
        payload = json.dumps({"query": QUESTION}).encode()
        headers = signer.headers(job=True, key="delayed-body")
    else:
        job = submit(broker, signer, "delayed-sse-body")
        assert job.status_code == 202
        path = job_path(job.json()) + "/events"
        # 정상 SSE 재생을 끝까지 소진해 별도 disconnect 없이 응답을 수거합니다.
        assert broker.client.post(path.removesuffix("/events") + "/cancel", headers=signer.headers()).status_code == 204
        payload = b"{}"
        headers = signer.headers()

    times = observe_asgi_response(monkeypatch, method, path)
    db = database.admin
    audits = count(db, "audit_event")

    def request(delay, *, disconnect=False):
        return broker.run(request_with_delayed_body(broker, method, path, headers, payload, delay, disconnect=disconnect))

    sent, body_finished = request(3.20)
    assert sent and sent[0]["type"] == "http.response.start"
    elapsed = times["headers"] - times["entry"]
    assert 2.95 <= elapsed <= RESPONSE_DEADLINE
    assert body_finished is None
    assert sent[0]["status"] == 503
    assert dict(sent[0]["headers"])[b"retry-after"] == b"1"
    assert json.loads(sent[1]["body"])["requestId"]

    sent, _ = request(0.01, disconnect=True)
    assert not sent
    assert count(db, "audit_event") == audits

    sent, body_finished = request(0.01)
    assert body_finished is not None
    assert sent[0]["status"] == success_status
    assert times["headers"] - times["entry"] <= RESPONSE_DEADLINE


def record_frames(lines):
    event = {}
    for line in lines:
        if not line:
            if event:
                yield event
                event = {}
        elif not line.startswith(":"):
            field, value = line.split(":", 1)
            event[field] = json.loads(value) if field == "data" else value


def start_for_fixture(broker, job_id):
    async def start():
        async with broker.app.state.pool.connection() as conn, conn.transaction():
            await conn.execute("UPDATE broker.job SET status = 'RUNNING', attempt = 1 WHERE id = %s", (job_id,))
            await append_event(conn, job_id, "job.started", {"jobStatus": "RUNNING"})
    broker.run(start())


def test_two_connections_share_one_commit(launch, broker, signers, database, monitor, eventually):
    signer = signers[0]
    _, db = database
    with launch() as other, ThreadPoolExecutor(max_workers=2) as workers:
        with db.transaction():
            db.execute("SELECT id FROM broker.admission_gate WHERE id FOR UPDATE")
            first = workers.submit(submit, broker, signer, "race-key")
            second = workers.submit(submit, other, signer, "race-key")
            eventually(lambda: blocked_requests(monitor, "SELECT runtime_revision FROM broker.admission_gate%") == 2)
            assert not any(artifacts(db).values())
        first, second = first.result(), second.result()
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    assert set(artifacts(db).values()) == {1}
    audits = db.execute("SELECT count(*) AS n FROM broker.audit_event WHERE event_type='JOB_ACCEPTED'").fetchone()
    assert audits["n"] == 1


def test_lost_202_replay_after_restart_retains_attempt_authorization_time_and_reservation(
    launch, signers, database, monitor, eventually
):
    signer = signers[0]
    _, db = database
    body = {"query": QUESTION, "options": {"allowTools": None}}
    request_content = json.dumps(body).encode()
    initial_claims = signer.claims(delegation=True)
    headers = signer.headers(job=True, key="lost-202", claims=initial_claims)

    with launch() as original:
        host, port = original.addr
        with socket.create_connection(original.addr) as tcp:
            with db.transaction():
                db.execute("SELECT id FROM broker.admission_gate WHERE id FOR UPDATE")
                wire = f"POST /v1/query HTTP/1.1\r\nHost: {host}:{port}\r\n"
                wire += "".join(f"{k}: {v}\r\n" for k, v in headers.items())
                wire += f"Content-Type: application/json\r\nContent-Length: {len(request_content)}\r\n\r\n"
                tcp.sendall(wire.encode("ascii") + request_content)
                eventually(lambda: blocked_requests(monitor, "SELECT runtime_revision FROM broker.admission_gate%") == 1)
                tcp.shutdown(socket.SHUT_RDWR)
            eventually(lambda: count(db, "admission") == 1)
        persisted = db.execute("""
            SELECT j.*, r.reserved_at, a.queue_position FROM broker.job j
            JOIN broker.reservation r ON r.job_id=j.id JOIN broker.admission a ON a.job_id=j.id
        """).fetchone()
    assert persisted["delegation"] == initial_claims["dlg"]
    with launch() as restarted:
        replay = submit(restarted, signer, "lost-202", {**body, "query": " \t" + QUESTION + "\n"})
        assert replay.status_code == 202
        assert replay.json() == {
            "jobId": str(persisted["id"]), "conversationId": str(persisted["conversation_id"]),
            "messageId": str(persisted["request_message_id"]), "queuePosition": persisted["queue_position"],
        }
        for variant, path in (
            (body | {"context": None}, "/v1/query"),
            (body | {"conversationId": None}, "/v1/query"),
            (body | {"resourceRefs": None}, "/v1/query"),
            (body | {"options": {}}, "/v1/query"),
            (body | {"options": None}, "/v1/query"),
            (body | {"options": {"allowTools": True}}, "/v1/query"),
            (body | {"query": "다른 질문"}, "/v1/query"),
            (body, "/v1/analyses"),
        ):
            changed = submit(restarted, signer, "lost-202", variant, path=path)
            assert changed.status_code == 409 and changed.json() == {"error": "IDEMPOTENCY_KEY_CONFLICT"}
        current = db.execute("""
            SELECT j.*, r.reserved_at, a.queue_position FROM broker.job j
            JOIN broker.reservation r ON r.job_id=j.id JOIN broker.admission a ON a.job_id=j.id
        """).fetchone()
        assert current == persisted
        assert restarted.client.post(job_path(replay.json()) + "/cancel", headers=signer.headers()).status_code == 204
        cid = replay.json()["conversationId"]
        assert restarted.client.delete(f"/v1/conversations/{cid}", headers=signer.headers()).status_code == 204
        assert submit(restarted, signer, "lost-202", body).json() == replay.json()
        assert count(db, "job") == 0 and count(db, "admission") == 1


def test_rejection_audit_owner_and_commit_failure(broker, signers, database, fail_audit):
    signer, other = signers
    _, db = database
    client = broker.client
    spoofed = signer.claims(delegation=True) | {"sys": other.system}
    cases = [
        ({}, {}, 401, "SERVICE_TOKEN_MISSING", None, None),
        (signer.headers(), {}, 401, "DELEGATION_INVALID", signer.system, None),
        (signer.headers(job=True, claims=spoofed), {}, 403, "SYSTEM_SCOPE_MISMATCH", signer.system, None),
        (signer.headers(job=True), {"system": other.system}, 403, "SYSTEM_SCOPE_MISMATCH", signer.system, "actor"),
        (signer.headers(job=True), {"contextRef": None}, 401, "ACTOR_ASSERTION_MISSING", signer.system, None),
    ]
    for headers, fields, code, reason, owner, subject in cases:
        response = client.post("/v1/query", headers=headers | {"X-Request-Id": "ignored"}, json={"query": QUESTION, **fields})
        assert response.status_code == code
        assert set(response.json()) == {"message", "requestId"}
        request_id = UUID(response.json()["requestId"])
        row = db.execute("""
            SELECT reason,http_status,owner_system,owner_subject
            FROM broker.audit_event WHERE request_id=%s
        """, (request_id,)).fetchone()
        assert row == {"reason": reason, "http_status": code, "owner_system": owner, "owner_subject": subject}
    assert not any(artifacts(db).values())
    with fail_audit("AUTH_REJECTED"):
        failure = client.post("/v1/query", json={"query": QUESTION})
        assert failure.status_code == 503
        assert failure.headers["retry-after"] == "1"
        assert set(failure.json()) == {"message", "requestId"}
        assert count(db, "audit_event") == len(cases)
        assert not any(artifacts(db).values())
    assert client.post("/v1/query", json={"query": QUESTION}).status_code == 401


def test_admission_rollback_retry_and_queue_capacity(launch, registration, signers, database, fail_audit):
    signer = signers[0]
    db = database[1]
    full = replace(registration, queue_limit=1)
    with launch(full) as broker:
        with fail_audit("JOB_ACCEPTED"):
            failed = submit(broker, signer, "audit-key")
            assert failed.status_code == 503
            assert failed.headers["retry-after"] == "1"
            assert not any(artifacts(db).values())
        successful = submit(broker, signer, "audit-key")
        assert successful.status_code == 202
        assert set(artifacts(db).values()) == {1}
        denied = submit(broker, signer, "queue-key")
        assert denied.status_code == 503 and denied.json() == {"error": "QUEUE_FULL"}
        assert denied.headers["retry-after"] == "60"
        assert set(artifacts(db).values()) == {1}
        assert submit(broker, signer, "audit-key").json() == successful.json()
        assert broker.client.post(job_path(successful.json()) + "/cancel", headers=signer.headers()).status_code == 204
        assert submit(broker, signer, "queue-key").status_code == 202
        assert set(artifacts(db).values()) == {2, 3}


def test_not_ready_system_rejects_only_new_admission(launch, registration, signers, database):
    signer, other = signers
    systems = dict(registration.systems)
    systems[signer.system] = replace(systems[signer.system], admission_enabled=False)
    unavailable = replace(registration, systems=systems)
    with launch(unavailable) as broker:
        response = submit(broker, signer, "inactive")
        assert response.status_code == 503
        assert response.headers["retry-after"] == "60"
        assert response.json() == {"error": "INFERENCE_UNAVAILABLE"}
        assert not any(artifacts(database[1]).values())
        assert submit(broker, other, "inactive").status_code == 202


def test_termination_is_fenced_by_attempt_and_commit_and_replayed(launch, broker, signers, database, fail_audit):
    signer = signers[0]
    _, db = database
    admitted = submit(broker, signer, "terminal").json()
    route = job_path(admitted)
    job = UUID(admitted["jobId"])
    start_for_fixture(broker, job)
    assert broker.client.get(route, headers=signer.headers()).json()["result"] is None
    outcome = Outcome(
        "SUCCEEDED", "SUCCESS", payload={
            "answer": {"kind": "ANSWER", "text": "시험 결과", "citations": [], "sentences": []},
        }, assistant_text="시험 결과",
    )
    jobs = broker.app.state.jobs
    assert broker.run(jobs.commit_outcome(job, 2, outcome)) is CommitResult.STALE
    with fail_audit("JOB_TERMINAL"), pytest.raises(psycopg.Error):
        broker.run(jobs.commit_outcome(job, 1, outcome))
    assert db.execute("SELECT status, result FROM broker.job").fetchone() == {"status": "RUNNING", "result": None}
    assert count(db, "message") == 1 and count(db, "job_event") == 2
    assert db.execute("SELECT released_at FROM broker.reservation").fetchone()["released_at"] is None
    assert broker.run(jobs.commit_outcome(job, 1, outcome)) is CommitResult.COMMITTED
    assert broker.run(jobs.commit_outcome(job, 1, outcome)) is CommitResult.STALE
    assert count(db, "message") == 2 and count(db, "job_event") == 3
    assert db.execute("SELECT released_at FROM broker.reservation").fetchone()["released_at"] is not None
    with launch() as reader:
        terminal = reader.client.get(route, headers=signer.headers()).json()
        assert terminal["jobStatus"] == "SUCCEEDED" and terminal["terminalAt"]
        assert terminal["result"] == outcome.response()
        conversation = reader.client.get(f"/v1/conversations/{admitted['conversationId']}", headers=signer.headers()).json()
        assert conversation["messages"][1]["role"] == "assistant"
        assert conversation["messages"][1]["content"] == terminal
        with reader.client.stream("GET", route + "/events", headers=signer.headers()) as stream:
            assert stream.headers["content-type"].startswith("text/event-stream")
            frames = list(record_frames(stream.iter_lines()))
    assert [evt["event"] for evt in frames] == [QUEUED, "job.started", "job.completed"]
    assert [evt["data"]["seq"] for evt in frames] == [1, 2, 3]
    assert all("payload" not in evt["data"] for evt in frames)
    assert "시험 결과" not in str(frames)
    assert broker.client.delete(
        f"/v1/conversations/{admitted['conversationId']}", headers=signer.headers()
    ).status_code == 204
    absent = broker.client.get(route, headers=signer.headers())
    assert absent.status_code == 404 and absent.content == b""


def test_event_cursor_commit_order_and_cross_job_rejection(launch, broker, signers, database, eventually):
    signer, other_signer = signers
    _, db = database
    admitted = submit(broker, signer, "stream-race").json()
    job = UUID(admitted["jobId"])
    path = job_path(admitted)
    other = submit(broker, signer, "other-stream").json()
    other_id = db.execute("SELECT id FROM broker.job_event WHERE job_id=%s", (other["jobId"],)).fetchone()["id"]
    queued_id = db.execute("SELECT id FROM broker.job_event WHERE job_id=%s", (job,)).fetchone()["id"]
    with launch() as second:
        for bad in ("0", "broken", str(other_id), str(2**63), "2" * 100):
            response = second.client.get(path + "/events", headers=signer.headers() | {"Last-Event-ID": bad})
            assert response.status_code == 404 and response.content == b""
        response = second.client.get(path + "/events", headers=other_signer.headers() | {"Last-Event-ID": str(queued_id)})
        assert response.status_code == 404 and response.content == b""

        inserted = Event()
        unlock = Event()

        async def write_event(kind, hold=False):
            async with broker.app.state.pool.connection() as connection, connection.transaction():
                event_id = await append_event(connection, job, kind, {"toolId": "fixture.tool", "answer": QUESTION})
                if hold:
                    inserted.set()
                    assert await asyncio.to_thread(unlock.wait, 4)
                return event_id

        first = asyncio.run_coroutine_threadsafe(write_event("tool.started", hold=True), broker.loop)
        assert inserted.wait(4)
        next_event = asyncio.run_coroutine_threadsafe(write_event("tool.completed"), broker.loop)
        try:
            with second.client.stream("GET", path + "/events", headers=signer.headers()) as response:
                first_frame = next(record_frames(response.iter_lines()))
                assert first_frame["id"] == str(queued_id)
                assert not next_event.done()
                assert db.execute("SELECT count(*) AS n FROM broker.job_event WHERE job_id=%s", (job,)).fetchone()["n"] == 1
        finally:
            unlock.set()
        assert queued_id < first.result(timeout=5) < next_event.result(timeout=5)
        assert broker.client.post(path + "/cancel", headers=signer.headers()).status_code == 204
        with second.client.stream("GET", path + "/events", headers=signer.headers() | {
            "Last-Event-ID": str(queued_id),
        }) as response:
            frames = list(record_frames(response.iter_lines()))
        assert [frame["event"] for frame in frames] == ["tool.started", "tool.completed", "job.cancelled"]
        assert [frame["data"]["seq"] for frame in frames] == [2, 3, 4]
        assert all("answer" not in frame["data"] for frame in frames)
        final_id = frames[-1]["id"]
        with second.client.stream("GET", path + "/events", headers=signer.headers() | {"Last-Event-ID": final_id}) as response:
            assert response.status_code == 200
            assert list(record_frames(response.iter_lines())) == []
        eventually(lambda: not second.app.state.notifications.waiters)


def test_stream_heartbeat_assertion_expiry_and_reauthentication(broker, signers, database, eventually):
    signer = signers[0]
    job = submit(broker, signer, "expiry").json()
    target = job_path(job) + "/events"
    token = signer.claims(now_ns=time_ns() - 1_000_000, duration_ns=600_000_000)
    with broker.client.stream("GET", target, headers=signer.headers(claims=token)) as response:
        assert response.status_code == 200
        rows = list(response.iter_lines())
    assert ":connected" in rows and ":heartbeat" in rows
    assert len(list(record_frames(rows))) == 1
    eventually(lambda: not broker.app.state.notifications.waiters)
    db = database[1]
    assert db.execute("SELECT status FROM broker.job").fetchone()["status"] == "QUEUED"
    assert broker.client.get(target, headers=signer.headers(claims=token)).status_code == 401
    assert broker.client.post(job_path(job) + "/cancel", headers=signer.headers()).status_code == 204
    with broker.client.stream("GET", target, headers=signer.headers()) as response:
        events = list(record_frames(response.iter_lines()))
    assert [evt["event"] for evt in events] == [QUEUED, "job.cancelled"]


def test_simultaneous_cancel_and_outcome_choose_one_terminal_commit(broker, signers, database, monitor, eventually):
    signer = signers[0]
    _, db = database
    admitted = submit(broker, signer, "finish-race").json()
    route = job_path(admitted)
    job = UUID(admitted["jobId"])
    start_for_fixture(broker, job)
    jobs = broker.app.state.jobs
    with ThreadPoolExecutor(max_workers=2) as workers:
        with db.transaction():
            db.execute("SELECT 1 FROM broker.job WHERE id=%s FOR UPDATE", (job,))
            cancel = workers.submit(broker.client.post, route + "/cancel", headers=signer.headers())
            finish = workers.submit(broker.run, jobs.commit_outcome(
                job, 1, Outcome("SUCCEEDED", "SUCCESS", assistant_text="시험 결과")
            ))
            eventually(lambda: (
                blocked_requests(monitor, "%FROM broker.job WHERE id = %FOR UPDATE%") == 1
                and blocked_requests(monitor, "SELECT runtime_revision FROM broker.admission_gate%") == 1
            ))
        committed = finish.result()
        cancelled = cancel.result()
    current = broker.client.get(route, headers=signer.headers()).json()
    assert count(db, "job_event") == 3
    assert db.execute("SELECT released_at FROM broker.reservation").fetchone()["released_at"] is not None
    if committed is CommitResult.COMMITTED:
        assert current["jobStatus"] == "SUCCEEDED" and cancelled.status_code == 404
        assert count(db, "message") == 2
    else:
        assert committed is CommitResult.STALE
        assert current["jobStatus"] == "CANCELLED" and cancelled.status_code == 204
        assert current["result"] is None and count(db, "message") == 1


def test_worker_entry_point_expires_queued_without_generating_answer(broker, signers, database, tmp_path, eventually):
    signer = signers[0]
    app_dsn, db = database
    admitted = submit(broker, signer, "worker-expiry").json()
    running = submit(broker, signer, "worker-running-expiry").json()
    start_for_fixture(broker, UUID(running["jobId"]))
    db.execute("""
        UPDATE broker.job SET created_at=created_at - interval '185 seconds',
            starts_by=starts_by - interval '185 seconds',
            expires_at=expires_at - interval '185 seconds' WHERE id IN (%s, %s)
    """, (admitted["jobId"], running["jobId"]))
    env = os.environ.copy()
    env.pop("NORI_BROKER_DATABASE_URL_FILE", None)
    env.update(NORI_BROKER_DATABASE_URL=app_dsn, NORI_BROKER_WORKER_HEALTH_DIR=str(tmp_path))
    command = [sys.executable, "-m", "nori_ai_broker.worker"]
    with subprocess.Popen(command, env=env) as worker:
        try:
            eventually(lambda: (tmp_path / "ready").exists(), seconds=10)
            for probe in ("live", "ready"):
                subprocess.run(command + ["--probe", probe], env=env, check=True, timeout=5)
        finally:
            worker.terminate()
            worker.wait(timeout=5)
    path = job_path(admitted)
    stored = broker.client.get(path, headers=signer.headers()).json()
    assert stored["jobStatus"] == "FAILED"
    assert stored["result"] == {"status": "FAILED", "errorCode": "QUEUE_TIMEOUT", "payload": {}, "clarification": None}
    expired = broker.client.get(job_path(running), headers=signer.headers()).json()
    assert expired["jobStatus"] == "TIMED_OUT"
    assert expired["result"] == {"status": "TIMEOUT", "errorCode": None, "payload": {}, "clarification": None}
    assert count(db, "message") == 2
    assert db.execute("SELECT count(*) AS n FROM broker.reservation WHERE released_at IS NULL").fetchone()["n"] == 0
    with broker.client.stream("GET", path + "/events", headers=signer.headers()) as response:
        frames = list(record_frames(response.iter_lines()))
    assert [row["event"] for row in frames] == [QUEUED, "job.failed"]
