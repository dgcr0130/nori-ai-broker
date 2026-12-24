import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from time import monotonic
from uuid import uuid4

import pytest

from nori_ai_broker.model_gateway import EgressClient, http_client, mark_turn, reserve_call
from nori_ai_broker.registration import RegistrationRevision
from nori_ai_broker.runtime import effective_runtime, lock_gate, one
from nori_ai_broker.scheduler import current_time, enqueue_system_call, queue_stage
from nori_ai_broker.worker import claim_job, claim_system_call, resume_job
from nori_ai_broker.workflow import build_graph, next_step

from classification_support import verdict
from conftest import Signer
from test_admission_sse import blocked_requests
from test_job_capacity import execution, slot, submit
from test_model_egress_fencing import call_record, egress_request, reconcile
from test_model_routing import block_group, run_job
from test_worker_recovery import expire_lease

pytestmark = pytest.mark.postgres
T5 = "답변 모델을 일시적으로 사용할 수 없어 답변하지 못했습니다. 잠시 후 다시 질문해 주세요."


def first_approval(api):
    store = api.app.state.jobs
    return api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]


def b_sent(receiver, b_job, database):
    calls = {row["call_id"] for row in database.admin.execute(
        "SELECT call_id FROM broker.model_call WHERE job_id = %s", (b_job,),
    ).fetchall()}
    return [entry for entry in receiver.accepted if entry["key"][1] in {str(call) for call in calls}]


