import json
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from nori_ai_broker.db import open_pool
from nori_ai_broker.knowledge.index import revoke_document

from conftest import classification, need
from rag_support import BUCKET, DOC_READ, KEY, approved_runtime, markdown, process_ingest, process_job, registration_for, stage_file
from test_host_protocol1 import current_headers, run_host
from test_model_routing import run_job
from test_workflow import activate_workflow, hosted, submit

pytestmark = pytest.mark.postgres


def test_nonfactual_review_legacy_note_compatibility_and_atomic_conflict(
    launch, registration_files, signers, database, receiver, egress, fail_audit,
):
    signer = signers[0]
    question = "설비 연결 상태"
    receiver.structured = lambda _: classification(need(question, "connection", ["connectionState"], missing=["target"]))
    with run_host() as host:
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)
            rights = ["EQP_READ", "AI_REVIEW"]
            owner = lambda: current_headers(signer, "reader", rights)
            reviewer = lambda: current_headers(signer, "reviewer", rights)
            job = submit(api, signer, {"query": question}, rights)
            feedback = f"/v1/answers/{job['jobId']}/feedback"
            body = {"rating": "DOWN", "comment": "답변 확인이 필요합니다"}
            early = api.client.put(feedback, json=body, headers=owner())
            assert early.status_code == 409 and early.json()["code"] == "ANSWER_NOT_READY"
            conversation = f"/v1/conversations/{job['conversationId']}"
            assert api.client.delete(conversation, headers=owner()).status_code == 409
            api.run(run_job(api.app.state.jobs, egress), timeout=30)
            received = api.client.put(feedback, json=body, headers=owner())
            assert received.status_code == 200, received.text
            receipt = received.json()
            assert api.client.put(feedback, json=body, headers=owner()).json() == receipt
            assert api.client.put(feedback, json=body, headers=reviewer()).status_code == 404
            item = f"/v1/reviews/{receipt['feedbackId']}"
            assert api.client.get(item, headers=current_headers(signer, "reader", ["EQP_READ"])).status_code == 403
            action = {"version": receipt["version"], "cause": "DOCUMENT", "action": {"note": "확인했습니다", "locations": []}}
            for bad in (action["action"] | {"locations": [{}]}, action["action"] | {"expectedFacts": []},
                        action["action"] | {"correctAnswer": {}}, action["action"] | {"locations": None}):
                response = api.client.post(item + "/resolve", json=action | {"action": bad}, headers=reviewer())
                assert response.status_code == 400 and response.json()["code"] == "INVALID_INPUT"
            before = api.client.get(item, headers=reviewer()).json()
            assert before["feedback"]["version"] == receipt["version"] and before["reviews"] == []
            with fail_audit("REVIEW_RESOLVED"):
                assert api.client.post(item + "/resolve", json=action, headers=reviewer()).status_code == 503
            assert api.client.get(item, headers=reviewer()).json() == before

            def resolve():
                return api.client.post(item + "/resolve", json=action, headers=reviewer())

            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = [future.result() for future in (executor.submit(resolve), executor.submit(resolve))]
            assert sorted(response.status_code for response in responses) == [200, 409]
            assert next(response for response in responses if response.status_code == 409).json()["code"] == "REVIEW_CONFLICT"
            detail = api.client.get(item, headers=reviewer()).json()
            assert detail["answer"]["citations"] == [] and detail["evidence"] == []
            assert detail["questionCase"] is None and detail["reviews"][0]["cause"] == "DOCUMENT"
            assert detail["reviews"][0]["action"] == action["action"]
            changed = api.client.put(feedback, json=body | {"comment": "다시 검토합니다"}, headers=owner()).json()
            rejected = api.client.post(item + "/resolve", json={"version": changed["version"], "cause": "REJECT",
                "action": {"note": "반려 사유"}}, headers=reviewer()).json()
            assert rejected["state"] == "REJECTED" and rejected["version"] == changed["version"] + 1
            assert api.client.delete(conversation, headers=owner()).status_code == 204
            assert api.client.put(feedback, json=body, headers=owner()).status_code == 404
            assert api.client.get(item, headers=reviewer()).status_code == 200
            assert database.admin.execute("SELECT count(*) AS count FROM broker.answer_review_artifact").fetchone()["count"] == 0


def test_document_review_stores_validated_case_and_never_serves_revoked_source(
    launch, registration_files, signers, database, receiver, egress, tmp_path,
):
    signer = signers[0]
    question = "설비 사용법과 작동 방법을 알려 주세요"
    line = "설비 사용법과 작동 방법을 안내합니다."
    rights = [*DOC_READ, "AI_REVIEW"]
    receiver.structured = lambda data: classification(need(json.loads(data["messages"][1]["content"])["question"],
                                                           "howTo", ["guidance"], action="HOW_TO"))
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            config = approved_runtime(receiver, registration)
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)
            api.run(stage_file(tmp_path, signer.system, KEY, markdown(line)), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            accepted = submit(api, signer, {"query": question}, rights, key=str(uuid4()))
            api.run(process_job(api, egress), timeout=30)
            job = accepted["jobId"]
            owner = current_headers(signer, "reader", rights)
            reviewer = current_headers(signer, "reviewer", rights)
            answer = api.client.get(f"/v1/analyses/{job}", headers=owner).json()["result"]["payload"]["answer"]
            location = answer["citations"][0]["location"]
            body = {"rating": "DOWN", "comment": "문서 근거 확인"}
            feedback = api.client.put(f"/v1/answers/{job}/feedback", json=body, headers=owner).json()
            item = "/v1/reviews/" + feedback["feedbackId"]
            resolve = {"version": feedback["version"], "cause": "ANSWER", "action": {"locations": [location],
                "correctAnswer": {"sentences": [{"text": line, "citations": [1]}]}, "expectedFacts": [line]}}
            forged = resolve | {"action": resolve["action"] | {"correctAnswer": {"sentences": [
                {"text": line + " 승인되지 않은 원인이 있습니다.", "citations": [1]},
            ]}}}
            assert api.client.post(item + "/resolve", json=forged, headers=reviewer).status_code == 400
            saved = api.client.post(item + "/resolve", json=resolve, headers=reviewer)
            assert saved.status_code == 200, saved.text
            detail = api.client.get(item, headers=reviewer).json()
            assert detail["questionCase"]["expectedFacts"] == [line]
            assert detail["questionCase"]["answerable"] is True
            assert api.client.get(item, headers=current_headers(signer, "reviewer", ["AI_REVIEW"])).status_code == 404

            async def revoke():
                async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
                    return await revoke_document(pool, signer.system, BUCKET, KEY)

            assert api.run(revoke())
            assert api.client.get(item, headers=reviewer).status_code == 404
            assert not database.admin.execute("SELECT active FROM broker.answer_review_artifact").fetchone()["active"]
            source = answer["citations"][0]["evidenceId"]
            assert api.client.get(f"/v1/analyses/{job}/evidence/{source}/source", headers=owner).json()["resultAccess"] == "DENIED"


def test_review_on_contract_closed_system_is_unavailable(launch, registration_files, signers):
    signer = signers[0]
    with run_host() as host:
        registration = hosted(registration_files, signer, host, "tc")
        host.contract = None
        with launch(revision=registration) as api:
            response = api.client.get("/v1/reviews", headers=current_headers(signer, "reviewer", ["AI_REVIEW"]))
            assert response.status_code == 503
            assert response.json()["code"] == "REVIEW_UNAVAILABLE"
