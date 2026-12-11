import asyncio
from copy import deepcopy
from datetime import timedelta
from time import monotonic
from uuid import uuid4

import pytest

from nori_ai_broker.model_contract import canonical, fingerprint
from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.scheduler import enqueue_system_call, queue_stage
from nori_ai_broker.worker import _run_system_call, claim_job, claim_system_call, resume_job
from nori_ai_broker.workflow import build_graph

from test_job_capacity import submit

pytestmark = pytest.mark.postgres


async def run_job(store, egress):
    async with http_client() as client:
        graph = build_graph(store, EgressClient(egress.url, egress.credential, client))
        job = await claim_job(store, uuid4())
        if job:
            await resume_job(store, graph, job)
        return job


async def system_call(store, egress):
    async with http_client() as client:
        selected = await claim_system_call(store)
        if selected:
            await _run_system_call(store, EgressClient(egress.url, egress.credential, client), selected)
        return selected


def block_group(db, fence_age, group="gpu-a"):
    db.execute("UPDATE broker.model_group SET fencing = true WHERE id = %s", (group,))
    if fence_age is not None:
        db.execute("""
            WITH observed AS (SELECT clock_timestamp() - %s * interval '1 second' AS effective_at)
            INSERT INTO broker.model_fence (group_id, generation, last_accept_at, effective_at, proof)
            SELECT g.id, g.generation, observed.effective_at, observed.effective_at, '{}'::jsonb
            FROM broker.model_group g CROSS JOIN observed WHERE g.id = %s
            """, (fence_age, group))


@pytest.mark.parametrize("fence_age", [None, 59, 60, 61], ids=["unrecorded", "before", "boundary", "old"])
def test_fenced_group_fails_user_calls_fast(
    fence_age, launch, receiver, registration, activate, signers, database, monkeypatch,
):
    from nori_ai_broker import worker

    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        block_group(database.admin, None)
        job = submit(api, signers[0])["jobId"]
        if fence_age is not None:
            block_group(database.admin, fence_age)
            effective_at = database.admin.execute(
                "SELECT effective_at FROM broker.model_fence WHERE group_id = 'gpu-a'",
            ).fetchone()["effective_at"]

            async def fixed_clock(_db):
                return effective_at + timedelta(seconds=fence_age)

            monkeypatch.setattr(worker, "current_time", fixed_clock)
        batch = api.run(enqueue_system_call(store, "system-a", "ingest_embedding", {"items": ["문서"]}))
        assert api.run(claim_system_call(store)) is None
        assert api.run(claim_job(store, uuid4())) is None
        assert database.admin.execute(
            "SELECT state FROM broker.model_call WHERE call_id = %s", (batch,),
        ).fetchone()["state"] == "PENDING"
        assert database.admin.execute(
            "SELECT count(*) AS held FROM broker.model_call WHERE state = 'RESERVED'",
        ).fetchone()["held"] == 0
        result = api.client.get(f"/v1/analyses/{job}", headers=signers[0].headers()).json()
        if fence_age is not None and fence_age >= 60:
            assert result["jobStatus"] == "FAILED"
            assert result["result"]["errorCode"] == "LLM_UNAVAILABLE"
        else:
            assert result["jobStatus"] == "QUEUED"
            assert database.admin.execute(
                "SELECT slot FROM broker.reservation WHERE job_id = %s", (job,),
            ).fetchone()["slot"] == "WAITING"


@pytest.mark.parametrize("second_fenced", [False, True], ids=["available-alternate", "unrecorded-alternate"])
def test_old_fence_only_fails_when_all_candidate_groups_are_old(
    second_fenced, launch, receiver, registration, activate, signers, database, egress,
):
    signer = signers[0]
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        config = receiver.config(registration)
        config["systems"][signer.system]["routes"]["classification"].append("b-classification")
        assert api.run(activate(config))
        block_group(database.admin, 61)
        if second_fenced:
            block_group(database.admin, None, group="gpu-b")
        job = submit(api, signer)["jobId"]
        if second_fenced:
            assert api.run(run_job(store, egress)) is None
            assert database.admin.execute("SELECT status FROM broker.job WHERE id = %s", (job,)).fetchone() == {
                "status": "QUEUED",
            }
            assert not receiver.accepted
        else:
            leased = api.run(run_job(store, egress))
            assert leased is not None and leased["id"] == job
            assert [entry["endpoint"] for entry in receiver.accepted] == ["b"]