def test_reserved_running_slot_starts_b_while_a_borrows(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    a, b = signers
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        config = receiver.config(registration, n=4, group_limit=4, shared=True)
        config["systems"]["system-b"]["reserved_running"] = 1
        assert api.run(activate(config))
        first = submit(api, a)["jobId"]
        approval = first_approval(api)
        receiver.execute_gate.clear()
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            a_jobs = [first] + [submit(api, a)["jobId"] for _ in range(3)]
            b_job = submit(api, b)["jobId"]
            assert [slot(database.admin, job) for job in a_jobs] == ["RUNNING"] * 3 + ["WAITING"]
            assert slot(database.admin, b_job) == "RUNNING"
        finally:
            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204


def test_reserved_waiting_slot_admits_b_while_a_fills_queue(
    launch, receiver, registration, activate, signers, database,
):
    a, b = signers
    with launch(phase_one_admission=False) as api:
        config = receiver.config(registration, n=1, q=3, shared=True)
        config["systems"]["system-b"]["reserved_waiting"] = 1
        assert api.run(activate(config))
        submit(api, a)
        a_jobs = [submit(api, a)["jobId"] for _ in range(2)]
        assert [slot(database.admin, job) for job in a_jobs] == ["WAITING", "WAITING"]

        overflow, other = (
            api.client.post("/v1/query", headers=signer.headers(job=True), json={"query": "설비 상태"})
            for signer in (a, b)
        )
        assert (overflow.status_code, other.status_code) == (503, 202)
        assert overflow.json() == {"error": "QUEUE_FULL"}


def test_reserved_waiting_slot_exchanges_under_admission_contention(
    launch, receiver, registration, activate, signers, database, monitor, egress, eventually,
):
    a, b = signers
    db = database.admin
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=2) as threads:
        store = api.app.state.jobs
        config = receiver.config(registration, n=1, q=3)
        config["systems"][b.system]["reserved_waiting"] = 1
        assert api.run(activate(config))
        running_b = submit(api, b, "first-b")["jobId"]
        leased = api.run(claim_job(store, uuid4()))
        assert leased["id"] == running_b

        async def finish_classification():
            async with http_client() as client:
                graph = build_graph(store, EgressClient(egress.url, egress.credential, client))
                return await graph.ainvoke(execution(leased))

        assert api.run(finish_classification())["continue_execution"]
        blocker = api.run(enqueue_system_call(store, b.system, "preparation", {"text": "B 모델 자리 점유"}))
        assert api.run(claim_system_call(store))[0].call_id == blocker
        assert api.run(queue_stage(
            store, leased["id"], leased["worker_id"], leased["ownership"], "answer.write", "writing",
            {"text": "질문", "evidence": "근거"},
        ))
        waiting_a = [submit(api, a, f"waiting-{i}")["jobId"] for i in range(2)]
        waiting_b = submit(api, b, "waiting-b")["jobId"]
        assert [slot(db, job) for job in [running_b, *waiting_a, waiting_b]] == [
            "RUNNING", "WAITING", "WAITING", "WAITING",
        ]

        with db.transaction():
            db.execute("SELECT 1 FROM broker.admission_gate FOR UPDATE")
            moving = asyncio.run_coroutine_threadsafe(next_step(store, execution(leased)), api.loop)
            eventually(lambda: blocked_requests(monitor, "%broker.admission_gate%") == 1)
            contending = threads.submit(
                api.client.post, "/v1/query", headers=a.headers(job=True, subject="contending"),
                json={"query": "경합 접수"},
            )
            eventually(lambda: blocked_requests(monitor, "%broker.admission_gate%") == 2)
            cancelling = threads.submit(
                api.client.post, f"/v1/analyses/{waiting_b}/cancel", headers=b.headers(subject="waiting-b"),
            )
            eventually(lambda: blocked_requests(monitor, "%broker.admission_gate%") == 3)
        assert moving.result(timeout=5)["approval"] is None
        denied = contending.result(timeout=5)
        assert (denied.status_code, denied.json()) == (503, {"error": "QUEUE_FULL"})
        assert cancelling.result(timeout=5).status_code == 204
        assert [slot(db, job) for job in [running_b, *waiting_a, waiting_b]] == [
            "WAITING", "RUNNING", "WAITING", "WAITING",
        ]
        assert db.execute("""
            SELECT status, worker_id, attempt FROM broker.job WHERE id = %s
        """, (running_b,)).fetchone() == {"status": "RUNNING", "worker_id": None, "attempt": 1}
        assert db.execute("""
            SELECT slot, owner_system, count(*) AS n FROM broker.reservation WHERE released_at IS NULL
            GROUP BY slot, owner_system ORDER BY slot, owner_system
        """).fetchall() == [
            {"slot": "RUNNING", "owner_system": a.system, "n": 1},
            {"slot": "WAITING", "owner_system": a.system, "n": 1},
            {"slot": "WAITING", "owner_system": b.system, "n": 1},
        ]
        assert db.execute("""
            SELECT count(*) AS n FROM broker.job_event WHERE job_id = %s AND type = 'job.started'
        """, (running_b,)).fetchone() == {"n": 1}


async def reserve_job_call(store, job):
    async with store.pool.connection() as db, db.transaction():
        config = await effective_runtime(db, await lock_gate(db))
        call = await one(db, "SELECT * FROM broker.model_call WHERE job_id = %s", (job,))
        assert call["state"] == "PENDING"
        return await reserve_call(db, call, config, await current_time(db))


