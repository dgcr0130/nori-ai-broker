"""조사가 원장·권한·문서 검색과 함께 끝까지 도는지 실제 작업자로 봅니다."""

import json
from pathlib import Path
from uuid import UUID

import pytest

from classification_support import verdict
from conftest import CONFIG_ROOT, TC_TOOLS
from rag_support import DOC_READ, KEY, approved_runtime, markdown, process_ingest, process_job, registration_for, stage_file
from test_host_protocol1 import current_headers, run_host
from test_model_routing import run_job
from test_workflow import EMPTY_META, activate_workflow, result_item, submit, typed_host

from nori_ai_broker import execution
from nori_ai_broker.registration import RegistrationRevision, ToolContract

pytestmark = pytest.mark.postgres

WINDOW = ",from:instant,to:instant"
TOOLS = TC_TOOLS | {
    "tc.logs.equipment": ToolContract(f"eqp:string{WINDOW}", "eventCode:string,level:string,message:string,occurredAt:instant,traceId:string",
                                      frozenset({"LOG_READ"})),
    "tc.traces.read": ToolContract("trace:string", "errorMessage:string,startedAt:instant,status:string", frozenset({"TRACE_READ"})),
    "tc.code.search": ToolContract("symbol:string", "path:string,repository:string,snippet:string,startLine:integer", frozenset({"CODE_READ"})),
    "tc.deploys.history": ToolContract(f"scope:string{WINDOW}", "createdAt:instant,deployName:string", frozenset({"DEPLOY_READ"})),
}
RIGHTS = [*DOC_READ, "COMM_LOG_READ", "LOG_READ", "TRACE_READ", "CODE_READ", "DEPLOY_READ"]
TRACE = "0123456789abcdef0123456789abcdef"
QUESTION = "ETC_001 2026-12-01T09:00:00Z부터 2026-12-01T09:40:00Z까지 통신 장애 원인을 알려 주세요"
CHAIN = ["tc.commLogs.search", "tc.logs.equipment", "tc.deploys.history", "tc.traces.read", "tc.code.search"]


def output(path, label, kind="string", unit=None):
    return {"path": path, "kind": kind, "unit": unit or kind, "cardinality": "multiple", "selectors": [], "evidence": "row", "description": label, "matches": []}


def step(name, tool, argument, description, source, outputs, **extra):
    return {"id": name, "tool": tool, "source": tool, "resourceArgument": argument, "description": description, "input": source, "limit": 1,
            "outputs": outputs, **extra}


FOLLOW_UPS = [
    step("logs", "tc.logs.equipment", "eqp", "서버 로그", [{"value": "target"}], {
        "loggedAt": output("occurredAt", "기록 시각", "instant"), "level": output("level", "수준"), "eventCode": output("eventCode", "이벤트 코드"),
        "message": output("message", "로그 본문"), "traceId": output("traceId", "추적 ID")}, window={"mode": "request"}, problem={"level": ["ERROR"]}),
    step("trace", "tc.traces.read", "trace", "처리 추적", [{"step": "logs", "output": "traceId"}], {
        "startedAt": output("startedAt", "시작 시각", "instant"), "status": output("status", "결과"), "errorMessage": output("errorMessage", "오류 내용")},
         problem={"status": ["ERROR"]}),
    step("code", "tc.code.search", "symbol", "관련 코드", [{"step": "logs", "output": "message", "pattern": r"\bat (com\.nori\.[A-Za-z0-9_.$]+)\("}], {
        "repository": output("repository", "저장소"), "path": output("path", "파일"), "line": output("startLine", "줄 번호", "integer", "줄"),
        "snippet": output("snippet", "코드")}),
    step("deploys", "tc.deploys.history", "scope", "배포", [{"value": "target"}], {
        "name": output("deployName", "배포 이름"), "createdAt": output("createdAt", "배포 시각", "instant")},
         window={"mode": "request", "beforeMinutes": 1440}),
]


