"""모델이 문서를 풀어 쓰고 서버가 버린 문장을 다시 확인해 답을 확정하기까지를 실제 작업자로 돌립니다."""

import json
from uuid import UUID

import pytest

from nori_ai_broker import scheduler, workflow

from classification_support import verdict
from rag_support import DOC_READ, KEY, approved_runtime, markdown, process_ingest, process_job, registration_for, stage_file
from test_host_protocol1 import current_headers, run_host
from test_model_routing import run_job
from test_workflow import activate_workflow, submit

pytestmark = pytest.mark.postgres

QUESTION = "설비 사용법과 작동 방법을 알려 주세요"
BODY = "설비 사용법과 작동 방법은 「등록」 카드에서 확인한다."
RIGHT = "설비 사용법과 작동 방법은 「등록」 카드에서 확인합니다."
DOUBTED = "「등록」으로 설비 사용법을 챙겨 둡니다."  # 규칙은 버리지만 이름은 문서에 있습니다


@pytest.fixture
def guided(request, launch, registration_files, signers, receiver, egress, database, tmp_path):
    """문서 하나를 올린 뒤 (api, host, 묻기, 답 읽기, 단계 읽기)를 돌려줍니다. 매개변수는 작성 모델 설정에서 바꿀 값입니다."""
    signer = signers[0]
    receiver.structured = lambda payload: verdict(payload, howTo=("guidance",))
    receiver.written = [RIGHT, DOUBTED]
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        config = approved_runtime(receiver, registration)
        for profile in config["profiles"].values():
            if profile["role"] == "writing":
                profile.update(getattr(request, "param", {}))
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)
            api.run(stage_file(tmp_path, signer.system, KEY, markdown(BODY)), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)

            def read(job, status="SUCCEEDED"):
                view = api.client.get(f"/v1/analyses/{job}", headers=current_headers(signer, "reader", DOC_READ)).json()
                assert view["jobStatus"] == status and view["result"]["errorCode"] is None, view
                return view["result"]["payload"]["answer"]

            def stages(job):
                return {row["stage"]: row for row in database.admin.execute("""
                    SELECT s.stage, s.state, s.result, c.state AS call FROM broker.job_stage s
                    LEFT JOIN LATERAL (SELECT state FROM broker.model_call c WHERE c.job_id = s.job_id AND c.stage = s.stage
                                       ORDER BY attempt DESC LIMIT 1) c ON true
                    WHERE s.job_id = %s AND starts_with(s.stage, 'answer.')""", (UUID(job),)).fetchall()}

            yield api, host, lambda: submit(api, signer, {"query": QUESTION}, DOC_READ)["jobId"], read, stages


def asking(receiver, field):
    """응답에 `field`를 적어 달라고 한 모델 요청입니다."""
    return [sent for sent in receiver.accepted if field in sent["data"].get("response_format", {}).get("json_schema", {}).get(
        "schema", {}).get("properties", {})]


def checks(receiver):
    return asking(receiver, "verdicts")


def dropped(database, job):
    row = database.admin.execute("SELECT detail FROM broker.answer_diagnostic WHERE job_id = %s", (UUID(job),)).fetchone()
    return [item["reason"] for item in row["detail"]] if row else []


def without_the_check(answer):
    """확인하지 못했을 때의 답입니다. 통과한 문장은 남고 버린 문장의 자리에는 원문을 둡니다."""
    texts = [sentence["text"] for sentence in answer["sentences"]]
    return RIGHT in texts and DOUBTED not in answer["text"] and any(BODY in text for text in texts)