@pytest.mark.parametrize("systems", [2, 3])
def test_model_slot_goes_to_other_system_with_older_turn(
    systems, launch, receiver, registration_files, signers, egress, database, eventually,
):
    from test_workflow import activate_workflow

    a, b = signers
    path, raw = registration_files
    c = Signer("system-c")
    if systems == 3:
        (path.parent / "system-c.hash").write_text(sha256(c.service.encode()).hexdigest(), encoding="utf-8")
        (path.parent / "system-c.jwks").write_text(json.dumps(c.jwks()), encoding="utf-8")
        raw["systems"][c.system] = raw["systems"][b.system] | {
            "issuer": c.issuer, "serviceTokenSha256File": "system-c.hash", "actorJwksFile": "system-c.jwks",
        }
        path.write_text(json.dumps(raw), encoding="utf-8")
    registration = RegistrationRevision.from_file(path)
    with launch(revision=registration, phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        store = api.app.state.jobs
        config = receiver.config(registration, shared=True)
        if systems == 3:
            config["systems"][c.system] = deepcopy(config["systems"][b.system])
        assert api.run(activate_workflow(receiver, registration, config=config))

        async def give_b_a_previous_turn():
            async with store.pool.connection() as db:
                await mark_turn(db, "model/gpu-a", b.system)

        if systems == 3:
            api.run(give_b_a_previous_turn())
        a1 = submit(api, a)["jobId"]
        approval = first_approval(api)
        a2 = submit(api, a)["jobId"]
        b1 = submit(api, b)["jobId"]
        order = [b1, a2]
        if systems == 3:
            c1 = submit(api, c)["jobId"]
            order.insert(0, c1)

        dispatch_budget = 3
        model_timeout = config["profiles"]["a-classification"]["timeout_seconds"]
        first_key = ("gpu-a", str(approval.call_id), approval.attempt)
        db = database.admin
        receiver.execute_gate.clear()
        model_deadline = monotonic() + model_timeout
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set, seconds=min(4, model_deadline - monotonic()))
            assert api.run(claim_job(store, uuid4())) is None
            calls = {row["job_id"]: row for row in db.execute("""
                SELECT c.job_id, c.call_id, c.state, r.slot,
                       c.deadline > statement_timestamp() AND j.starts_by > statement_timestamp() AS eligible
                FROM broker.model_call c
                JOIN broker.job j ON j.id = c.job_id
                JOIN broker.reservation r ON r.job_id = j.id AND r.released_at IS NULL
                WHERE c.job_id = ANY(%s)
            """, (order,)).fetchall()}
            assert {job: (row["state"], row["slot"], row["eligible"]) for job, row in calls.items()} == {
                job: ("PENDING", "WAITING", True) for job in order
            }
            with receiver.lock:
                assert [entry["key"] for entry in receiver.accepted] == [first_key]
                assert receiver.active == {"gpu-a": 1}
                received_a1 = receiver.accepted[0]["received_monotonic"]
        finally:
            released = monotonic()
            receiver.execute_gate.set()
        assert received_a1 <= released < model_deadline
        assert pending.result(timeout=8).status_code == 204
        assert call_record(db, approval)["released_at"] is not None
        assert api.client.post(f"/v1/analyses/{a1}/cancel", headers=a.headers()).status_code == 204

        # 자리가 비어도 순번이 뒤인 호출은 모델을 예약할 수 없어야 합니다.
        assert api.run(reserve_job_call(store, a2)) == "WAITING"
        if systems == 3:
            assert api.run(reserve_job_call(store, b1)) == "WAITING"

        first_send_deadline = released + dispatch_budget
        dispatched = [asyncio.run_coroutine_threadsafe(run_job(store, egress), api.loop)]
        try:
            eventually(lambda: len(receiver.accepted) > 1 or dispatched[0].done(),
                       seconds=max(0, first_send_deadline - monotonic()))
            assert len(receiver.accepted) > 1
            first_receipt = receiver.accepted[1]
            assert first_receipt["key"][1] == str(calls[order[0]]["call_id"])
            assert released <= first_receipt["received_monotonic"] <= first_send_deadline

            if systems == 3:
                c_release = None

                def c_returned_capacity():
                    nonlocal c_release
                    sample_started = monotonic()
                    row = db.execute("""
                        SELECT state, released_at, clock_timestamp() AS observed_at
                        FROM broker.model_call WHERE call_id = %s AND attempt = %s
                    """, first_receipt["key"][1:]).fetchone()
                    if row["state"] != "COMPLETED" or row["released_at"] is None:
                        return False
                    # DB 왕복을 B의 허용 지연에 더하지 않도록 반환 시각의 하한을 사용합니다.
                    c_release = row["released_at"], sample_started - (
                        row["observed_at"] - row["released_at"]
                    ).total_seconds()
                    return True

                c_timeout = config["profiles"]["b-classification"]["timeout_seconds"]
                eventually(c_returned_capacity, seconds=c_timeout)
                c_released_at, c_release_monotonic = c_release
                b_send_deadline = c_release_monotonic + dispatch_budget
                dispatched.append(asyncio.run_coroutine_threadsafe(run_job(store, egress), api.loop))
        finally:
            dispatched_jobs = [future.result(timeout=8) for future in dispatched]
        assert [job["id"] for job in dispatched_jobs] == order[:-1]

        if systems == 3:
            b_receipt = receiver.accepted[2]
            assert b_receipt["key"][1] == str(calls[b1]["call_id"])
            b_call = db.execute("""
                SELECT consumed_at FROM broker.model_call WHERE call_id = %s AND attempt = %s
            """, b_receipt["key"][1:]).fetchone()
            assert c_released_at <= b_call["consumed_at"]
            b_received_at = b_receipt["received_monotonic"]
            assert b_received_at <= b_send_deadline, (
                f"C 정원 반환 후 B 최초 수신 {b_received_at - c_release_monotonic:.3f}초, "
                f"허용 {dispatch_budget}초"
            )

        assert api.run(run_job(store, egress))["id"] == a2
        assert [entry["key"][1] for entry in receiver.accepted] == [
            first_key[1], *(str(calls[job]["call_id"]) for job in order),
        ]
        assert receiver.high_water == {"gpu-a": 1}


