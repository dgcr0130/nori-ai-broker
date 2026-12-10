import json
import os
from uuid import uuid4

import pytest

from nori_ai_broker.db import open_pool
from nori_ai_broker.knowledge.index import revoke_document

from conftest import classification, need
from rag_support import BUCKET, DOC_READ, KEY, approved_runtime, markdown, process_ingest, process_job, registration_for, stage_file
from test_host_protocol1 import current_headers, run_host
from test_workflow import activate_workflow, submit

pytestmark = pytest.mark.postgres


def test_independent_host_and_document_revocations_close_result_and_history(
    database, launch, registration_files, signers, receiver, egress, tmp_path,
):
    signer = signers[0]
    question = "설비 사용법과 작동 방법을 알려 주세요"
    def respond(data):
        context = json.loads(data["messages"][1]["content"])
        if context["question"] == "짧게":
            references = [ref for turn in context.get("history", []) for ref in turn["references"] if ref["tag"] == "answer"]
            return classification(presentation={"kind": "BRIEF", "answerRef": references[0]["id"] if references else None})
        return classification(need(context["question"], "howTo", ["guidance"], action="HOW_TO"))

    receiver.structured = respond
    with run_host() as host:
        allowed = True
        decisions = []
        base = host.reply

        def reply(path, body):
            status, response = base(path, body)
            if path.endswith("/access-decisions"):
                decisions.append(body)
                if not allowed and any(scope["toolId"] == "document.user" for scope in body["scopes"]):
                    response["verdicts"] = ["DENY" if scope["toolId"] == "document.user" else verdict
                                            for scope, verdict in zip(body["scopes"], response["verdicts"], strict=True)]
            return status, response

        host.reply = reply
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=approved_runtime(receiver, registration)), timeout=30)
            api.run(stage_file(tmp_path, signer.system, KEY, markdown()), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            first = submit(api, signer, {"query": question}, DOC_READ)
            api.run(process_job(api, egress), timeout=30)

            def read():
                return api.client.get("/v1/analyses/" + first["jobId"], headers=current_headers(signer, "reader", DOC_READ)).json()

            citations = read()["result"]["payload"]["answer"]["citations"]
            assert citations
            embedded = len([call for call in receiver.accepted if "input" in call["data"]])
            changed = submit(api, signer, {"query": "짧게"}, DOC_READ, conversation=first["conversationId"])
            api.run(process_job(api, egress), timeout=30)
            restyled = api.client.get("/v1/analyses/" + changed["jobId"],
                                      headers=current_headers(signer, "reader", DOC_READ)).json()
            changed_citations = restyled["result"]["payload"]["answer"]["citations"]
            assert [row["location"] for row in changed_citations] == [row["location"] for row in citations]
            assert [row["evidenceId"] for row in changed_citations] != [row["evidenceId"] for row in citations]
            assert len([call for call in receiver.accepted if "input" in call["data"]]) == embedded
            allowed = False
            assert read()["resultAccess"] == "DENIED"
            history = api.client.get("/v1/conversations/" + first["conversationId"],
                                     headers=current_headers(signer, "reader", DOC_READ)).json()
            assert history["messages"][-1]["content"]["resultAccess"] == "DENIED"
            assert any(decision["purpose"] == "HISTORY_READ" for decision in decisions)
            stale = submit(api, signer, {"query": "짧게"}, DOC_READ, conversation=first["conversationId"])
            api.run(process_job(api, egress), timeout=30)
            blocked = api.client.get("/v1/analyses/" + stale["jobId"], headers=current_headers(signer, "reader", DOC_READ)).json()
            assert blocked["result"]["errorCode"] == "PLAN_INVALID"
            input_data = json.loads(receiver.accepted[-1]["data"]["messages"][1]["content"])
            assert not input_data.get("history")

            before = len([call for call in receiver.accepted if call["path"].endswith("embeddings")])
            denied = submit(api, signer, {"query": question}, DOC_READ, key=str(uuid4()))
            api.run(process_job(api, egress), timeout=30)
            assert len([call for call in receiver.accepted if call["path"].endswith("embeddings")]) == before
            assert api.client.get("/v1/analyses/" + denied["jobId"],
                                  headers=current_headers(signer, "reader", DOC_READ)).json()["result"]["status"] == "DENIED"

            allowed = True
            assert read()["result"]["status"] == "SUCCESS"

            async def revoke():
                async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
                    return await revoke_document(pool, signer.system, BUCKET, KEY)

            assert api.run(revoke(), timeout=15)
            assert read()["resultAccess"] == "DENIED"
            assert not host.calls

def test_document_policy_wins_after_host_model_approval_before_receiver(
    database, launch, registration_files, signers, receiver, egress, tmp_path, monkeypatch,
):
    import asyncio
    from threading import Event

    from nori_ai_broker import workflow

    original = workflow.authorize_query
    approved, proceed = Event(), Event()

    async def held(*args):
        accepted = await original(*args)
        if accepted == "ALLOW":
            approved.set()
            assert await asyncio.to_thread(proceed.wait, 10)
        return accepted

    monkeypatch.setattr(workflow, "authorize_query", held)
    signer = signers[0]
    question = "설비 사용법과 작동 방법을 알려 주세요"
    receiver.structured = lambda _: classification(need(question, "howTo", ["guidance"], action="HOW_TO"))
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=approved_runtime(receiver, registration)), timeout=30)
            api.run(stage_file(tmp_path, signer.system, KEY, markdown()), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            accepted = submit(api, signer, {"query": question}, DOC_READ)
            running = asyncio.run_coroutine_threadsafe(process_job(api, egress), api.loop)
            try:
                assert approved.wait(15)
                async def revoke():
                    async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
                        return await revoke_document(pool, signer.system, BUCKET, KEY)
                assert api.run(revoke(), timeout=10)
            finally:
                proceed.set()
                running.result(timeout=20)
            assert len([call for call in receiver.accepted if "input" in call["data"]]) == 1
            response = api.client.get("/v1/analyses/" + accepted["jobId"],
                                      headers=current_headers(signer, "reader", DOC_READ)).json()
            assert response["result"]["status"] == "SOURCE_UNAVAILABLE"
            assert not response["result"]["payload"]["answer"]["citations"]
            call = database.admin.execute("""
                SELECT state FROM broker.model_call WHERE job_id=%s AND role='query_embedding'
                """, (accepted["jobId"],)).fetchone()
            assert call["state"] == "NOT_SENT"
