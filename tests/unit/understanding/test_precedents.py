import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from conftest import workflow
from nori_ai_broker import execution, model_egress, workflow as workflow_module
from nori_ai_broker.model_contract import ModelProfile, fingerprint
from nori_ai_broker.model_gateway import Approval
from nori_ai_broker.references import ContractError
from nori_ai_broker.scheduler import PRECEDENT_QUERY_STAGE, PRECEDENT_SELECTION_STAGE, optional_query_stage
from nori_ai_broker.understanding.context import approved_context
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.precedents import mask_question, registered_corpus
from nori_ai_broker.understanding.reading import REQUEST_LENGTH
from nori_ai_broker.understanding.types import SPECIAL_INTENTS


QUESTION = "이 AI가 지원하는 기능이 뭐야?"
ADMITTED = datetime(2026, 12, 16, tzinfo=UTC)


def classification_fixture(input_tokens=11_264):
    registration = workflow("tc")
    profile = ModelProfile.model_construct(role="classification", model="fixture", prompt="", evidence_tokens=0,
                                            input_tokens=input_tokens, instruction_tokens=3_500, template_token_overhead=64,
                                            output_tokens=1_024, thinking=False)
    context = approved_context({}, ZoneInfo(registration.timezone), ADMITTED)
    text = analyze_text(QUESTION, registration, context.zone, context.reference_time)
    request, _ = execution._classification_request(text, context, registration, (profile,), ())
    corpus = registration.precedents
    result = {"space": corpus.space, "vectors": [list(corpus.vectors[mask_question(QUESTION)])]}
    return registration, profile, (text, context), request, result


def test_registered_corpus_and_nearest_examples():
    registration, profile, analyzed, request, result = classification_fixture()
    corpus = registration.precedents
    assert len(corpus.examples) == 1737 and len(corpus.vectors) == 1705
    # 모든 기능에 확정된 예시가 있어야 그 기능을 물은 질문에 같은 유형의 예시가 붙습니다.
    assert {need.intent for row in corpus.examples for need in row.needs} == {*registration.intents, *SPECIAL_INTENTS}
    altered_intents = {name:rule for name,rule in registration.intents.items() if name != "howTo"}
    assert registered_corpus({"sha256":corpus.sha256}, altered_intents, "system-a") is None
    with pytest.raises(ValueError, match="선례 의도가 등록 계약"):
        registered_corpus({"sha256":corpus.sha256}, altered_intents, "tc")
    assert mask_question("EQP-001 EqpName abc.def x_0 Text") == "# # # # text"
    nearest = corpus.nearest(result)
    assert len(nearest) == 8 and nearest[0].masked == mask_question(QUESTION)
    # 가까운 선례가 없는 질문에도 답의 모양을 보여 줄 예시를 그대로 넣습니다.
    assert len(corpus.nearest({"space": corpus.space, "vectors": [[1.0] + [0.0]*1023]})) == 8
    for broken in (None, {"space": "other", "vectors": result["vectors"]}, {"space": corpus.space, "vectors": []},
                   {"space": corpus.space, "vectors": [[2.0] + [0.0]*1023]}, {"space": corpus.space, "vectors": [[0.0]]}):
        assert corpus.nearest(broken) == ()


def test_examples_are_dropped_from_the_farthest_until_the_input_fits():
    registration, profile, (text, context), request, result = classification_fixture()
    nearest = registration.precedents.nearest(result)
    full, used = execution._classification_request(text, context, registration, (profile,), nearest)
    assert used == nearest and full.schema == request.schema and full.instructions == request.instructions
    assert [row["question"] for row in json.loads(full.text)["examples"]] == [row.question for row in nearest]
    three, _ = execution._classification_request(text, context, registration, (profile,), nearest[:3])
    limit = profile.instruction_tokens + profile.template_token_overhead + len(three.text.encode())
    _, tight, *_ = classification_fixture(limit)
    assert execution._classification_request(text, context, registration, (tight,), nearest) == (three, nearest[:3])
    with pytest.raises(ValueError, match="INPUT_BUDGET_EXCEEDED"):
        execution._classification_request(text, context, registration, (tight.model_copy(update={"input_tokens": 3_600}),), nearest)


def test_precedent_query_needs_the_registered_space_and_call_budget():
    registration, *_ = classification_fixture()
    corpus = registration.precedents
    query_profile = SimpleNamespace(embedding=SimpleNamespace(identity=corpus.space), prepare=lambda data: None)
    system = SimpleNamespace(call_budget=12, routes={"query_embedding": ["query"]})
    pinned = SimpleNamespace(systems={"tc": system, "other": system}, profiles={"query": query_profile})

    def query(owner, used):
        return execution._precedent_query_input(QUESTION, registration, pinned, {"owner_system": owner, "calls_used": used})

    assert query("tc", 0) == {"items": [mask_question(QUESTION)]}
    assert query("other", 0) is None
    assert query("tc", 11) is None
    query_profile.embedding.identity = "0"*64
    assert query("tc", 0) is None