def test_rotation_ignores_system_that_cannot_use_freed_slot(
    launch, receiver, registration, activate, signers, egress, database,
):
    a, b = signers
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        config = receiver.config(registration, shared=True, group_limit=2)
        config["endpoints"]["b"]["limit"] = 1
        assert api.run(activate(config))
        prep = api.run(enqueue_system_call(store, "system-b", "preparation", {"text": "준비"}))
        assert api.run(claim_system_call(store))[0].call_id == prep
        running = submit(api, a)["jobId"]
        approval = first_approval(api)
        a2 = submit(api, a)["jobId"]
        b1 = submit(api, b)["jobId"]
        assert egress_request(egress, approval).status_code == 204
        assert call_record(database.admin, approval)["released_at"] is not None
        assert api.run(reserve_job_call(store, b1)) == "WAITING"
        assert api.run(reserve_job_call(store, a2)) == "RESERVED"
        assert api.client.post(f"/v1/analyses/{running}/cancel", headers=a.headers()).status_code == 204
        assert api.run(run_job(store, egress))["id"] == a2
        assert len(b_sent(receiver, a2, database)) == 1 and not b_sent(receiver, b1, database)


@pytest.mark.parametrize("cause", ["fence", "upstream"])
def test_model_unavailable_failure_carries_t5_text(
    cause, launch, receiver, registration, activate, signers, egress, database,
):
    signer = signers[0]
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        if cause == "fence":
            block_group(database.admin, 61)
        else:
            receiver.response_mode = "failed_terminal"
        admitted = submit(api, signer)
        job = admitted["jobId"]
        api.run(run_job(store, egress))
        result = api.client.get(f"/v1/analyses/{job}", headers=signer.headers()).json()
        assert result["jobStatus"] == "FAILED"
        assert result["result"]["errorCode"] == "LLM_UNAVAILABLE"
        assert len(b_sent(receiver, job, database)) == (0 if cause == "fence" else 1)
        assert not receiver.denied
        assert result["result"]["payload"]["answer"] == {
            "kind": "NO_EVIDENCE", "text": T5, "citations": [], "sentences": [],
        }
        conversation = api.client.get(
            f"/v1/conversations/{admitted['conversationId']}", headers=signer.headers(),
        ).json()
        assert conversation["messages"][1]["role"] == "assistant"
        assert conversation["messages"][1]["content"]["result"]["payload"]["answer"]["text"] == T5
        assert database.admin.execute(
            "SELECT content FROM broker.message WHERE response_job_id = %s", (job,),
        ).fetchone()["content"] == T5