def rules(tmp_path):
    value = json.loads((Path(CONFIG_ROOT) / "tc.yaml").read_text(encoding="utf-8"))
    value["intents"]["investigate"]["followUps"] = FOLLOW_UPS
    path = tmp_path / "investigation.json"
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def registered(registration_files, signer, host, tmp_path):
    registration_for(registration_files, signer, host)
    path, raw = registration_files
    system = raw["systems"][signer.system]
    system["workflowFile"] = str(rules(tmp_path))
    system["host"]["contractDigest"] = host.publish_contract(signer.system, TOOLS)
    path.write_text(json.dumps(raw), encoding="utf-8")
    return RegistrationRevision.from_file(path)


def answers(**changed):
    message = "연결 풀이 비었습니다\n\tat com.nori.lab.Pool.take(Pool.java:42)"
    found = {
        "tc.commLogs.search": [result_item("comm:1", {"messageName": "S1F1"})],
        "tc.logs.equipment": [result_item("log:1", {"level": "ERROR", "eventCode": "POOL_EMPTY", "message": message, "occurredAt": "2026-12-01T09:10:00Z",
                                                    "traceId": TRACE})],
        "tc.traces.read": [result_item("span:1", {"status": "ERROR", "errorMessage": "응답이 없습니다", "startedAt": "2026-12-01T09:10:00Z"})],
        "tc.code.search": [result_item("code:1", {"repository": "lab-gate", "path": "src/Pool.java", "startLine": 42, "snippet": "take();"})],
        "tc.deploys.history": [result_item("deploy:1", {"deployName": "R-2", "createdAt": "2026-12-01T01:00:00Z"})],
    } | changed
    return {tool: lambda _args, items=items: ("SUCCESS" if items else "EMPTY", items, [], EMPTY_META) for tool, items in found.items()}


def stages(database, job):
    return [row["stage"] for row in database.admin.execute("""
        SELECT stage FROM broker.job_stage WHERE job_id = %s AND starts_with(stage, 'workflow.read/') ORDER BY stage""", (job,)).fetchall()]


@pytest.fixture
def investigating(launch, registration_files, signers, receiver, egress, tmp_path):
    """조사 등록을 켠 broker입니다. 응답과 함께 부르면 (api, 질문하기, 답 읽기)를 줍니다."""
    from contextlib import contextmanager

    signer = signers[0]
    receiver.structured = lambda payload: verdict(payload, investigate=("observations",))

    @contextmanager
    def build(**changed):
        with run_host() as host:
            typed_host(host, answers(**changed))
            registration = registered(registration_files, signer, host, tmp_path)
            with launch(revision=registration, phase_one_admission=False) as api:
                assert api.run(activate_workflow(receiver, registration, config=approved_runtime(receiver, registration)), timeout=30)

                def ask():
                    return submit(api, signer, {"query": QUESTION}, RIGHTS)["jobId"]

                def read(job):
                    return api.client.get("/v1/analyses/" + job, headers=current_headers(signer, "reader", RIGHTS)).json()["result"]

                yield api, host, ask, read
    return build


