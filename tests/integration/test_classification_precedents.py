import json

import pytest

from conftest import Signer, workflow
from classification_support import verdict
from test_host_protocol1 import run_host
from test_model_routing import run_job
from test_workflow import activate_workflow, hosted, runtime, stage, submit

from nori_ai_broker.model_contract import ModelProfile
from nori_ai_broker.scheduler import PRECEDENT_QUERY_STAGE, PRECEDENT_SELECTION_STAGE
from nori_ai_broker.understanding.precedents import mask_question


pytestmark = pytest.mark.postgres


@pytest.fixture(scope="session")
def signers():
    return Signer("tc"), Signer("system-b")


@pytest.mark.parametrize("invalid_embedding", [False, True])
def test_registered_precedent_query_through_job_and_egress(
    launch, registration_files, signers, database, receiver, egress, invalid_embedding,
):
    question = "이 AI가 지원하는 기능이 뭐야?"
    corpus = workflow("tc").precedents
    vector = list(corpus.vectors[mask_question(question)])
    receiver.embedding_vectors = (vector,)
    receiver.embedding_response_mode = "dimension" if invalid_embedding else None
    receiver.structured = lambda payload: verdict(payload, GENERAL_HELP=())
    with run_host() as host:
        registration = hosted(registration_files, signers[0], host, "tc")
        config = runtime(receiver, registration)
        config["systems"]["tc"] = config["systems"].pop("system-a")
        for role in ("query_embedding", "ingest_embedding"):
            profile = config["profiles"][f"a-{role}"]
            profile.update(model="bge-m3", tokenizer="bge-gguf-daec91ffb5dd")
            profile["embedding"] = {
                "weights": "daec91ffb5dd0c27411bd71f29932917c49cf529a641d0168496c3a501e3062c",
                "tokenizer": profile["tokenizer"], "pooling": "cls", "normalize": True,
                "preprocessing": "bge-m3-gguf-cls-l2", "dimensions": 1024,
            }
            assert ModelProfile.model_validate(profile).embedding.identity == corpus.space
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)
            job = submit(api, signers[0], {"query": question}, ["EQP_READ"])
            assert api.run(run_job(api.app.state.jobs, egress), timeout=30)
            query = stage(database, job["jobId"], PRECEDENT_QUERY_STAGE)
            selection = stage(database, job["jobId"], PRECEDENT_SELECTION_STAGE)
            classification = stage(database, job["jobId"], "classification")
            assert query["state"] == ("FAILED" if invalid_embedding else "CONFIRMED")
            assert selection["state"] == classification["state"] == "CONFIRMED"
            assert bool(selection["result"]["indices"]) is not invalid_embedding
            assert bool(json.loads(classification["input"]["text"])["examples"]) is not invalid_embedding
            assert [entry["data"]["model"] for entry in receiver.accepted] == ["bge-m3", "chat-model"]
            assert not host.calls