@pytest.mark.parametrize("query_state", ["CONFIRMED", "FAILED"])
def test_precedent_stage_reconstruction_and_resume(monkeypatch, query_state):
    registration, profile, _, request, result = classification_fixture()
    corpus = registration.precedents
    pinned = SimpleNamespace(profiles={"profile": profile},
                             systems={"tc": SimpleNamespace(routes={"classification": ["profile"]})})
    preparation = {"question":QUESTION,"references":{},"referenceOrder":[],"blocked":{},
                   "analysisDigest":fingerprint(request.text),"precedentSelection":True}
    job = {"request_fields":{},"created_at":ADMITTED,"owner_system":"tc","runtime_revision":"runtime","id":uuid4()}
    stages = {
        PRECEDENT_QUERY_STAGE: {"state":query_state,"input":{"items":[mask_question(QUESTION)]},
                                "result":result if query_state=="CONFIRMED" else {"error":"LLM_UNAVAILABLE"}},
        PRECEDENT_SELECTION_STAGE: {"state":"PENDING","input":{"assetSha256":corpus.sha256,"space":corpus.space},"result":None}
    }
    inserted = []

    @asynccontextmanager
    async def transaction():
        yield

    @asynccontextmanager
    async def connection():
        yield SimpleNamespace(transaction=transaction)

    async def runtime(db, revision):
        return pinned

    async def stage(db, job, name):
        return stages.get(name)

    async def current(db, store, job):
        return job

    async def add(db, job, name, role, data):
        assert name not in stages
        inserted.append(name)
        stages[name] = {"state":"PENDING","input":data,"result":None}

    async def save(db, job, name, value):
        stages[name].update(state="CONFIRMED",result=value)

    async def scopes(*args, **kwargs):
        return {}

    monkeypatch.setattr(execution,"runtime",runtime)
    monkeypatch.setattr(execution,"_stage",stage)
    monkeypatch.setattr(execution,"_current",current)
    monkeypatch.setattr(execution,"_add_stage",add)
    monkeypatch.setattr(execution,"_save",save)
    monkeypatch.setattr(execution,"decide_scopes",scopes)
    monkeypatch.setattr(execution.ExecutionIdentity,"from_job",lambda job: SimpleNamespace(deadline=ADMITTED))
    store = SimpleNamespace(pool=SimpleNamespace(connection=connection), access=None)
    assert asyncio.run(execution.complete_precedent_classification(store,job,registration,preparation))
    assert asyncio.run(execution.complete_precedent_classification(store,job,registration,preparation))
    assert inserted == [execution.CLASSIFICATION]
    assert optional_query_stage(PRECEDENT_QUERY_STAGE) and not optional_query_stage(execution.CLASSIFICATION)
    text = stages[execution.CLASSIFICATION]["input"]["text"]
    assert (text != request.text) == (query_state == "CONFIRMED")
    for special in ("GENERAL_HELP", "OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY"):
        raw = {"needs": [{"request": QUESTION[:REQUEST_LENGTH], "intent": special, "subjects": []}]}
        plan = asyncio.run(execution.plan_requirements(store,job,registration,preparation,raw))
        assert [item["intent"] for item in plan["requirements"]] == [special]
    stages[PRECEDENT_SELECTION_STAGE]["result"]["indices"] = [-1]
    with pytest.raises(ContractError, match="저장된 분류 선례"):
        asyncio.run(execution.plan_requirements(store,job,registration,preparation,raw))


