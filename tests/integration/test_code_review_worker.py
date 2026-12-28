"""코드 검토 요청이 실제 작업자와 DB를 거쳐 답이 되기까지를 돌립니다. 저장소, 클래스와 파일은 모두 지어낸 것입니다."""

import asyncio
import json
import threading
from datetime import timedelta
from uuid import UUID

import pytest

from nori_ai_broker import workflow
from nori_ai_broker.code_review import READ_ONLY, RESULT_STAGE
from nori_ai_broker.code_review_request import VIEWS
from nori_ai_broker.jobs import JOB_LIFETIME, REVIEW_LIFETIME
from nori_ai_broker.scheduler import REVIEW_KIND_STAGE, REVIEW_VIEW_STAGES

from classification_support import classification_question, needs
from code_review_case import READ, REGISTRATION, REPOSITORY, SEARCH, Code, finding, verdict
from rag_support import process_job
from test_host_protocol1 import current_headers, run_host
from test_workflow import EMPTY_META, activate_workflow, hosted, result_item, runtime, stage, submit, typed_host

pytestmark = pytest.mark.postgres

RIGHTS = ["AI_CODE_READ", "EQP_READ"]
QUESTION = "LinkKeeper 코드에 결함 있는지 봐 줘"
KEEPER = "package com.sample.link;\n\nclass LinkKeeper {\n    void open(String name) {\n        slots.take(name).mark();\n        start(name);\n    }\n}\n"
FILES = {(REPOSITORY, "io/LinkKeeper.java"): KEEPER, (REPOSITORY, "io/PumpKeeper.java"): KEEPER.replace("LinkKeeper", "PumpKeeper")}


class Asked:
    """27B가 받은 것과 답할 것입니다. `sent`는 (단계, 입력)을 받은 차례이고, `on_view`는 관점을 받을 때마다 부릅니다."""

    def __init__(self):
        self.sent, self.kind, self.on_view = [], "review", lambda text: None

    def reply(self, payload):
        columns = payload["response_format"]["json_schema"]["schema"]["properties"]
        text = payload["messages"][1]["content"]
        if "what" in columns:
            if "review" not in columns["what"]["enum"]:
                return {"what": "other"}  # 모델 변경인지 묻는 것입니다
            self.sent.append(("kind", text))
            return {"what": self.kind}
        if "checks" in columns and "살필 관점: " in text:
            view = next(name for name, words in VIEWS.items() if text.endswith(words))
            self.sent.append((view, text))
            self.on_view(text)
            return {"checks": {"fail": [finding(5, "이름이 없을 때")], "value": [finding(5, "없는 이름으로 부를 때", "빈 것에 표시하려다 처리가 멈춘다")], "order": [finding(8, "안 보일 상황")]}.get(view, [])}
        if "verdict" in columns:
            self.sent.append(("check", text))
            return verdict("BLOCKED", "") if "8번 줄" in text.rpartition("확인할 지적: ")[2] else verdict()
        question = classification_question(payload)
        self.sent.append(("classification", question))
        return needs(payload, (question, "OUT_OF_SCOPE", ()))

    def count(self, *names):
        return sum(name in names for name, _ in self.sent)


@pytest.fixture
def reviewing(launch, registration_files, signers, receiver, egress, database):
    """(api, 27B, 코드 저장소, host, 묻기, 결과 읽기)입니다."""
    signer, asked, code = signers[0], Asked(), Code(FILES)

    def called(tool, argument):
        def reply(arguments):
            status, items, _ = code.respond(tool, arguments[argument])
            return status, [result_item(item["ref"], item["values"]) for item in items], [], EMPTY_META
        return reply

    receiver.structured = asked.reply
    with run_host() as host:
        registration = hosted(registration_files, signer, host, "tc")
        rule = REGISTRATION.intents[REGISTRATION.code_review.intent]
        typed_host(host, {SEARCH: called(SEARCH, rule.resource_argument), READ: called(READ, rule.file_read.argument)})
        config = runtime(receiver, registration)
        for system in config["systems"].values():
            system["call_budget"] = 30
        for limits in (*config["groups"].values(), *config["pools"].values(), *config["endpoints"].values()):
            limits["limit"] = 2
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)

            def ask(question, conversation=None, rights=RIGHTS):
                return submit(api, signer, {"query": question}, rights, conversation=conversation)

            def read(job, rights=RIGHTS):
                return api.client.get(f"/v1/analyses/{job}", headers=current_headers(signer, "reader", rights)).json()

            yield api, asked, code, host, ask, read