@pytest.mark.parametrize(("guided", "failure"), [({}, "length"), ({"evidence_tokens": 20}, "budget"), ({}, "denied")], indirect=["guided"])
def test_a_failed_writing_is_answered_with_the_source(guided, receiver, egress, database, monkeypatch, failure):
    api, host, ask, read, stages = guided
    original, queue, sends = host.reply, scheduler.queue_stage, []

    def reply(path, body):
        status, result = original(path, body)
        if path.endswith("/access-decisions") and body["purpose"] == "MODEL_SEND":
            sends.append(body)
            if failure == "denied" and len(sends) == 2:  # 검색, 작성의 차례입니다
                result["verdicts"] = ["DENY"] * len(body["scopes"])
        return status, result

    async def queued(store, job, worker, ownership, stage, role, data):
        if stage == "answer.write" and failure == "length":
            receiver.response_mode = "length"
        return await queue(store, job, worker, ownership, stage, role, data)

    host.reply = reply
    monkeypatch.setattr(scheduler, "queue_stage", queued)
    job = ask()
    api.run(process_job(api, egress), timeout=40)
    if failure == "denied":
        answer = read(job, "PARTIAL")
        assert answer["kind"] == "NO_EVIDENCE" and not answer["sentences"] and not answer["citations"]
    else:
        # 모델이 문장을 못 써도 찾은 문서는 서버가 원문으로 답합니다.
        answer = read(job)
        assert answer["kind"] == "ANSWER" and BODY in answer["text"] and len(answer["citations"]) == 1
    assert dropped(database, job) == [{"length": "OUTPUT_TRUNCATED", "budget": "INPUT_BUDGET_EXCEEDED", "denied": "DENIED"}[failure]]
    assert len(asking(receiver, "sentences")) == int(failure == "length") and "answer.check" not in stages(job)


def test_a_worker_that_stopped_while_writing_answers_with_the_source(guided, receiver, egress, monkeypatch):
    """작성 응답을 받지 못한 채 작업자가 멈추면, 다시 보내지 않고 서버 문장으로 답합니다."""
    api, _, ask, read, stages = guided
    confirm, queue, stopped = workflow.confirm_dispatch, scheduler.queue_stage, []

    async def stop_once(store, state):
        if asking(receiver, "sentences") and not stopped:
            stopped.append(state)
            receiver.drop_response = False
            raise ConnectionError("작업자가 멈췄습니다")
        return await confirm(store, state)

    async def queued(store, job, worker, ownership, stage, role, data):
        receiver.drop_response = stage == "answer.write" and not stopped
        return await queue(store, job, worker, ownership, stage, role, data)

    monkeypatch.setattr(workflow, "confirm_dispatch", stop_once)
    monkeypatch.setattr(scheduler, "queue_stage", queued)
    job = ask()
    with pytest.raises((ConnectionError, ExceptionGroup)):
        api.run(run_job(api.app.state.jobs, egress), timeout=40)
    api.run(process_job(api, egress), timeout=40)
    assert len(stopped) == 1 and len(asking(receiver, "sentences")) == 1
    assert stages(job)["answer.write"]["state"] == "FAILED" and BODY in read(job)["text"]


def test_a_supported_sentence_is_written_checked_and_answered(guided, receiver, egress, database):
    api, _, ask, read, stages = guided
    receiver.supported = True
    job = ask()
    api.run(process_job(api, egress), timeout=40)
    answer = read(job)
    assert [sentence["text"] for sentence in answer["sentences"]] == [RIGHT, DOUBTED] and dropped(database, job) == []
    assert {name: row["state"] for name, row in stages(job).items()} == {"answer.write": "CONFIRMED", "answer.check": "CONFIRMED"}
    sent, = checks(receiver)
    asked = json.loads(sent["data"]["messages"][1]["content"])
    assert asked["sentences"] == [{"id": 1, "text": DOUBTED}] and len(asked["documents"]) == 1 and asked["documents"][0].endswith(BODY)


