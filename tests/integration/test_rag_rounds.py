import json
from uuid import UUID

import pytest

from conftest import classification, need
from rag_support import DOC_READ, KEY, approved_runtime, markdown, process_ingest, process_job, registration_for, stage_file
from test_host_protocol1 import current_headers, run_host
from test_workflow import activate_workflow, submit

pytestmark = pytest.mark.postgres


def test_real_worker_searches_at_most_two_rounds_and_distinguishes_unavailable(
    database, launch, registration_files, signers, receiver, egress, tmp_path,
):
    signer = signers[0]
    enough = "설비 사용법과 작동 방법을 알려 주세요"
    insufficient = "ZXQ_918231 사용법을 알려 주세요"
    general = "안녕하세요"
    mixed = ["설비 사용법", "ZXQ_981231 사용법", "설비 작동 사용법", "ZXQ_971231 사용법"]

    def respond(payload):
        question = json.loads(payload["messages"][1]["content"])["question"]
        if question == general:
            return classification(need(question, "GENERAL_HELP", [], action="HELP"))
        if question == "; ".join(mixed):
            return classification(*(need(question, "howTo", ["guidance"], text=part, action="HOW_TO") for part in mixed))
        return classification(need(question, "howTo", ["guidance"], action="HOW_TO"))

    receiver.structured = respond
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            config = approved_runtime(receiver, registration)
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)
            candidate = api.run(stage_file(tmp_path, signer.system, KEY, markdown()), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            assert database.admin.execute("SELECT status FROM broker.rag_index WHERE id=%s", (candidate,)).fetchone()["status"] == "ACTIVE"

            def question(query):
                accepted = submit(api, signer, {"query": query}, DOC_READ)
                api.run(process_job(api, egress), timeout=30)
                response = api.client.get("/v1/analyses/" + accepted["jobId"], headers=current_headers(signer, "reader", DOC_READ))
                assert response.status_code == 200
                return UUID(accepted["jobId"]), response.json()

            job, result = question(enough)
            assert result["result"]["status"] == "SUCCESS", result
            citation = result["result"]["payload"]["answer"]["citations"][0]
            assert citation["location"]["objectKey"] == KEY and citation["location"]["lineFrom"] == 14
            expected = [(enough, 1, "SUCCESS"), (insufficient, 2, "EMPTY"), (general, 0, "SUCCESS")]
            for query, rounds, status in expected:
                if query != enough:
                    job, result = question(query)
                    assert result["result"]["status"] == status, result
                rows = database.admin.execute(
                    "SELECT result FROM broker.job_stage WHERE job_id=%s AND starts_with(stage,'rag.round/') ORDER BY stage", (job,),
                ).fetchall()
                assert len(rows) == rounds, rows
                assert all(record["result"]["metrics"]["embeddingCalls"] == record["result"]["metrics"]["engineCalls"] == 1
                           and record["result"]["metrics"]["embeddingTokens"] > 0 for record in rows)
            mixed_id, mixed_result = question("; ".join(mixed))
            assert mixed_result["result"]["status"] == "PARTIAL"
            assert len(mixed_result["result"]["payload"]["answer"]["citations"]) == 1
            sizes = database.admin.execute("""
                SELECT result->'metrics' AS metrics FROM broker.job_stage
                  WHERE job_id=%s AND starts_with(stage,'rag.round/') ORDER BY stage
                """, (mixed_id,)).fetchall()
            assert [row["metrics"]["embeddingCalls"] for row in sizes] == [4, 2]
            assert not host.calls

            receiver.embedding_response_mode = "dimension"
            _, blocked = question(enough)
            assert blocked["result"]["status"] == "SOURCE_UNAVAILABLE", blocked
            _, ordinary = question(general)
            assert ordinary["result"]["status"] == "SUCCESS"
            assert database.admin.execute("SELECT active_index FROM broker.rag_state WHERE system_id=%s",
                                          (signer.system,)).fetchone()["active_index"] == candidate

def test_document_work_document_chain_uses_two_rounds_and_registered_bindings(
    database, launch, registration_files, signers, receiver, egress, tmp_path,
):
    from copy import deepcopy

    from nori_ai_broker.registration import RegistrationRevision

    from rag_support import BUCKET
    from test_workflow import EMPTY_META, result_item, typed_host

    signer = signers[0]
    a = "설비 문서 선택"
    work = "그 설비 연결 상태 문서 기준 이후"
    b = "운영 문서 설명 연결 확인 이후"
    question = f"{a}; {work}; {b}"
    target_binding = {"kind": "DEPENDENCY", "span": None,
                      "ref": {"producerNeed": 0, "output": "targetId", "selector": "ONLY", "offsetSpan": None}}
    receiver.structured = lambda _data: classification(
        need(question, "documentA", ["targetId"], text=a, action="HOW_TO"),
        need(question, "connection", ["connectionState"], text=work, target=target_binding, dependencies=[0]),
        need(question, "documentB", ["guidance"], text=b, action="HOW_TO", dependencies=[1]),
    )

    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: (
            "SUCCESS", [result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}})], [], EMPTY_META,
        )})
        registration_for(registration_files, signer, host)
        path, raw = registration_files
        system = raw["systems"][signer.system]
        from pathlib import Path

        rules = json.loads(Path(system["workflowFile"]).read_text(encoding="utf-8"))
        doc = rules["intents"].pop("howTo")
        a_rule = deepcopy(doc)
        a_rule["matches"] = ["설비 문서 선택"]
        a_rule["outputs"] = {"targetId": doc["outputs"]["guidance"] | {
            "path": "설비 ID", "unit": "EQP", "cardinality": "single", "selectors": ["ONLY"],
        }}
        b_rule = deepcopy(doc)
        b_rule["matches"] = ["운영 문서 설명"]
        b_rule["conditions"] = [{"intent": "connection", "output": "connectionState",
                                  "matches": ["연결 확인 이후"], "equals": "ONLINE"}]
        rules["intents"]["documentA"] = a_rule
        # 연결 상태 결과가 단일임을 등록해야 조건의 값으로 사용할 수 있습니다.
        rules["intents"]["connection"]["outputs"]["connectionState"].update(cardinality="single", selectors=["ONLY"])
        rules["intents"]["documentB"] = b_rule
        rules["contrasts"] = {"enabled": False, "pairs": {}}
        local_config = tmp_path / "document-chain.json"
        local_config.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
        system["workflowFile"] = str(local_config)
        path.write_text(json.dumps(raw), encoding="utf-8")
        registration = RegistrationRevision.from_file(path)

        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=approved_runtime(receiver, registration)), timeout=30)
            doc_a = markdown("| 설비 ID | 용도 |\n|---|---|\n| EQP-01 | 설비 문서 선택 |", section="설비 문서 선택")
            doc_b = markdown("운영 문서 설명. 연결 확인 이후 조작을 확인합니다.", section="운영 문서 설명")
            api.run(stage_file(tmp_path, signer.system, KEY, doc_a), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            second = "00.rag/user/operating-guide.md"
            api.run(stage_file(tmp_path, signer.system, second, doc_b), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            rights = DOC_READ + ["EQP_READ"]
            accepted = submit(api, signer, {"query": question}, rights)
            api.run(process_job(api, egress), timeout=35)
            assert len(host.calls) == 1, host.calls
            assert host.calls[0]["arguments"] == {"eqp": "EQP-01"}
            job = UUID(accepted["jobId"])
            rows = database.admin.execute(
                "SELECT input,result FROM broker.job_stage WHERE job_id=%s AND starts_with(stage,'rag.round/') ORDER BY stage",
                (job,),
            ).fetchall()
            assert len(rows) == 2
            assert len(rows[0]["input"]["requests"]) == len(rows[1]["input"]["requests"]) == 1
            assert rows[0]["input"]["requests"][0]["query"] == a
            assert rows[1]["input"]["requests"][0]["query"] == b
            assert rows[1]["input"]["requests"][0]["dependencies"][0]["bucket"] == BUCKET
            response = api.client.get("/v1/analyses/" + accepted["jobId"], headers=current_headers(signer, "reader", rights)).json()
            assert response["result"]["status"] == "SUCCESS", response


@pytest.mark.parametrize(("mode", "status", "document_status", "query_calls"), [
    ("enabled", "PARTIAL", "SUCCESS", 1),
    ("disabled", "PARTIAL", None, 0),
    ("revoked", "PARTIAL", "RAG_DENIED", 0),
    ("bad_vector", "PARTIAL", "RAG_UNAVAILABLE", 1),
    ("insufficient", "PARTIAL", "RAG_INSUFFICIENT", 2),
    ("ordinary", "SUCCESS", None, 0),
])
def test_registered_optional_documents_follow_confirmed_observations(
    database, launch, registration_files, signers, receiver, egress, tmp_path,
    mode, status, document_status, query_calls,
):
    from conftest import explicit
    from test_workflow import EMPTY_META, result_item, typed_host

    signer = signers[0]
    equipment = "ETC_001"
    period = "2026-12-01T09:00:00Z부터 2026-12-01T09:40:00Z까지"
    ordinary = f"{equipment} 연결 상태를 알려 주세요"
    investigation = f"{equipment} {period} 통신 장애 원인을 알려 주세요"
    question = ordinary if mode == "ordinary" else investigation
    target = explicit(question, equipment)

    def respond(payload):
        actual = json.loads(payload["messages"][1]["content"])["question"]
        if mode == "ordinary":
            return classification(need(actual, "connection", ["connectionState"], target=target))
        return classification(need(actual, "investigate", ["observations"], action="INVESTIGATE",
                                   target=target, period=period))

    receiver.structured = respond
    with run_host() as host:
        typed_host(host, {
            "tc.commLogs.search": lambda args: ("SUCCESS", [result_item("comm:1", {"messageName": "S1F1"})], [], EMPTY_META),
            "tc.eqp.getConnectionState": lambda args: (
                "SUCCESS", [result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}})], [], EMPTY_META,
            ),
        })
        original = host.reply
        approved = []
        def reply(path, request):
            status_code, body = original(path, request)
            if path.endswith("/access-decisions") and request["purpose"] == "MODEL_SEND":
                tools = {scope["toolId"] for scope in request["scopes"]}
                if "document.user" in tools:
                    assert tools == {"document.user", "tc.commLogs.search"}
                    assert any(scope["fieldId"] == "messageName" and scope["rowId"] == "comm:1"
                               for scope in request["scopes"])
                    assert len(host.calls) == 1
                    approved.append(request["inputDigest"])
                    if mode == "revoked":
                        body["verdicts"] = ["DENY" if scope["toolId"] == "document.user" else verdict
                                            for scope, verdict in zip(request["scopes"], body["verdicts"], strict=True)]
            return status_code, body
        host.reply = reply
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=approved_runtime(receiver, registration)), timeout=30)
            anchor = "X1Y2" if mode == "insufficient" else "S1F1"
            body = f"{anchor} 통신 장애 조사 절차는 진단 자료와 관측 시각을 확인합니다."
            api.run(stage_file(tmp_path, signer.system, KEY, markdown(body, section="통신 장애 조사 절차")), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            before = len(receiver.accepted)
            if mode == "bad_vector":
                receiver.embedding_response_mode = "dimension"
            claims = DOC_READ + ["COMM_LOG_READ", "EQP_READ", "AI_ADMIN_DOC_READ"]
            options = {"allowKnowledge": False} if mode == "disabled" else {}
            accepted = submit(api, signer, {"query": question, "options": options}, claims)
            api.run(process_job(api, egress), timeout=30)
            response = api.client.get("/v1/analyses/" + accepted["jobId"], headers=current_headers(signer, "reader", claims)).json()
            assert response["result"]["status"] == status, response
            assert len(host.calls) == 1
            queries = [sent for sent in receiver.accepted[before:] if "input" in sent["data"]]
            assert len(queries) == query_calls
            assert all("s1f1" in row["data"]["input"][0] for row in queries)
            stored = database.admin.execute("""
                SELECT digest FROM broker.model_call
                  WHERE job_id=%s AND role='query_embedding' ORDER BY ordinal
                """, (accepted["jobId"],)).fetchall()
            assert all(row["digest"] in approved for row in stored)
            assert len(stored) + int(mode == "enabled") == len(approved)
            if mode != "ordinary":
                public = response["result"]["payload"]
                assert public["requirements"][0]["observations"] == {"observations": ["S1F1"]}
                assert public["requirements"][0].get("documentStatus") == document_status
                citations = public["answer"]["citations"]
                assert "SYSTEM" in {cite["sourceType"] for cite in citations}
                documents = [cite for cite in citations if cite["sourceType"] == "DOCUMENT"]
                assert bool(documents) is (mode == "enabled")
                assert all(cite["location"]["objectKey"] == KEY for cite in documents)
            else:
                assert host.calls[0]["toolId"] == "tc.eqp.getConnectionState"


def test_tc_document_requests_only_use_the_registered_area_and_admin_requires_both_permissions(
    database, launch, registration_files, signers, receiver, egress, tmp_path, monkeypatch,
):
    from copy import deepcopy
    from pathlib import Path

    import rag_support
    from nori_ai_broker.registration import RegistrationRevision

    signer = signers[0]
    path, raw = registration_files
    raw["systems"]["TC"] = raw["systems"].pop(signer.system)
    monkeypatch.setattr(signer, "system", "TC")
    monkeypatch.setattr(rag_support, "BUCKET", "nori-tc")
    user_question = "등록 사용자 사용법"
    admin_question = "관리자 운영법"
    user_body = "등록 사용자 사용법은 승인된 자료의 결과를 확인합니다."
    admin_body = "관리자 운영법은 등록 사용자 사용법과 구획을 확인합니다."

    def respond(payload):
        question = json.loads(payload["messages"][1]["content"])["question"]
        intent = "howTo" if question == user_question else "adminHowTo"
        return classification(need(question, intent, ["guidance"], action="HOW_TO"))

    receiver.structured = respond
    with run_host() as host:
        registration_for(registration_files, signer, host)
        system = raw["systems"]["TC"]
        rules = json.loads(Path(system["workflowFile"]).read_text(encoding="utf-8"))
        admin = deepcopy(rules["intents"]["howTo"])
        admin.update(matches=["관리자 운영법"], document="document.admin", source="document.admin")
        rules["intents"]["adminHowTo"] = admin
        config_file = tmp_path / "explicit-admin-intent.json"
        config_file.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
        system["workflowFile"] = str(config_file)
        path.write_text(json.dumps(raw), encoding="utf-8")
        registration = RegistrationRevision.from_file(path)
        original = host.reply
        approvals = []
        def reply(route, request):
            if route.endswith("/access-decisions") and request["purpose"] == "MODEL_SEND":
                approvals.append({scope["toolId"] for scope in request["scopes"]})
            return original(route, request)
        host.reply = reply

        with launch(revision=registration, phase_one_admission=False) as api:
            configuration = approved_runtime(receiver, registration)
            configuration["systems"]["TC"] = configuration["systems"].pop("system-a")
            assert api.run(activate_workflow(receiver, registration, config=configuration), timeout=30)
            api.run(stage_file(tmp_path, "TC", KEY, markdown(user_body, section=user_question)), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            api.run(stage_file(tmp_path, "TC", rag_support.ADMIN, markdown(admin_body, section=admin_question)), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)

            def ask(question, permissions):
                accepted = submit(api, signer, {"query": question}, permissions)
                api.run(process_job(api, egress), timeout=30)
                return api.client.get("/v1/analyses/" + accepted["jobId"],
                                      headers=current_headers(signer, "reader", permissions)).json()["result"]

            user = ask(user_question, rag_support.ADMIN_READ)
            assert user["status"] == "SUCCESS"
            assert {row["location"]["objectKey"] for row in user["payload"]["answer"]["citations"]} == {KEY}
            assert ask(admin_question, DOC_READ)["status"] == "DENIED"
            assert ask(admin_question, ["AI_ADMIN_DOC_READ"])["status"] == "DENIED"
            admin = ask(admin_question, rag_support.ADMIN_READ)
            assert admin["status"] == "SUCCESS"
            assert {row["location"]["objectKey"] for row in admin["payload"]["answer"]["citations"]} == {rag_support.ADMIN}
            assert approvals == [{"document.user"}, {"document.user"}, {"document.admin"}, {"document.admin"}]


def test_permitted_sources_precheck_runs_once_per_query_stage(
    launch, registration_files, signers, receiver, egress, tmp_path,
):
    from uuid import uuid4

    from nori_ai_broker.knowledge import workflow as rag
    from nori_ai_broker.worker import claim_job

    signer = signers[0]
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=approved_runtime(receiver, registration)), timeout=30)
            api.run(stage_file(tmp_path, signer.system, KEY, markdown()), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            store = api.app.state.jobs
            submit(api, signer, {"query": "설비 사용법"}, DOC_READ)
            job = api.run(claim_job(store, uuid4()))
            requests = [{"id": "r1", "tools": ["document.user"], "scopes": [], "dependencies": [],
                         "query": "설비 사용법"}]
            assert api.run(rag.advance_round(store, job, 1, requests)) is None
            before = len(host.decisions)
            assert before > 0
            assert api.run(rag.advance_round(store, job, 1, requests)) is None
            assert len(host.decisions) == before


def test_model_send_approval_covers_profile_timeout_beyond_host_decision_wait(
    database, launch, registration_files, signers, receiver, egress, tmp_path,
):
    from datetime import UTC, datetime, timedelta

    signer = signers[0]
    question = "설비 사용법과 작동 방법을 알려 주세요"
    receiver.structured = lambda _: classification(need(question, "howTo", ["guidance"], action="HOW_TO"))
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            config = approved_runtime(receiver, registration)
            for profile in config["profiles"].values():
                if profile["role"] in ("classification", "query_embedding", "writing"):
                    profile["timeout_seconds"] = 45
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)
            api.run(stage_file(tmp_path, signer.system, KEY, markdown()), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            accepted = submit(api, signer, {"query": question}, DOC_READ)
            api.run(process_job(api, egress), timeout=30)
            finished = datetime.now(UTC)
            response = api.client.get("/v1/analyses/" + accepted["jobId"],
                                      headers=current_headers(signer, "reader", DOC_READ)).json()
            assert response["result"]["status"] == "SUCCESS", response
            approvals = database.admin.execute("""
                SELECT c.role, a.expires_at FROM broker.workflow_model_approval a
                JOIN broker.model_call c USING (call_id, attempt) WHERE c.job_id = %s AND a.approved
                """, (accepted["jobId"],)).fetchall()
            assert {"classification", "query_embedding"} <= {row["role"] for row in approvals}
            # 모델 송신 승인은 호출 시간 제한(45초+여유) 동안 유지되어야 30초 뒤 도착한 정상 응답을 버리지 않습니다.
            assert all(finished + timedelta(seconds=30) < row["expires_at"] <= finished + timedelta(seconds=49)
                       for row in approvals), approvals
            sends = [row for row in host.decisions if row["purpose"] == "MODEL_SEND"]
            assert sends
            # 호스트 결정 요청의 만료는 결정 대기 상한 30초를 그대로 지킵니다.
            assert all(datetime.fromisoformat(row["expiresAt"]) <= finished + timedelta(seconds=30) for row in sends)
