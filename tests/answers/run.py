"""문항을 실제 broker 코드로 이해·계획·조회·답 쓰기까지 이어 돌립니다. DB와 네트워크를 쓰지 않습니다.

    python tests/answers/run.py --out 폴더 [--ids TC-0001,TC-0002] [--responses 응답.jsonl …] [--profiles 프로필.json]
        [--config 등록.yaml] [--server-only] [--no-check]

모델 응답은 `{"id", "stage", "content"}` 줄로 넣습니다. stage는 embedding(벡터), classification, writing, check,
change-kind(모델 변경인지 고른 답),
change(모델 변경 요청을 읽은 답), new-model(새 모델 요청을 읽은 답)이고 벡터가 아닌 것은 모델이 쓴 JSON 문자열입니다. 단계가
없으면 classification으로 봅니다. 아직 없는 응답은 보낼 요청문을 `requests.jsonl`에 적으므로, 밖에서 모델에 보낸 뒤 응답을 더해 다시
돌리면 이어집니다. 답까지 만든 문항은 `answers.jsonl`에 적고 `score.py`로 채점합니다.
`--server-only`는 작성 모델 없이 서버가 만든 글만으로 답을 냅니다. `--no-check`는 버린 문서 문장을 모델에 다시 묻지 않고 답을 냅니다.

DB가 없어 여기서 돌지 않는 부분과 그 부분을 덮는 통합 시험(tests/integration)입니다.
- 권한 판정과 응답 뒤 권한 재확인: test_access_decisions.py, test_result_access_v1.py
- 문서 검색(임베딩·점수·라운드)과 원인 조사에 문서를 덧붙이는 보완 검색: test_rag_rounds.py. 여기서는 정답표가 가리킨 문서 절을 찾은 것으로 봅니다
- 단계 저장·재개·중복 전송 방지: test_worker_recovery.py, test_workflow.py
- 답·근거 저장과 화면 표시, 앞선 답 다시 쓰기, 이어서 묻기: test_result_views.py
- 앞선 대화에서 참조를 고르는 SQL: test_workflow.py. 여기서는 문항 조건으로 참조를 바로 만듭니다
- 한 질문의 도구 호출 한도: 이 한도에 걸리는 통합 시험은 없습니다. 여기서는 등록된 한도를 같은 순서로 세어 흉내 냅니다
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import traceback
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid5

import pytest

import expected as X
import score as S
from world import KST, TOOLS, Response, World

sys.path[:0] = [str(X.ROOT / "src"), str(X.ROOT / "tests")]
import model_change_case as M  # noqa: E402
from nori_ai_broker import answers, code_review, execution, host, model_change  # noqa: E402
from nori_ai_broker.json_codec import canonical_json  # noqa: E402
from nori_ai_broker.knowledge.documents import document_titles, validate_document  # noqa: E402
from nori_ai_broker.knowledge.workflow import document_result  # noqa: E402
from nori_ai_broker.model_contract import ModelInputError, ModelProfile  # noqa: E402
from nori_ai_broker.references import resolve_references  # noqa: E402
from nori_ai_broker.registration import HostRegistration, ToolContract, _workflow  # noqa: E402
from nori_ai_broker.scheduler import CHANGE_STAGE, KIND_STAGE, NEW_MODEL_STAGE, REVIEW_KIND_STAGE  # noqa: E402
from nori_ai_broker.understanding.context import approved_context  # noqa: E402
from nori_ai_broker.understanding.convert import to_plan  # noqa: E402
from nori_ai_broker.understanding.graph import build_graph  # noqa: E402
from nori_ai_broker.understanding.mentions import analyze_text  # noqa: E402
from nori_ai_broker.understanding.needs import settle  # noqa: E402
from nori_ai_broker.understanding.precedents import mask_question  # noqa: E402
from nori_ai_broker.understanding.reading import REQUEST_LENGTH, ReadingError, build_reading, choices, parse_reading  # noqa: E402

# 이 실행기가 기대는 broker 함수는 모두 여기 있습니다. broker에서 이름이 바뀌면 이 표만 고칩니다.
BROKER = SimpleNamespace(
    references=resolve_references, context=approved_context, analyze=analyze_text, choices=choices, reading=build_reading, parse=parse_reading,
    settle=settle, graph=build_graph, plan=to_plan, classification_input=execution._classification_input, gather=execution.gather_requirements,
    execute=execution._execute_need, document_result=document_result, query_result=host.QueryResult, host_response=host._response,
    draft=answers.answer_draft, needs_writing=answers.needs_writing, writing_input=answers.writing_input, sent_count=answers._sent_count, accepted=answers.accepted_sentences,
    sent_facts=answers.sent_facts, to_check=answers.sentences_to_check, cited_pieces=answers.cited_pieces, fitted_check=answers.fitted_check, check_input=answers.check_input,
    supported=answers.supported_sentences,
    result=answers.build_result, restyled=answers.restyled_result, mask=mask_question,
    asks_kind=model_change.asks_kind, kind_input=model_change.kind_input, changes=model_change.planned_changes, opening=model_change.opening, propose=model_change.propose, without_changes=model_change.without_changes, combined=model_change.combined,
    asks_review=code_review.asks_kind, review_input=code_review.kind_input, review=code_review.planned_review, review_opening=code_review.opening, reviewed=code_review.combined,
    beside_changes=code_review.beside_changes,
)
DATABASE_STEPS = {  # DB를 쓰는 함수 대신 여기서 만든 함수를 씁니다
    "call": "_execute_call", "reserve": "_reserve_call", "documents": "gather_documents", "sources": "registered_sources", "scopes": "current_source_scopes",
}

SYSTEM = "TC"
JOBS = UUID("00000000-0000-4000-8000-00000000a115")
CONTRACT = X.ROOT / "tests" / "fixtures" / "protocol-v2" / "contract-tc.json"
CONFIG = X.ROOT / "config" / "systems" / "tc.yaml"
MODEL_CHANGE_TOOLS = ("tc.model.changeContext", "tc.model.proposeChange", "tc.model.proposeNew")
CHANGE_STAGES = {KIND_STAGE: "change-kind", NEW_MODEL_STAGE: "new-model", CHANGE_STAGE: "change"}
REVIEW_STAGES = {REVIEW_KIND_STAGE: "review-kind"}
STAGES = ("embedding", "classification", "writing", "check", *CHANGE_STAGES.values(), *REVIEW_STAGES.values())


@dataclass(frozen=True)
class Request:
    """밖에서 모델에 보내고 응답을 돌려받아야 하는 요청입니다."""

    id: str
    stage: str
    data: dict


@dataclass(frozen=True)
class Outcome:
    id: str
    status: str  # ANSWERED PENDING FAILED
    answer: str | None = None
    request: Request | None = None
    error: str | None = None
    intents: tuple[str, ...] = ()
    calls: tuple[dict, ...] = ()
    rejected: tuple[dict, ...] = field(default=(), repr=False)
    snapshot: dict | None = field(default=None, repr=False)  # 앞선 답으로 다시 쓸 때 필요한 자료입니다


@dataclass(frozen=True)
class Options:
    responses: Mapping[tuple[str, str], object]  # {(문항, 단계): 응답}
    profiles: Mapping[str, ModelProfile]
    server_only: bool
    config: Path
    check: bool


@lru_cache(maxsize=1)
def registration(config: Path):
    """등록 설정을 새 도구 계약으로 읽습니다. 문서 도구와 모델 변경 도구는 계약 시험 자료의 것을 씁니다."""
    documents = {tool["toolId"]: ToolContract(tool["inputSchema"], tool["outputSchema"], frozenset(tool["requiredPermissions"]))
                 for tool in json.loads(CONTRACT.read_text(encoding="utf-8"))["tools"] if tool["toolId"].startswith("document.") or tool["toolId"] in MODEL_CHANGE_TOOLS}
    return _workflow(config, HostRegistration("", "", "", "", "", 8, "", _contracts() | documents))[0]


@lru_cache(maxsize=1)
def _contracts():
    return {name: ToolContract("self.v1" if not inputs else ",".join(f"{field}:{'instant' if field in {'from', 'to'} else 'string'}" for field in inputs),
                               ",".join(f"{path}:{kind}" for path, kind in fields.items()), frozenset({"READ"}))
            for name, (inputs, fields) in TOOLS.items()}


# ---------------------------------------------------------------- 문맥

def _job(question: X.Question, rules):
    setting = question.setting
    window = {"timeWindow": dict(zip(("from", "to"), setting.screen_period, strict=True))} if setting.screen_period else {}
    context = {"timezone": str(setting.zone) if setting.zone is not KST else "Asia/Seoul", "referenceTime": X.utc_text(setting.now)} | window
    fields = {"context": context, "resourceRefs": [{"type": "EQP", "ref": setting.screen}] if setting.screen else []}
    return {"id": uuid5(JOBS, question.id), "revision": "test", "request_fields": fields, "created_at": setting.now, "owner_system": SYSTEM,
            "permission_codes": sorted({code for rule in rules.intents.values() for code in rule.source_permissions})}


def _references(question, candidates, window, priors):
    """승인된 화면 선택과 앞선 대화입니다."""
    setting, found = question.setting, {}

    def add(row):
        found[row["id"]] = row | {"scopes": []}

    for (kind, value), known in candidates.items():
        if known is not None:
            add({"id": f"r{len(found) + 1}", "kind": "REQUEST", "tag": "target", "type": kind, "value": value})
    if window:
        add({"id": "t1", "kind": "REQUEST", "tag": "period", "value": list(window)})
    if setting.history:
        add({"id": "h1", "kind": "HISTORY", "tag": "target", "type": "EQP", "value": setting.history, "order": 1})
    if setting.history_period:
        add({"id": "h2", "kind": "HISTORY", "tag": "period", "type": None, "value": list(setting.history_period), "order": 1})
    for index, entry in enumerate(setting.pending, 1):
        intent, output, missing, target, period = entry.split("|")
        add({"id": f"p{index}", "kind": "HISTORY", "tag": "resume", "intent": intent, "outputs": [output], "missing": missing.split(","),
             "target": target or None, "period": period.split("/") if period else None, "order": 1})
    for index, snapshot in enumerate(priors, 1):
        order = len(priors) + 1 - index
        add({"id": f"a{order}", "kind": "HISTORY", "tag": "answer", "verified": snapshot, "order": order})
    return found


def _prior_snapshots(question: X.Question, options: Options) -> list[dict]:
    """앞선 답입니다. 정답표가 정한 요구를 물은 것으로 보고 같은 코드로 만듭니다."""
    found = []
    for name, needs in (("prior", question.setting.prior), ("later", question.setting.later)):
        if needs in {None, "없음"}:
            continue
        spoken, reading = _spoken(X.parse_needs(needs), question.setting, registration(options.config))
        before = X.Question(f"{question.id}/{name}", spoken, needs, "NONE", "fixture", "", "", replace(question.setting, prior=None, later=None))
        outcome = run(before, replace(options, responses={(before.id, "classification"): reading}, server_only=True))
        if outcome.snapshot is None:
            raise ValueError(f"{question.id}의 앞선 답을 만들지 못했습니다: {outcome.error}")
        found.append(outcome.snapshot)
    return found


def _spoken(needs, setting, rules):
    """요구를 그대로 말한 질문과, 모델이 그 질문을 바르게 읽은 응답입니다."""
    parts, rows = [], []
    for need in needs:
        rule = rules.intents[need.intent]
        words = "와 ".join(rule.outputs[name].description for name in need.outputs)
        part = " ".join(piece for piece in (need.target.partition(":")[2], need.period.partition(":")[2], words, "알려 주세요") if piece)
        parts.append(part)
        rows.append({"request": part[:REQUEST_LENGTH], "intent": need.intent, "subjects": [need.target.partition(":")[2]]})
    text = ". ".join(parts)
    found = BROKER.choices(BROKER.analyze(text, rules, setting.zone, setting.now), BROKER.context({}, setting.zone, setting.now))
    if found.asks_times or found.calculates:
        raise ValueError(f"앞선 질문이 기간을 둘 이상 말하거나 계산을 묻습니다: {text}")
    return text, {"needs": rows}


# ---------------------------------------------------------------- DB 대신 답하는 부분

def _nested(values):
    shown: dict = {}
    for path, value in values.items():
        place = shown
        *parents, name = path.split(".")
        for parent in parents:
            place = place.setdefault(parent, {})
        place[name] = value
    return shown


def _answered_call(world: World, job, tool: str, response: Response, resource: str):
    """가상 공장의 응답을 호스트 응답 봉투로 감싸, 실제 응답 검사를 그대로 거치게 합니다."""
    code = {"DENIED": 403, "SOURCE_UNAVAILABLE": 503, "TIMEOUT": 504, "FAILED": 400}.get(response.status, 200)
    read = response.status in {"SUCCESS", "EMPTY", "PARTIAL"}
    envelope = {"version": "1", "systemId": SYSTEM, "jobId": str(job["id"]), "toolId": tool, "status": response.status, "warnings": [],
                "observedAt": X.utc_text(world.now.replace(microsecond=0)), "missingFields": list(response.missing) if code == 200 else [],
                "retentionMeta": {"missingRanges": [{"from": start, "to": end} for start, end in response.missing_ranges], "unverifiedRanges": []},
                "data": {"items": [{"ref": item.ref, "text": tool, "values": _nested(item.values)} for item in response.items]} if read else None,
                "errorCode": None if code == 200 else "TEST"}
    identity = SimpleNamespace(system_id=SYSTEM, job_id=job["id"])
    return BROKER.host_response((code, envelope), identity, tool, _contracts()[tool], resource, datetime.now(UTC) + timedelta(minutes=1)).stored()


def _database_steps(question, world, job, calls, rules):
    held: dict[tuple[int, object], str] = {}  # 잡은 자리와 도구입니다

    async def reserve(_store, _job, _registration, requirement, position, request, waiting):
        tools = [*held.values(), *(tool for _, tool in waiting)]
        if len(tools) >= rules.max_tools or tools.count(request["tool"]) >= rules.max_per_tool:
            return "CALL_LIMIT"
        held[requirement["index"], position] = request["tool"]
        return None

    async def call(_store, _job, _registration, requirement, position, request):
        place = requirement["index"], position
        if place not in held:
            tools = list(held.values())
            if len(tools) >= rules.max_tools or tools.count(request["tool"]) >= rules.max_per_tool:
                return BROKER.query_result("CALL_LIMIT").stored()
            held[place] = request["tool"]
        response = world.respond(request["tool"], request["arguments"])
        calls.append({"tool": request["tool"], "arguments": request["arguments"]} | ({"missing": response.missing_ranges} if response.missing_ranges else {}))
        return _answered_call(world, job, request["tool"], response, request["target"] or "actor:self")

    async def documents(store, _job, _registration, planned, text, _drive, _tools):
        completed = {}
        for index, item in _ordered([item | {"requirements": planned["requirements"]} for item in planned["requirements"]]):
            rule = rules.intents.get(item["intent"])
            if rule and rule.document and not item.get("error"):
                parents = _sections(question.id, rule.document)
                completed[index] = BROKER.document_result(job, rule, item, {"error": None if parents else "RAG_INSUFFICIENT", "parents": parents})
            else:
                completed[index] = await BROKER.execute(store, job, rules, item, completed, text)
        needs = [completed[index] for index in sorted(completed)]
        return {"error": None, "requirements": needs, "hasFacts": any(need["facts"] for need in needs)}

    async def scopes(*_):
        return (), "ALLOW"

    return {DATABASE_STEPS["call"]: call, DATABASE_STEPS["reserve"]: reserve, DATABASE_STEPS["documents"]: documents, DATABASE_STEPS["sources"]: lambda *_: [],
            DATABASE_STEPS["scopes"]: scopes}


def _ordered(requirements):
    pending, done = dict(enumerate(requirements)), set()
    while pending:
        index = next(index for index, item in pending.items() if set(item["dependsOn"]) <= done)
        done.add(index)
        yield index, pending.pop(index)


@lru_cache(maxsize=1)
def _criteria():
    return S.load_documents()


@lru_cache(maxsize=256)
def _parsed(key):
    raw = (S.REFERENCES / key).read_bytes()
    # 일부 참고 문서는 절 정보에 확인일을 적었습니다. broker의 문서 검사는 머리말의 확인일만 받으므로 그 줄을 빼고 읽습니다.
    head, mark, sections = raw.partition(b"\n## ")
    raw = head + mark + re.sub("(?m)^확인일: .*\n".encode(), b"", sections)
    return validate_document(raw, prefix="/".join(key.split("/")[:2]) + "/")


@lru_cache(maxsize=1)
def _titles():
    """두 구역(user·admin)의 문서 {경로: 제목}입니다. 채점하는 사용자는 두 구역의 권한이 모두 있습니다."""
    return {key: _parsed(key).title for area in ("user", "admin")
            for key in sorted(path.relative_to(S.REFERENCES).as_posix() for path in (S.REFERENCES / "00.rag" / area).glob("*.md"))}


def _sections(name, tool):
    """정답표가 가리킨 문서 절을 검색이 찾아 준 모양으로 돌려줍니다."""
    found = {}
    for entry in (_criteria() or {}).get(name, ()):
        if not entry.must or entry.object_key.startswith("00.rag/admin/") != (tool == "document.admin"):
            continue
        parsed = _parsed(entry.object_key)
        parent = next(parent for parent in parsed.parents if parent.section == entry.section)
        found[entry.object_key, entry.section] = {
            "bucket": "documents", "objectKey": entry.object_key, "revision": parsed.revision, "aclRevision": "1", "title": parsed.title,
            "section": parent.section, "lineFrom": parent.line_from, "lineTo": parent.line_to, "body": parent.body,
            "scope": {"toolId": tool, "resourceId": entry.object_key, "rowId": None, "fieldId": None, "requiredPermissions": ["READ"],
                      "contractDigest": "0" * 64},
            "children": [{"line_from": child.line_from, "line_to": child.line_to, "body": child.body} for child in parent.children],
            "documentTitles": document_titles(parent.body, _titles()),
            "reviewDocuments": [], "reviewScopes": []}
    return list(found.values())


# ---------------------------------------------------------------- 문항 하나

def run(question: X.Question, options: Options) -> Outcome:
    """문항 하나를 끝까지 돌립니다. 모델 응답이 없으면 그 요청문을 돌려주고 멈춥니다."""
    rules = registration(options.config)
    job = _job(question, rules)
    candidates, window, zone, reference = BROKER.references(job["request_fields"], rules, job["created_at"], lambda _kind, _value: ())
    refs = _references(question, candidates, window, _prior_snapshots(question, options))
    context = BROKER.context(refs, zone, reference)
    text = BROKER.analyze(question.text, rules, context.zone, context.reference_time)

    raw = options.responses.get((question.id, "classification"))
    if raw is None:
        examples = ()
        if rules.precedents is not None:
            vector = options.responses.get((question.id, "embedding"))
            if vector is None:
                return Outcome(question.id, "PENDING", request=Request(question.id, "embedding", {"items": [BROKER.mask(question.text)]}))
            examples = rules.precedents.nearest({"space": rules.precedents.space, "vectors": [vector]})
            if not examples:
                return Outcome(question.id, "FAILED", error="임베딩 응답: 벡터의 크기나 값이 잘못됐습니다")
        data = _fitted(text, context, rules, examples, options.profiles.get("classification"))
        return Outcome(question.id, "PENDING", request=Request(question.id, "classification", data))
    try:
        rows = BROKER.parse(raw, BROKER.reading(text, context, rules, ()))
    except ReadingError as error:
        return Outcome(question.id, "FAILED", error=f"분류 응답: {error}")
    graph = BROKER.graph(text, context, BROKER.settle(text, context, rows, rules), BROKER.choices(text, context), rules)
    planned, kind, review = BROKER.plan(graph, rules, refs, {}, {}, job["id"], {}), None, None
    if BROKER.asks_review(planned, question.text, rules, None):
        chosen = options.responses.get((question.id, REVIEW_STAGES[REVIEW_KIND_STAGE]))
        if chosen is None and not options.server_only:
            return Outcome(question.id, "PENDING", request=Request(question.id, REVIEW_STAGES[REVIEW_KIND_STAGE], BROKER.review_input(question.text)))
        review = chosen["what"] if chosen else None
    planned = BROKER.review(planned, question.text, rules, job["id"], None, review)
    if "codeReview" not in planned and BROKER.asks_kind(planned, question.text, rules.model_change, None):
        chosen = options.responses.get((question.id, CHANGE_STAGES[KIND_STAGE]))
        if chosen is None and not options.server_only:  # 모델 없이는 broker가 응답을 받지 못했을 때처럼 낱말만으로 정합니다
            return Outcome(question.id, "PENDING", request=Request(question.id, CHANGE_STAGES[KIND_STAGE], BROKER.kind_input(question.text)))
        kind = chosen["what"] if chosen else None
    if "codeReview" in planned:
        planned = BROKER.beside_changes(planned, lambda others: BROKER.changes(others, question.text, rules.model_change, job["id"]))
        if (opened := BROKER.review_opening(planned["codeReview"])) is None or len(planned["requirements"]) > len(planned["codeReview"]["needs"]):
            return Outcome(question.id, "FAILED", error="코드를 읽어 검토하는 요청입니다. 이 실행기에는 소스 저장소가 없습니다")
        return Outcome(question.id, "ANSWERED", BROKER.reviewed(None, opened, job["id"]).assistant_text)
    planned = BROKER.changes(planned, question.text, rules.model_change, job["id"], kind=kind)
    for item in planned["requirements"]:
        for values in item.get("inputs", ()):
            values.setdefault("refScopes", [])
            values.setdefault("refDocuments", [])

    calls: list[dict] = []
    world = _world(question)
    store = SimpleNamespace(access=SimpleNamespace(document_sources=lambda _owner: ()))
    with patch.multiple(execution, **_database_steps(question, world, job, calls, rules)):
        gathered = asyncio.run(BROKER.gather(store, job, rules, planned, question.text))
    intents = tuple(item["intent"] for item in planned["requirements"])
    seen = {"intents": intents, "calls": tuple(calls)}
    if gathered.get("restyled"):
        return Outcome(question.id, "ANSWERED", BROKER.restyled(job, gathered).assistant_text, **seen)

    change = BROKER.opening(planned["modelChange"], rules.model_change) if "modelChange" in planned else None
    if "modelChange" in planned and change is None:
        change = _changed(question, options, world, planned)
        if isinstance(change, Request) and options.server_only:
            return Outcome(question.id, "FAILED", error="모델이 읽어야 하는 변경 요청입니다. --server-only에서는 답을 만들지 못합니다", **seen)
        if isinstance(change, Request):
            return Outcome(question.id, "PENDING", request=change, **seen)
    gathered, change = BROKER.without_changes(gathered, planned, change)
    if change and not gathered["requirements"]:
        return Outcome(question.id, "ANSWERED", BROKER.combined(None, change).assistant_text, **seen)

    draft = BROKER.draft(job, gathered, rules, question.text)
    accepted, rejected = [], []
    if draft.evidence and BROKER.needs_writing(draft) and not options.server_only:
        profile = options.profiles.get("writing")
        count = BROKER.sent_count(draft, [profile], ModelInputError) if profile else None
        if BROKER.needs_writing(draft, count):  # 풀어 쓸 글이 한도에 들지 않으면 broker도 서버 문장으로 끝냅니다
            written = options.responses.get((question.id, "writing"))
            if written is None:
                return Outcome(question.id, "PENDING", request=Request(question.id, "writing", BROKER.writing_input(draft, count)), **seen)
            supported, sent = frozenset(), BROKER.sent_facts(draft, count)
            draft.sent = frozenset(fact.number for fact in sent)
            asked = BROKER.to_check(written, draft, sent) if options.check else []
            asked, pieces = BROKER.fitted_check(draft, asked, BROKER.cited_pieces(written, draft) if asked else [], [profile] if profile else [], ModelInputError)
            if asked:
                checked = options.responses.get((question.id, "check"))
                if checked is None:
                    return Outcome(question.id, "PENDING", request=Request(question.id, "check", BROKER.check_input(draft, asked, pieces)), **seen)
                supported = BROKER.supported(checked, asked)
            accepted, rejected = BROKER.accepted(written, draft, draft, supported)
    result = BROKER.result(gathered, draft, accepted)
    if change:
        result = BROKER.combined(result, change)
    answer = result.payload.get("answer") if result.payload else None
    snapshot = gathered | {"snapshot": {"answer": answer, "evidence": list(result.evidence), "dependencies": result.source_dependencies}} if answer else None
    return Outcome(question.id, "ANSWERED", result.assistant_text or "", rejected=tuple(rejected), snapshot=snapshot, **seen)


def _changed(question: X.Question, options: Options, world: World, planned: Mapping) -> dict | Request:
    """모델 변경 요청의 결과이거나, 아직 없는 모델 응답의 요청입니다. 변경안은 가짜 TC에만 만듭니다."""
    class Waiting(Exception):
        pass

    def reply(_document):
        stage, waiting = next((name, saved["input"]) for name, saved in store.stages.items() if saved["state"] == "PENDING")
        if (found := options.responses.get((question.id, CHANGE_STAGES[stage]))) is None:
            raise Waiting(Request(question.id, CHANGE_STAGES[stage], waiting))
        return found

    store = M.Store(_tc(world, planned["modelChange"]["model"]), reply, config=options.profiles.get("writing"))
    with pytest.MonkeyPatch.context() as patched:
        store.patch(patched)
        try:
            return asyncio.run(BROKER.propose(store, M.JOB, M.REGISTRATION, planned, {}, store.drive))
        except Waiting as waiting:
            return waiting.args[0]


def _tc(world: World, name: str | None) -> M.Tc:
    """가상 공장의 그 설비에 연결된 모델입니다. 조회 도구가 주지 않는 칸은 비워 둡니다."""
    if name is None:
        return M.Tc(rows=())
    known, rows = world.equipment(name), []
    for item in world.complete("tc.model.read", {"eqp": name})[1:]:
        for path, kind in (("row.secsMsgName", "secs-message"), ("row.socketMsgName", "socket-message"), ("row.mesMsgName", "mes-message")):
            rows += [M.Made(kind, item.values[path], {"description": None})] if item.values.get(path) else []
        rows += [M.Made("model-parameter", item.values["row.paramName"], {"value": item.values["row.paramValue"], "description": None})] if item.values.get("row.paramName") else []
    rows += [M.Made("workflow", item.values["identity.messageName"], {}, item.values["identity.workflowName"]) for item in world.complete("tc.model.flows", {"eqp": name})]
    comm = known["interface"]
    held = {row.key: row for row in rows if row.node in M.RULES.nodes[comm]}
    return M.Tc(comm, rows=held.values(), name=known["model"], known=(name,))


def _fitted(text, context, rules, examples, profile):
    """입력 한도에 맞을 때까지 먼 선례부터 덜어 냅니다."""
    for size in range(len(examples), -1, -1):
        data = BROKER.classification_input(BROKER.reading(text, context, rules, examples[:size]))
        if profile is None:
            return data
        try:
            profile.prepare(data)
        except ModelInputError:
            continue
        return data
    raise ValueError("분류 요청이 입력 한도를 넘습니다")


def _world(question: X.Question) -> World:
    """정답을 계산할 때와 같은 가상 공장입니다."""
    needs = tuple(need for need in X.parse_needs(question.needs) if need.intent not in X.FIXED_INTENTS | X.DOCUMENT_INTENTS)
    rules = (X.Rule() if question.kind == "fixed" else X._rule_of(need) for need in needs)  # 안내만 하는 문항은 세부 조건을 읽지 않습니다
    return X.build_world(question, needs, tuple(rules))


# ---------------------------------------------------------------- 파일

def load_responses(paths) -> dict[tuple[str, str], object]:
    found: dict[tuple[str, str], object] = {}
    for path in paths:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            stage = row.get("stage", "classification")
            if stage not in STAGES:
                raise ValueError(f"모르는 단계입니다: {stage}")
            content = row["content"]
            try:
                found[row["id"], stage] = json.loads(content) if isinstance(content, str) else content
            except json.JSONDecodeError:
                found[row["id"], stage] = content  # 형식이 깨진 응답은 broker가 거절하게 그대로 넘깁니다
    return found


def exported(request: Request, profiles: Mapping[str, ModelProfile]) -> dict:
    """프로필이 있으면 모델 서버에 그대로 보낼 본문을, 없으면 본문을 만들기 전 입력을 적습니다."""
    profile = profiles.get({"embedding": "query_embedding", "check": "writing", **dict.fromkeys([*CHANGE_STAGES.values(), *REVIEW_STAGES.values()], "writing")}.get(request.stage, request.stage))
    row = {"id": request.id, "stage": request.stage}
    if profile is None:
        return row | {"data": request.data}
    path, body, _ = profile.prepare(request.data)
    # 운영은 본문을 이름순으로 보내고(model_egress.py), 모델은 응답 스키마에 적힌 칸 순서대로 답을 씁니다.
    return row | {"path": path, "body": json.loads(canonical_json(body))}


def _guarded(question, options):
    """broker가 예외로 멈춘 문항도 실패로 적고 나머지 문항을 계속 돌립니다."""
    try:
        return run(question, options)
    except Exception as error:  # noqa: BLE001 - 어떤 예외든 그 문항의 실패로 보고합니다
        place = traceback.extract_tb(error.__traceback__)[-1]
        return Outcome(question.id, "FAILED", error=f"{type(error).__name__}: {error} ({Path(place.filename).name}:{place.lineno})")


def _write(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8", newline="\n")


def main(arguments: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--ids", default="")
    parser.add_argument("--responses", nargs="*", default=[])
    parser.add_argument("--profiles", type=Path)
    parser.add_argument("--config", type=Path, default=CONFIG, help="등록 설정 파일")
    parser.add_argument("--server-only", action="store_true")
    parser.add_argument("--no-check", action="store_true", help="버린 문서 문장을 다시 묻지 않습니다")
    given = parser.parse_args(arguments)
    questions = X.load_questions()
    names = given.ids.split(",") if given.ids else list(questions)
    if unknown := [name for name in names if name not in questions]:
        raise ValueError(f"모르는 문항입니다: {unknown[:5]}")
    profiles = {name: ModelProfile.model_validate(value) for name, value in
                (json.loads(given.profiles.read_text(encoding="utf-8")) if given.profiles else {}).items()}
    options = Options(load_responses(given.responses), profiles, given.server_only, given.config, not given.no_check)
    outcomes = [_guarded(questions[name], options) for name in names]
    given.out.mkdir(parents=True, exist_ok=True)
    _write(given.out / "requests.jsonl", [exported(outcome.request, profiles) for outcome in outcomes if outcome.request])
    _write(given.out / "answers.jsonl", [{"id": outcome.id, "answer": outcome.answer, "intents": outcome.intents, "calls": outcome.calls,
                                          "rejected": [row["reason"] for row in outcome.rejected]}
                                         for outcome in outcomes if outcome.status == "ANSWERED"])
    for outcome in outcomes:
        if outcome.status == "FAILED":
            print(f"{outcome.id}\t{outcome.error}")
    print(json.dumps(Counter(outcome.status + (f" {outcome.request.stage}" if outcome.request else "") for outcome in outcomes), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