def lifetime(database, job):
    row = database.admin.execute("SELECT expires_at - created_at AS lifetime FROM broker.job WHERE id = %s", (UUID(job),)).fetchone()
    return row["lifetime"]


def test_a_request_is_reviewed_and_only_this_job_gets_more_time(reviewing, egress, database):
    api, asked, code, _, ask, read = reviewing
    job = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress, steps=40), timeout=60)
    view = read(job)
    text = view["result"]["payload"]["answer"]["text"]
    assert view["jobStatus"] == "SUCCEEDED" and "먼저 확인해 볼 곳 1건" in text and "5번 줄" in text and "안 보일 상황" not in text
    assert [name for name, _ in asked.sent] == ["classification", "kind", *VIEWS, "check", "check", "check"]
    assert stage(database, job, RESULT_STAGE)["result"]["status"] == "DONE" and lifetime(database, job) == REVIEW_LIFETIME
    asked.kind = "other"
    plain = ask("LinkKeeper 코드가 어디 있는지")["jobId"]
    api.run(process_job(api, egress, steps=40), timeout=60)
    assert lifetime(database, plain) == JOB_LIFETIME and "codeReview" not in stage(database, plain, "workflow.plan")["result"] and asked.count(*VIEWS) == 6


def test_the_next_message_continues_the_review_without_the_model(reviewing, egress):
    api, asked, code, _, ask, read = reviewing
    first = ask(QUESTION)
    api.run(process_job(api, egress, steps=40), timeout=60)
    before, calls = asked.count("kind", "check", *VIEWS), len(code.calls)
    second = ask("1번 자세히", first["conversationId"])
    api.run(process_job(api, egress, steps=40), timeout=60)
    text = read(second["jobId"])["result"]["payload"]["answer"]["text"]
    assert READ_ONLY in text and "처리가 멈춘다" in text and asked.count("kind", "check", *VIEWS) == before and len(code.calls) == calls


@pytest.mark.parametrize("name", ["kind", "fail", "missing", "check"])
def test_a_worker_that_stopped_does_not_ask_twice(reviewing, egress, database, monkeypatch, name):
    api, asked, _, _, ask, read = reviewing
    confirm, stopped = workflow.confirm_dispatch, []

    async def stop_once(store, state):
        if asked.count(name) and not stopped:
            stopped.append(state)
            raise ConnectionError("작업자가 멈췄습니다")
        return await confirm(store, state)

    monkeypatch.setattr(workflow, "confirm_dispatch", stop_once)
    job = ask(QUESTION)["jobId"]
    with pytest.raises((ConnectionError, ExceptionGroup)):
        api.run(process_job(api, egress, steps=40), timeout=60)
    api.run(process_job(api, egress, steps=40), timeout=60)
    assert stopped and asked.count("kind") == 1 and asked.count(*VIEWS) == 6 and asked.count("check") == 3
    assert read(job)["jobStatus"] == "SUCCEEDED" and lifetime(database, job) == REVIEW_LIFETIME