@pytest.mark.parametrize(
    "role, stage_pattern, error, text",
    [
        ("writing", "answer.write", "LLM_UNAVAILABLE", "connection to host lost after 3000ms"),
        ("query_embedding", "rag.query/%", "RAG_UNAVAILABLE", "문서 검색을 완료할 수 없어 문서 내용은 확인할 수 없습니다."),
    ],
    ids=["writing", "query-embedding"],
)
def test_f4_after_classification_preserves_stage_results(
    role, stage_pattern, error, text, launch, registration_files, signers, receiver, database, egress, tmp_path,
):
    from rag_support import DOC_READ, KEY, approved_runtime, markdown, process_ingest, process_job, registration_for, stage_file
    from test_host_protocol1 import current_headers, run_host
    from test_workflow import EMPTY_META, activate_workflow, result_item, submit as submit_query, typed_host

    a, _ = signers
    if role == "query_embedding":
        question = "ETC_001 연결 상태를 알려 주세요; 설비 사용법을 알려 주세요"
        requested = {"connection": ("connectionState",), "howTo": ("guidance",)}
    else:
        # 모델은 원문이 있는 답만 씁니다.
        question = "ETC_001 2026-12-01T09:00:00Z부터 2026-12-01T09:40:00Z까지 서버 로그"
        requested = {"equipmentLogs": ("eqpLogMessage",)}
    receiver.structured = lambda payload: verdict(payload, **requested)
    rights = DOC_READ + ["EQP_READ", "AI_LOG_READ"]
    db = database.admin
    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: (
            "SUCCESS", [result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}})], [], EMPTY_META,
        ), "tc.logs.equipment": lambda _args: ("SUCCESS", [result_item("log:1", {"message": text})], [], EMPTY_META)})
        registration = registration_for(registration_files, a, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            config = approved_runtime(receiver, registration)
            config["systems"][a.system]["routes"][role] = [f"b-{role}"]
            assert api.run(activate_workflow(receiver, registration, config=config))
            if role == "query_embedding":
                index = api.run(stage_file(tmp_path, a.system, KEY, markdown()))
                api.run(process_ingest(api, egress))
                assert db.execute("SELECT status FROM broker.rag_index WHERE id = %s", (index,)).fetchone() == {
                    "status": "ACTIVE",
                }
            block_group(db, 61, group="gpu-b")
            job = submit_query(api, a, {"query": question}, rights)["jobId"]
            api.run(process_job(api, egress))
            assert db.execute("""
                SELECT state FROM broker.job_stage WHERE job_id = %s AND stage = 'classification'
            """, (job,)).fetchone() == {"state": "CONFIRMED"}
            failed = db.execute("""
                SELECT s.state AS stage_state, s.result, c.state AS call_state, c.reserved_at, c.consumed_at
                FROM broker.job_stage s JOIN broker.model_call c USING (job_id, stage)
                WHERE s.job_id = %s AND s.stage LIKE %s
            """, (job, stage_pattern)).fetchall()
            assert failed and all(row == {
                "stage_state": "FAILED", "result": {"error": error}, "call_state": "NOT_SENT",
                "reserved_at": None, "consumed_at": None,
            } for row in failed)
            assert len(host.calls) == 1
            sent = b_sent(receiver, job, database)
            # 문서 검색이 실패하면 남는 사실이 값뿐이라 두 경우 모두 분류만 보냅니다.
            assert len(sent) == 1 and all(item["endpoint"] == "a" for item in sent)
            assert not receiver.denied
            response = api.client.get(f"/v1/analyses/{job}", headers=current_headers(a, "reader", rights))
            assert response.status_code == 200
            view = response.json()
            # 작성 모델이 없어도 확인한 원문은 서버가 그대로 보여 줍니다.
            assert view["jobStatus"] == ("SUCCEEDED" if role == "writing" else "PARTIAL")
            result = view["result"]
            answer_text = result["payload"]["answer"]["text"]
            assert text in answer_text and T5 not in answer_text
            if role == "query_embedding":
                requirements = result["payload"]["requirements"]
                assert requirements[0]["status"] == "SUCCESS"
                assert requirements[1]["status"] == "RAG_UNAVAILABLE"
                assert {item["sourceType"] for item in result["payload"]["answer"]["citations"]} == {"SYSTEM"}
            else:
                gathered = db.execute("""
                    SELECT result FROM broker.job_stage WHERE job_id = %s AND stage = 'workflow.gather'
                """, (job,)).fetchone()["result"]["requirements"]
                assert len(gathered) == 1 and not gathered[0]["error"] and gathered[0]["scopes"]
                assert gathered[0]["facts"]["eqpLogMessage"]["values"][0]["value"] == text
                assert result["status"] == "SUCCESS" and result["errorCode"] is None
                assert "missingFields" not in result["payload"]


def test_a_lost_call_blocks_b_only_until_reconcile(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    a, b = signers
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, shared=True)))
        submit(api, a)
        receiver.drop_response = True
        lost = first_approval(api)
        assert egress_request(egress, lost).status_code == 204
        receiver.drop_response = False
        eventually(lambda: ("gpu-a", str(lost.call_id), 1) in receiver.completed)
        assert call_record(database.admin, lost)["state"] == "UNCERTAIN"

        b_job = submit(api, b)["jobId"]
        assert api.run(run_job(store, egress)) is None
        assert not b_sent(receiver, b_job, database)
        assert reconcile(egress, receiver)["released"] == 1
        first_release = call_record(database.admin, lost)["released_at"]
        assert first_release is not None
        assert reconcile(egress, receiver)["released"] == 0
        assert call_record(database.admin, lost)["released_at"] == first_release
        assert api.run(run_job(store, egress))["id"] == b_job
        sent = b_sent(receiver, b_job, database)
        assert len(sent) == 1 and sent[0]["endpoint"] == "b"
        assert database.admin.execute(
            "SELECT state FROM broker.job_stage WHERE job_id = %s AND stage = 'classification'", (b_job,),
        ).fetchone() == {"state": "CONFIRMED"}
        assert receiver.high_water == {"gpu-a": 1}