def test_physical_group_combines_preparation_ingest_and_user_calls_with_turn(
    launch, receiver, registration, activate, signers, database, egress, eventually,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        config = receiver.config(registration, n=4, q=4, shared=True, batch_turn=1)
        config["profiles"]["alias-classification"] = deepcopy(config["profiles"]["b-classification"])
        config["systems"]["system-b"]["routes"]["classification"] = ["alias-classification"]
        assert api.run(activate(config))
        prepare = api.run(enqueue_system_call(store, "system-a", "preparation", {"text": "준비 추론"}))
        receiver.execute_gate.clear()
        prep = asyncio.run_coroutine_threadsafe(system_call(store, egress), api.loop)
        try:
            eventually(lambda: len(receiver.accepted) == 1)
            batch = api.run(enqueue_system_call(store, "system-b", "ingest_embedding", {"items": ["첫 문서", "다음 문서"]}))
            a = submit(api, signers[0])["jobId"]
            b = submit(api, signers[1])["jobId"]
            assert api.run(claim_job(store, uuid4())) is None
            assert api.run(claim_system_call(store)) is None
        finally:
            receiver.execute_gate.set()
            prep.result(timeout=8)

        assert api.run(run_job(store, egress))["id"] == a
        assert api.run(claim_job(store, uuid4())) is None
        assert api.run(system_call(store, egress))[0].call_id == batch
        assert api.run(run_job(store, egress))["id"] == b
        assert receiver.high_water == {"gpu-a": 1}
        assert [item["endpoint"] for item in receiver.accepted] == ["a", "a", "b", "b"]
        assert [item["key"][1] for item in receiver.accepted][0] == str(prepare)
        vectors = database.admin.execute("SELECT response FROM broker.model_call WHERE call_id = %s", (batch,)).fetchone()
        assert len(vectors["response"]["space"]) == 64
        assert vectors["response"]["vectors"] == [[1.0, 0.0], [0.0, 1.0]]


@pytest.mark.parametrize("shared", [True, False], ids=["shared-group", "independent-group"])
def test_actual_ingest_batch_yields_to_waiting_user(
    shared, launch, receiver, registration, activate, signers, database, egress, eventually,
):
    a, b = signers
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        config = receiver.config(registration, shared=shared, batch_turn=1)
        assert api.run(activate(config))
        first = api.run(enqueue_system_call(store, a.system, "ingest_embedding", {"items": ["첫째", "둘째"]}))
        receiver.execute_gate.clear()
        ingest = asyncio.run_coroutine_threadsafe(system_call(store, egress), api.loop)
        user = None
        try:
            eventually(receiver.running.is_set)
            assert receiver.accepted[0]["key"][1] == str(first)
            following = api.run(enqueue_system_call(store, a.system, "ingest_embedding", {"items": ["다음"]}))
            preparation = api.run(enqueue_system_call(store, a.system, "preparation", {"text": "준비"}))
            b_job = submit(api, b)["jobId"]
            user_call = database.admin.execute(
                "SELECT call_id FROM broker.model_call WHERE job_id = %s", (b_job,),
            ).fetchone()["call_id"]
            assert api.run(claim_system_call(store)) is None
            if shared:
                assert api.run(claim_job(store, uuid4())) is None
                assert [item["key"][1] for item in receiver.accepted] == [str(first)]
            else:
                user = asyncio.run_coroutine_threadsafe(run_job(store, egress), api.loop)
                eventually(lambda: len(receiver.accepted) == 2, seconds=3)
                assert receiver.accepted[1]["key"][1] == str(user_call)
                assert receiver.active == {"gpu-a": 1, "gpu-b": 1}
            released = monotonic()
        finally:
            receiver.execute_gate.set()
            assert ingest.result(timeout=8)[0].call_id == first
            if user is not None:
                assert user.result(timeout=8)["id"] == b_job
        if shared:
            # 실행 루프처럼 시스템 호출을 먼저 시도해 수신기의 실제 송신 순서를 확인합니다.
            api.run(system_call(store, egress))
            assert api.run(run_job(store, egress))["id"] == b_job
            assert monotonic() - released <= 3
            assert receiver.accepted[1]["key"][1] == str(user_call)
        assert api.run(system_call(store, egress))[0].call_id == following
        assert api.run(system_call(store, egress))[0].call_id == preparation
        assert [item["key"][1] for item in receiver.accepted] == list(map(str, [first, user_call, following, preparation]))
        assert receiver.high_water == ({"gpu-a": 1} if shared else {"gpu-a": 1, "gpu-b": 1})


def test_langchain_roles_match_approval_wire_receipt_and_result(
    launch, receiver, registration, activate, signers, database, egress, model_invocations,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        config = receiver.config(registration)
        config["profiles"]["a-writing"].update(prompt="업무 답변 작성", thinking=True, reasoning_tokens=2)
        assert api.run(activate(config))
        job_id = submit(api, signers[0])["jobId"]

        async def run_staged_job():
            job = await claim_job(store, uuid4())
            identity = (job["id"], job["worker_id"], job["ownership"])
            assert await queue_stage(store, *identity, "query", "query_embedding", {"items": ["같은 공간 질의"]})
            assert await queue_stage(store, *identity, "write", "writing", {"text": "문장 작성", "evidence": "검증 근거"})
            async with http_client() as http:
                graph = build_graph(store, EgressClient(egress.url, egress.credential, http))
                await resume_job(store, graph, job)

        api.run(run_staged_job(), timeout=30)
        batch = api.run(enqueue_system_call(store, "system-a", "ingest_embedding", {"items": ["첫 문서", "둘째 문서"]}))
        assert api.run(system_call(store, egress))[0].call_id == batch

        rows = database.admin.execute("SELECT * FROM broker.model_call ORDER BY ordinal").fetchall()
        assert len(rows) == len(model_invocations) == len(receiver.accepted) == 4
        rows_by_role = {row["role"]: row for row in rows}
        assert set(rows_by_role) == {"classification", "writing", "query_embedding", "ingest_embedding"}
        methods = {"classification": "chat", "writing": "chat", "query_embedding": "query", "ingest_embedding": "documents"}
        for (call_id, role, model, method), received in zip(model_invocations, receiver.accepted, strict=True):
            row = rows_by_role[role]
            assert row["call_id"] == call_id and received["key"] == (row["group_id"], str(call_id), row["attempt"])
            assert method == methods[role] and model == received["data"]["model"]
            assert row["state"] == "COMPLETED" and row["error"] is None
            assert row["reserved_at"] <= row["consumed_at"] <= row["released_at"]
            assert row["payload"]["body"] == received["data"] and row["digest"] == fingerprint(row["payload"])
            assert received["raw"] == canonical(row["payload"]["body"])
            assert received["path"] == f"/{row['endpoint']}/v1{row['payload']['path']}"
            assert row["receipt"] == receiver.signed(receiver.completed[received["key"]])
            assert row["receipt"]["body"]["digest"] == row["digest"]

        writing = rows_by_role["writing"]
        body = writing["payload"]["body"]
        assert body["messages"] == [
            {"role": "system", "content": "업무 답변 작성"},
            {"role": "user", "content": "문장 작성\n\n검증 근거"},
        ]
        assert body["chat_template_kwargs"] == {"enable_thinking": True} and body["thinking_token_budget"] == 2
        assert body["response_format"]["json_schema"]["name"] == "writing"
        space = fingerprint(config["profiles"]["a-query_embedding"]["embedding"] | {
            "document_preprocessing": "masked-context-v1", "query_preprocessing": "nfc-query-v1",
            "truncation": "reject",
        })
        assert rows_by_role["ingest_embedding"]["response"] == {"space": space, "vectors": [[1.0, 0.0], [0.0, 1.0]]}
        assert rows_by_role["query_embedding"]["response"] == {"space": space, "vectors": [[1.0, 0.0]]}
        assert rows_by_role["query_embedding"]["rag_usage"] == {"prompt_tokens": 1}
        assert rows_by_role["ingest_embedding"]["rag_usage"] == {"prompt_tokens": 2}
        stages = database.admin.execute(
            "SELECT stage, state, result FROM broker.job_stage WHERE job_id = %s", (job_id,),
        ).fetchall()
        results = {row["stage"]: row["result"] for row in stages if row["state"] == "CONFIRMED"}
        assert results == {
            "classification": {"structured": {"decision": "confirmed"}},
            "query": rows_by_role["query_embedding"]["response"],
            "write": {"structured": {"decision": "confirmed"}},
        }
        assert receiver.high_water == {"gpu-a": 1} and not receiver.denied


def test_route_tie_rotates_then_estimator_uses_qualified_observations(
    launch, receiver, registration, activate, signers, database, egress,
):
    with launch(phase_one_admission=False) as api:
        config = receiver.config(registration, estimated=True)
        config["systems"]["system-a"]["routes"]["classification"] = ["a-classification", "b-classification"]
        assert api.run(activate(config))
        receiver.latency.update(a=0.03, b=0.20)
        for _ in range(5):
            submit(api, signers[0])
            assert api.run(run_job(api.app.state.jobs, egress))
        observed = database.admin.execute(
            "SELECT route_reason, endpoint FROM broker.model_call ORDER BY ordinal",
        ).fetchall()
        assert [row["endpoint"] for row in observed] == ["a", "b", "a", "b", "a"]
        assert [row["route_reason"]["policy"] for row in observed] == ["utilization"] * 4 + ["estimated_completion"]
        for item in observed[-1]["route_reason"]["observations"].values():
            assert item["samples"] >= 2 and item["observed_at"]


def test_revision_shrink_preserves_running_and_pinned_role_payload(
    launch, receiver, registration, activate, signers, database, egress,
):
    with launch(phase_one_admission=False) as first, launch(phase_one_admission=False) as second:
        old = receiver.config(registration, n=2, q=2, group_limit=2)
        assert first.run(activate(old))
        jobs = [submit(first, signers[0])["jobId"], submit(second, signers[0])["jobId"]]
        working = first.run(claim_job(first.app.state.jobs, uuid4()))
        new = deepcopy(old)
        new.update(revision="smaller", running=1, waiting=1)
        for group in new["groups"].values():
            group["limit"] = 1
        new["profiles"]["a-classification"]["prompt"] = "새 운영 프롬프트"
        assert not first.run(activate(new, receiver.evidence(old)))
        assert first.run(activate(new))
        queued = submit(second, signers[0])["jobId"]
        assert first.client.post(
            "/v1/query", headers=signers[0].headers(job=True), json={"query": "초과"},
        ).status_code == 503
        retained = database.admin.execute(
            "SELECT count(*) AS count FROM broker.model_call WHERE released_at IS NULL AND state = 'RESERVED'",
        ).fetchone()["count"]
        assert retained == 2
        assert second.run(run_job(second.app.state.jobs, egress))["id"] == jobs[1]
        assert second.run(claim_job(second.app.state.jobs, uuid4())) is None

        async def finish_first():
            async with http_client() as http:
                graph = build_graph(first.app.state.jobs, EgressClient(egress.url, egress.credential, http))
                await resume_job(first.app.state.jobs, graph, working)

        first.run(finish_first())
        assert second.run(run_job(second.app.state.jobs, egress))["id"] == queued
        assert [item["data"]["messages"][0]["content"] for item in receiver.accepted] == [
            old["profiles"]["a-classification"]["prompt"],
            old["profiles"]["a-classification"]["prompt"],
            new["profiles"]["a-classification"]["prompt"],
        ]


@pytest.mark.parametrize("mode", [
    "length", "schema", "invalid_json", "reasoning", "partial_json", "duplicate_json", "markdown_json", "body_digest",
])
def test_structured_response_faults_fail_closed_without_retry(
    mode, launch, receiver, registration, activate, signers, database, egress,
):
    receiver.response_mode = mode
    with launch(phase_one_admission=False) as api:
        assert api.run(activate(receiver.config(registration)))
        job = submit(api, signers[0])["jobId"]
        assert api.run(run_job(api.app.state.jobs, egress))["id"] == job
        row = database.admin.execute("SELECT state, error, response, released_at FROM broker.model_call").fetchone()
        assert row["state"] == "COMPLETED" and row["error"] == "LLM_UNAVAILABLE"
        assert row["response"] is None and row["released_at"] is not None
        assert len(receiver.accepted) == 1
        payload = receiver.accepted[0]["data"]
        assert payload["max_completion_tokens"] == 128 and payload["chat_template_kwargs"] == {"enable_thinking": False}
        assert payload["response_format"]["type"] == "json_schema" and not payload["stream"]


def test_input_and_embedding_space_boundaries(launch, receiver, registration, activate, signers, database, egress):
    with launch(phase_one_admission=False) as api:
        config = receiver.config(registration)
        incompatible = deepcopy(config)
        incompatible["profiles"]["a-ingest_embedding"]["embedding"]["dimensions"] = 3
        assert not api.run(activate(incompatible))
        assert api.run(activate(config))
        job = submit(api, signers[0], text="한" * 240)["jobId"]
        assert api.run(claim_job(api.app.state.jobs, uuid4())) is None
        view = api.client.get(f"/v1/analyses/{job}", headers=signers[0].headers()).json()
        assert view["result"]["errorCode"] == "INPUT_BUDGET_EXCEEDED"
        assert len(receiver.accepted) == 0
        receiver.response_mode = "dimension"
        batch = api.run(enqueue_system_call(api.app.state.jobs, "system-a", "ingest_embedding", {"items": ["문서"]}))
        assert api.run(system_call(api.app.state.jobs, egress))[0].call_id == batch
        assert database.admin.execute(
            "SELECT error FROM broker.model_call WHERE call_id = %s", (batch,),
        ).fetchone()["error"] == "LLM_UNAVAILABLE"
        assert len(receiver.accepted) == 1


def test_credential_revocation_independent_from_failed_candidate_blocks_existing_and_new(
    launch, receiver, registration, activate, signers, database, egress,
):
    import os

    from nori_ai_broker.db import open_pool
    from nori_ai_broker.runtime import revoke_runtime

    with launch(phase_one_admission=False) as first, launch(phase_one_admission=False) as second:
        config = receiver.config(registration)
        assert first.run(activate(config))
        old = submit(first, signers[0])["jobId"]

        async def revoke():
            async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as admin:
                await revoke_runtime(admin, "credential", "a")

        first.run(revoke())
        assert not first.run(activate(config, {}))
        assert second.client.post(
            "/v1/query", headers=signers[0].headers(job=True), json={"query": "새 질문"},
        ).status_code == 503
        assert second.run(claim_job(second.app.state.jobs, uuid4())) is None
        row = database.admin.execute("SELECT * FROM broker.model_call WHERE job_id = %s", (old,)).fetchone()
        assert row["state"] == "NOT_SENT" and row["consumed_at"] is None
        assert not receiver.accepted
        new_job = submit(second, signers[1])["jobId"]
        assert first.run(run_job(first.app.state.jobs, egress))["id"] == new_job
        assert [item["endpoint"] for item in receiver.accepted] == ["b"]