@pytest.mark.parametrize("trouble", ["broken", "late"])
def test_without_the_kind_the_job_goes_on_as_before(reviewing, egress, database, monkeypatch, trouble):
    api, asked, _, _, ask, read = reviewing
    asked.kind = "other"
    plain = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress, steps=40), timeout=60)
    if trouble == "broken":
        asked.kind = "모름"
    else:
        monkeypatch.setattr(workflow, "KIND_WAIT_SECONDS", 10_000)
    job = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress, steps=40), timeout=60)
    assert stage(database, job, REVIEW_KIND_STAGE)["state"] == "FAILED" and "codeReview" not in stage(database, job, "workflow.plan")["result"]
    assert read(job)["jobStatus"] == read(plain)["jobStatus"] and read(job)["result"]["payload"]["answer"]["text"] == read(plain)["result"]["payload"]["answer"]["text"]


def test_a_failed_view_does_not_fail_the_review(reviewing, receiver, egress, database):
    api, asked, _, _, ask, read = reviewing
    whole = asked.reply
    receiver.structured = lambda payload: {"checks": "모름"} if payload["messages"][1]["content"].endswith(VIEWS["race"]) else whole(payload)
    job = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress, steps=40), timeout=60)
    view = read(job)
    assert view["jobStatus"] == "PARTIAL" and "끝까지 보지 못한 관점이 있습니다: 동시 실행" in view["result"]["payload"]["answer"]["text"]
    assert stage(database, job, "code-review.race")["state"] == "FAILED" and "먼저 확인해 볼 곳 1건" in view["result"]["payload"]["answer"]["text"]


def test_a_permission_lost_before_the_answer_hides_the_review(reviewing, egress):
    api, _, _, host, ask, read = reviewing
    original = host.reply

    def reply(path, body):
        status, result = original(path, body)
        if path.endswith("/access-decisions") and body["purpose"] == "RESULT_COMMIT":
            result["verdicts"] = ["DENY"] * len(body["scopes"])
        return status, result

    host.reply = reply
    job = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress, steps=40), timeout=60)
    assert "이름이 없을 때" not in json.dumps(read(job), ensure_ascii=False)


def test_a_question_goes_before_the_next_call_of_the_reviews(reviewing, egress, database):
    """검토 두 개가 27B의 자리 둘을 모두 쓰는 동안 줄을 선 질문은, 이미 보낸 호출만 기다리고 검토의 다음 호출보다 먼저 나갑니다."""
    api, asked, _, _, ask, read = reviewing
    held, full, queued, late = set(), threading.Barrier(2), threading.Event(), []

    def on_view(text):
        name = "LinkKeeper" if "LinkKeeper" in text else "PumpKeeper"
        if name in held:
            return
        held.add(name)
        if full.wait(30) == 0:
            late.append((ask("ETCH_07 설비가 지금 붙어 있는지")["jobId"], len(asked.sent)))
        assert queued.wait(30)

    asked.on_view = on_view
    reviews = [ask(f"{name} 코드에 결함 있는지 봐 줘")["jobId"] for name in ("LinkKeeper", "PumpKeeper")]

    async def arrived():
        while not late:
            await asyncio.sleep(0.01)
        await process_job(api, egress, steps=60)  # 작업자는 검토 말고도 자리가 있어 온 질문을 바로 맡고, 27B의 자리가 없으면 줄만 세우고 물러납니다
        queued.set()

    async def together():
        await asyncio.gather(*(process_job(api, egress, steps=60) for _ in range(2)), arrived())
        await process_job(api, egress, steps=60)

    api.run(together(), timeout=90)
    (question, place), = late
    after = [name for name, _ in asked.sent[place:]]
    assert after.index("classification") <= 1  # 먼저 끝난 검토의 자리를 받습니다. 그때 나머지 검토의 호출 하나는 함께 나갈 수 있습니다
    row = database.admin.execute("SELECT started_at - created_at AS waited FROM broker.job WHERE id = %s", (UUID(question),)).fetchone()
    assert row["waited"] < timedelta(seconds=60) and [read(job)["jobStatus"] for job in reviews] == ["SUCCEEDED"] * 2
    assert asked.count(*VIEWS) == 2 * len(REVIEW_VIEW_STAGES)