def test_a_chain_is_read_answered_and_used_for_documents(investigating, database, signers, receiver, egress, tmp_path):
    with investigating() as (api, host, ask, read):
        body = "POOL_EMPTY 통신 장애 조사 절차는 연결 풀의 크기를 확인합니다."
        api.run(stage_file(tmp_path, signers[0].system, KEY, markdown(body, section="통신 장애 조사 절차")), timeout=25)
        api.run(process_ingest(api, egress), timeout=30)
        before, job = len(receiver.accepted), ask()
        api.run(process_job(api, egress), timeout=40)
        result = read(job)
        calls = [call["toolId"] for call in host.calls]
        # 같은 바퀴의 조회는 등록에 따라 동시에 나가므로 바퀴 안의 차례는 정하지 않습니다.
        assert calls[0] == CHAIN[0] and set(calls[1:3]) == set(CHAIN[1:3]) and set(calls[3:]) == set(CHAIN[3:])
        assert next(call for call in host.calls if call["toolId"] == "tc.deploys.history")["arguments"] == {
            "scope": "ETC_001", "from": "2026-11-30T09:00:00Z", "to": "2026-12-01T09:40:00Z"}
        assert stages(database, job) == [f"workflow.read/1/{name}" for name in ("0", "code/0", "deploys/0", "logs/0", "trace/0")]
        text = result["payload"]["answer"]["text"]
        places = [text.index(word) for word in ("POOL_EMPTY", "응답이 없습니다", "lab-gate src/Pool.java:42", "R-2", "확정할 수는 없습니다", "연결 풀의 크기를 확인합니다")]
        assert places == sorted(places) and result["status"] == "PARTIAL", text
        assert result["payload"]["requirements"][0]["observations"] == {"observations": ["S1F1"]}
        queries = [sent for sent in receiver.accepted[before:] if "input" in sent["data"]]
        assert len(queries) == 1 and "pool_empty" in queries[0]["data"]["input"][0]


def test_a_stopped_worker_leaves_confirmed_reads_alone(investigating, database, egress, monkeypatch):
    original, stopped = execution._execute_call, []

    async def stop_once(store, job, registration, requirement, position, request):
        if position == "trace/0" and not stopped:
            stopped.append(position)
            raise ConnectionError("작업자가 멈췄습니다")
        return await original(store, job, registration, requirement, position, request)

    monkeypatch.setattr(execution, "_execute_call", stop_once)
    with investigating() as (api, host, ask, read):
        job = ask()
        with pytest.raises((ConnectionError, ExceptionGroup)):
            for _ in range(8):
                api.run(run_job(api.app.state.jobs, egress), timeout=30)
        assert stopped and "tc.traces.read" not in [call["toolId"] for call in host.calls]
        api.run(process_job(api, egress), timeout=40)
        assert sorted(call["toolId"] for call in host.calls) == sorted(CHAIN)
        assert "응답이 없습니다" in read(job)["payload"]["answer"]["text"]


def test_a_step_that_lost_its_permission_is_left_out(investigating, database, egress):
    with investigating() as (api, host, ask, read):
        original = host.reply

        def reply(path, body):
            if path.endswith("/access-decisions") and body["purpose"] == "RESULT_COMMIT":
                host.denied_fields.update((scope["rowId"], scope["fieldId"]) for scope in body["scopes"] if scope["toolId"] == "tc.deploys.history")
            return original(path, body)

        host.reply = reply
        job = ask()
        api.run(process_job(api, egress), timeout=40)
        text = read(job)["payload"]["answer"]["text"]
        assert "R-2" not in text and "배포는 조회 권한이 없어 확인하지 못했습니다" in text and "POOL_EMPTY" in text


def test_the_ledger_keeps_the_last_minute_for_writing(investigating, database, egress, monkeypatch):
    original = execution._reserve_call

    async def late(store, job, *rest):
        async with store.pool.connection() as db:
            await db.execute("""
                WITH late AS (SELECT clock_timestamp() + interval '50 seconds' AS at)
                UPDATE broker.job SET starts_by = least(starts_by, late.at), expires_at = late.at FROM late WHERE id = %s
                """, (job["id"],))
        return await original(store, job, *rest)

    monkeypatch.setattr(execution, "_reserve_call", late)
    with investigating() as (api, host, ask, read):
        job = ask()
        api.run(process_job(api, egress), timeout=40)
        assert [call["toolId"] for call in host.calls] == CHAIN[:1]
        assert stages(database, UUID(job)) == ["workflow.read/1/0"] and "답을 쓸 시간을 남겨야 해서" in read(job)["payload"]["answer"]["text"]
