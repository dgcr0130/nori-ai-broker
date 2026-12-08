import os
from copy import deepcopy

import pytest

from nori_ai_broker.db import open_pool
from nori_ai_broker.knowledge.documents import DocumentError
from nori_ai_broker.knowledge.index import stage_document, stage_reindex

from rag_support import BUCKET, KEY, approved_runtime, markdown, process_ingest, registration_for, stage_file, stage_object
from test_host_protocol1 import run_host
from test_workflow import activate_workflow

pytestmark = pytest.mark.postgres


def test_source_version_reuses_identical_input_and_new_space_switches_atomically(
    database, launch, registration_files, signers, receiver, egress, tmp_path,
):
    signer = signers[0]
    raw = markdown()
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            original = approved_runtime(receiver, registration)
            assert api.run(activate_workflow(receiver, registration, config=original), timeout=30)
            first = api.run(stage_file(tmp_path, signer.system, KEY, raw), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            assert len(receiver.accepted) == 1

            def state():
                return database.admin.execute("""
                    SELECT s.active_index,i.space,g.runtime_revision
                    FROM broker.rag_state s JOIN broker.rag_index i ON i.id=s.active_index
                    JOIN broker.admission_gate g ON g.id WHERE s.system_id=%s
                    """, (signer.system,)).fetchone()

            same_content = api.run(stage_object(signer.system, KEY, raw, "new-object-version"), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            assert len(receiver.accepted) == 1
            assert state()["active_index"] == same_content != first

            async def invalid_replacement():
                async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
                    return await stage_document(pool, signer.system, BUCKET, KEY, b"\xef\xbb\xbf" + raw, "invalid", {})

            with pytest.raises(DocumentError):
                api.run(invalid_replacement(), timeout=15)
            assert state()["active_index"] == same_content
            rejected = database.admin.execute("SELECT object_key,line FROM broker.rag_rejection").fetchone()
            assert rejected == {"object_key": KEY, "line": 1}
            assert database.admin.execute("""
                SELECT count(DISTINCT revision) AS bytes, count(DISTINCT source_version) AS versions
                FROM broker.rag_document WHERE system_id=%s
                """, (signer.system,)).fetchone() == {"bytes": 1, "versions": 2}

            candidate = deepcopy(original)
            candidate["revision"] += "-candidate"
            for role in ("query_embedding", "ingest_embedding"):
                profile = candidate["profiles"]["a-" + role]
                profile["embedding"].update(weights="e" * 64, pooling="mean")
                profile["model"] = "embed-model-rebuilt"
            assert api.run(activate_workflow(receiver, registration, config=candidate), timeout=30)
            old = state()
            assert old["runtime_revision"] == original["revision"]

            async def reindex():
                async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
                    return await stage_reindex(pool, signer.system, candidate["revision"])

            new_index = api.run(reindex(), timeout=25)
            assert state() == old
            api.run(process_ingest(api, egress), timeout=30)
            assert len(receiver.accepted) == 2
            assert receiver.accepted[-1]["data"]["model"] == "embed-model-rebuilt"
            new = state()
            assert new["active_index"] == new_index and new["space"] != old["space"]
            assert new["runtime_revision"] == candidate["revision"]

def test_approved_batches_keep_shared_turns_and_recover_an_unconsumed_reservation(
    database, launch, registration_files, signers, receiver, egress, tmp_path,
):
    from time import monotonic

    from conftest import classification, need
    from nori_ai_broker.knowledge.index import ingest_batch
    from nori_ai_broker.worker import claim_system_call
    from rag_support import DOC_READ, process_job
    from test_model_routing import system_call
    from test_workflow import submit

    signer = signers[0]
    query = "안녕하세요"
    receiver.structured = lambda _data: classification(need(query, "GENERAL_HELP", [], action="HELP"))
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            config = approved_runtime(receiver, registration, shared=True)
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)
            raw = markdown("\n\n".join(f"설비 사용법의 제{i}단계를 확인합니다." for i in range(5)))
            started = monotonic()
            file = api.run(stage_file(tmp_path, signer.system, KEY, raw), timeout=25)
            store = api.app.state.jobs
            api.run(ingest_batch(store), timeout=20)
            reserved, _ = api.run(claim_system_call(store), timeout=15)
            database.admin.execute("UPDATE broker.model_call SET dispatch_until=clock_timestamp() WHERE call_id=%s",
                                   (reserved.call_id,))
            for _ in range(12):
                submit(api, signer, {"query": query}, DOC_READ)
                api.run(process_job(api, egress), timeout=25)
                api.run(system_call(store, egress), timeout=25)
                api.run(ingest_batch(store), timeout=25)
                active = database.admin.execute(
                    "SELECT status FROM broker.rag_index WHERE id=%s", (file,),
                ).fetchone()["status"]
                if active == "ACTIVE":
                    break
            assert active == "ACTIVE"
            # 지원 부하에는 앞선 적재 없이 사용자 2회와 적재 1회가 세 묶음까지 발생합니다.
            assert monotonic() - started < 100
            calls = [(entry["key"], "input" in entry["data"]) for entry in receiver.accepted]
            assert sum(is_ingest for _, is_ingest in calls) == 3
            recovered = [key for key, is_ingest in calls if is_ingest and key[1] == str(reserved.call_id)]
            assert len(recovered) == 1 and recovered[0][2] > reserved.attempt
            assert receiver.high_water == {"gpu-a": 1}
            run = 0
            for _, is_ingest in calls:
                if is_ingest:
                    assert run <= 2
                    run = 0
                else:
                    run += 1