@pytest.mark.parametrize("failure", ["unsupported", "broken", "denied", "budget", "late", "late-to-send", "never-free"])
def test_the_answer_survives_a_check_that_did_not_help(guided, receiver, egress, database, monkeypatch, failure):
    api, host, ask, read, stages = guided
    receiver.supported = failure != "unsupported"
    original, reserve, queue = host.reply, scheduler.reserve_call, scheduler.queue_stage
    sends = []

    def reply(path, body):
        status, result = original(path, body)
        if path.endswith("/access-decisions") and body["purpose"] == "MODEL_SEND":
            sends.append(body)
            if failure == "denied" and len(sends) == 3:  # 검색, 작성, 확인의 차례입니다
                result["verdicts"] = ["DENY"] * len(body["scopes"])
        return status, result

    async def reserved(db, call, config, now):
        return "WAITING" if failure == "never-free" and call["stage"] == "answer.check" else await reserve(db, call, config, now)

    async def queued(store, job, worker, ownership, stage, role, data):
        if stage == "answer.check":
            if failure == "budget":
                database.admin.execute("UPDATE broker.job SET calls_used = 12 WHERE id = %s", (job,))
            if failure == "broken":
                receiver.response_mode = "length"
        return await queue(store, job, worker, ownership, stage, role, data)

    host.reply = reply
    monkeypatch.setattr(scheduler, "reserve_call", reserved)
    monkeypatch.setattr(scheduler, "queue_stage", queued)
    if failure == "late":
        monkeypatch.setattr(scheduler, "CHECK_WAIT_SECONDS", 1000)
    if failure == "late-to-send":
        monkeypatch.setattr(workflow, "CHECK_WAIT_SECONDS", 1000)
    if failure == "never-free":
        monkeypatch.setitem(scheduler.ANSWER_WAITS, "answer.check", 1000)
    job = ask()
    api.run(process_job(api, egress), timeout=40)
    # 확인하지 못한 까닭은 답의 진단에 남기지 않고, 끝내 버린 문장만 남깁니다.
    assert without_the_check(read(job)) and len(dropped(database, job)) == 1
    found = stages(job)
    assert found["answer.write"]["state"] == "CONFIRMED"
    if failure in {"budget", "late"}:
        assert "answer.check" not in found
    elif failure == "unsupported":
        assert found["answer.check"]["state"] == "CONFIRMED"
    else:
        assert (found["answer.check"]["state"], found["answer.check"]["call"]) == ("FAILED", "COMPLETED" if failure == "broken" else "NOT_SENT")
    assert len(checks(receiver)) == (1 if failure in {"unsupported", "broken"} else 0)


def test_waiting_for_the_check_keeps_the_running_slot(guided, receiver, egress, database, monkeypatch):
    api, _, ask, read, _ = guided
    receiver.supported = True
    reserve, slots = scheduler.reserve_call, []

    async def busy_twice(db, call, config, now):
        if call["stage"] != "answer.check" or len(slots) == 2:
            return await reserve(db, call, config, now)
        slots.append((await (await db.execute("SELECT slot FROM broker.reservation WHERE job_id = %s", (call["job_id"],))).fetchone())["slot"])
        return "WAITING"

    monkeypatch.setattr(scheduler, "reserve_call", busy_twice)
    monkeypatch.setattr(workflow, "CHECK_POLL_SECONDS", 0.05)
    job = ask()
    # 다시 맡기지 않고 한 번에 끝납니다.
    assert api.run(run_job(api.app.state.jobs, egress), timeout=40)["id"] == UUID(job)
    assert slots == ["RUNNING", "RUNNING"] and DOUBTED in read(job)["text"]


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "lost"])
def test_a_worker_that_stopped_while_checking_goes_on(guided, receiver, egress, monkeypatch, lost):
    """모델이 답했으면 그 답을 이어 쓰고, 답을 받지 못했으면 다시 보내지 않고 확인 없이 답합니다."""
    api, _, ask, read, stages = guided
    receiver.supported = True
    confirm, stopped = workflow.confirm_dispatch, []

    async def stop_once(store, state):
        if checks(receiver) and not stopped:
            stopped.append(state)
            receiver.drop_response = False
            raise ConnectionError("작업자가 멈췄습니다")
        return await confirm(store, state)

    monkeypatch.setattr(workflow, "confirm_dispatch", stop_once)
    if lost:
        queue = scheduler.queue_stage

        async def queued(store, job, worker, ownership, stage, role, data):
            receiver.drop_response = stage == "answer.check" and not stopped
            return await queue(store, job, worker, ownership, stage, role, data)

        monkeypatch.setattr(scheduler, "queue_stage", queued)
    job = ask()
    with pytest.raises((ConnectionError, ExceptionGroup)):
        api.run(run_job(api.app.state.jobs, egress), timeout=40)
    api.run(process_job(api, egress), timeout=40)
    answer = read(job)
    assert len(stopped) == 1 and len(checks(receiver)) == 1
    assert stages(job)["answer.check"]["state"] == ("FAILED" if lost else "CONFIRMED")
    assert without_the_check(answer) if lost else DOUBTED in answer["text"]