def test_a_cancel_mid_call_does_not_block_b(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    a, b = signers
    receiver.execute_gate.clear()
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, shared=True)))
        a_job = submit(api, a)["jobId"]
        approval = first_approval(api)
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            b_job = submit(api, b)["jobId"]
            assert api.client.post(f"/v1/analyses/{a_job}/cancel", headers=a.headers()).status_code == 204
            assert api.run(run_job(store, egress)) is None
            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=8)
        record = call_record(database.admin, approval)
        assert record["released_at"] is not None and record["response"] is None
        assert api.run(run_job(store, egress))["id"] == b_job
        assert b_sent(receiver, b_job, database)
        assert database.admin.execute(
            "SELECT generation, fencing FROM broker.model_group WHERE id = 'gpu-a'",
        ).fetchone() == {"generation": 1, "fencing": False}


def test_worker_loss_mid_call_released_by_egress_proof(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    a, b = signers
    receiver.execute_gate.clear()
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, shared=True)))
        a_job = submit(api, a)["jobId"]
        approval = first_approval(api)
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            expire_lease(database.admin, a_job)
            assert api.run(claim_job(store, uuid4())) is None
            view = api.client.get(f"/v1/analyses/{a_job}", headers=a.headers()).json()
            assert view["result"]["errorCode"] == "WORKER_INTERRUPTED"
            assert call_record(database.admin, approval)["state"] == "UNCERTAIN"
            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=8)
        record = call_record(database.admin, approval)
        assert record["state"] == "COMPLETED" and record["released_at"] is not None and record["response"] is None
        b_job = submit(api, b)["jobId"]
        assert api.run(run_job(store, egress))["id"] == b_job
        assert b_sent(receiver, b_job, database)