def test_workflow_sends_authorized_query_then_one_classification(monkeypatch):
    registration, profile, _, request, result = classification_fixture()
    query_profile = SimpleNamespace(embedding=SimpleNamespace(identity=registration.precedents.space), prepare=lambda data: None)
    pinned = SimpleNamespace(profiles={"classification": profile,"query":query_profile},
                             systems={"tc":SimpleNamespace(call_budget=12,routes={"classification":["classification"],"query_embedding":["query"]})})
    job = {"id":uuid4(),"worker_id":uuid4(),"ownership":1,"request_message_id":uuid4(),"request_fields":{},
           "created_at":ADMITTED,"owner_system":"tc","runtime_revision":"runtime","calls_used":0}
    stages = {execution.PREPARATION:{"state":"PENDING","input":{},"result":None}}
    sent, authorized = [], []

    @asynccontextmanager
    async def transaction():
        yield

    @asynccontextmanager
    async def connection():
        yield SimpleNamespace(transaction=transaction)

    async def one(*args):
        return {"content":QUESTION}

    async def runtime(*args):
        return pinned

    async def stage(db, job, name):
        return stages.get(name)

    async def history(*args):
        return []

    async def scopes(*args, **kwargs):
        return {}

    async def current(*args):
        return job

    async def add(db, job, name, role, data):
        assert name not in stages
        stages[name] = {"state":"PENDING","input":data,"result":None}
        if role != "local":
            job["calls_used"] += 1

    async def save(db, job, name, value):
        stages[name].update(state="CONFIRMED",result=value)

    async def state(*args):
        return job, stages[execution.PREPARATION], registration

    async def step(*args):
        name = next(name for name in (PRECEDENT_QUERY_STAGE,execution.CLASSIFICATION) if stages.get(name,{}).get("state") == "PENDING")
        return {"approval":name,"timeout":1,"stage":name}

    async def authorize(store,job,phase,approval,timeout):
        assert phase["state"]=="CONFIRMED" and phase["result"]["precedentSelection"]
        authorized.append(approval)
        return "ALLOW"

    async def dispatch(egress,approval,timeout):
        sent.append(approval)

    async def confirm(store,state):
        name = state["approval"]
        stages[name].update(state="CONFIRMED",result=result if name==PRECEDENT_QUERY_STAGE else {})
        return True

    for name, value in (("one",one),("runtime",runtime),("_stage",stage),("_current",current),
                        ("_add_stage",add),("_save",save),("_history",history),("_prompt_history",history),("decide_scopes",scopes)):
        monkeypatch.setattr(execution,name,value)
    monkeypatch.setattr(execution.ExecutionIdentity,"from_job",lambda job: SimpleNamespace(deadline=ADMITTED,permissions=frozenset()))
    for name,value in (("workflow_state",state),("_stage",stage),("next_step",step),("authorize_classification",authorize),
                       ("dispatch",dispatch),("confirm_dispatch",confirm)):
        monkeypatch.setattr(workflow_module,name,value)
    store = SimpleNamespace(pool=SimpleNamespace(connection=connection),access=SimpleNamespace(host=lambda owner: SimpleNamespace(tools={})))
    graph = workflow_module.build_graph(store,None)
    invocation = {"job_id":job["id"],"worker_id":job["worker_id"],"ownership":1}
    first = asyncio.run(graph.ainvoke(invocation))
    assert first["continue_execution"] and sent==[PRECEDENT_QUERY_STAGE] and execution.CLASSIFICATION not in stages
    assert stages[PRECEDENT_QUERY_STAGE]["input"]=={"items":[mask_question(QUESTION)]}
    second = asyncio.run(graph.ainvoke(invocation))
    assert second["continue_execution"] and sent == authorized == [PRECEDENT_QUERY_STAGE,execution.CLASSIFICATION]
    assert job["calls_used"]==2 and stages[PRECEDENT_SELECTION_STAGE]["state"]=="CONFIRMED"
    assert len(json.loads(stages[execution.CLASSIFICATION]["input"]["text"])["examples"]) == 8


@pytest.mark.parametrize("grant", [False, True])
def test_egress_requires_precedent_workflow_approval(monkeypatch, grant):
    data = {"items":[mask_question(QUESTION)]}
    payload = {"path":"/embeddings","body":{"input":data["items"]}}
    approval = Approval(uuid4(),1,1,2,fingerprint(payload))
    row = {"state":"RESERVED","deadline":datetime(2027,1,1,tzinfo=UTC),"ownership":1,"generation":2,
           "digest":approval.digest,"payload":payload,"owner_system":"tc","endpoint":"model","group_id":"gpu",
           "job_id":uuid4(),"stage":PRECEDENT_QUERY_STAGE,"input":data}
    config = SimpleNamespace(systems={"tc":None},endpoints={"model":None},groups={"gpu":None})
    observed = []

    @asynccontextmanager
    async def transaction():
        yield

    @asynccontextmanager
    async def connection():
        yield SimpleNamespace(transaction=transaction)

    async def gate(*args):
        return None

    async def current(*args):
        return config

    async def now(*args):
        return ADMITTED

    async def reconcile(*args):
        return row

    async def one(db,query,parameters):
        if "model_group" in query:
            return {"generation":2,"fencing":False}
        if "workflow_model_approval" in query:
            observed.append(("approval",parameters))
            return {"allowed":1} if grant else None
        return {"owned":1}

    async def live(*args):
        observed.append(("next-guard",None))
        return False

    for name,value in (("lock_gate",gate),("effective_runtime",current),("current_time",now),
                       ("reconcile_call",reconcile),("one",one),("_rag_live",live)):
        monkeypatch.setattr(model_egress,name,value)
    assert asyncio.run(model_egress.consume_dispatch(SimpleNamespace(connection=connection),approval,None)) is None
    assert observed[0] == ("approval",(approval.call_id,approval.attempt,approval.ownership,approval.digest,ADMITTED))
    assert (len(observed)==2) == grant
