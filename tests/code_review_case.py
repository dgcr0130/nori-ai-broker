"""코드 검토 시험이 함께 쓰는 가짜 소스 저장소와 가짜 단계 원장입니다. 클래스와 파일은 모두 지어낸 것입니다."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from jsonschema import Draft202012Validator

import model_change_case as M
from conftest import TC_TOOLS
from nori_ai_broker import code_review, execution, runtime, scheduler
from nori_ai_broker.authorization import utc_text
from nori_ai_broker.code_review_source import Source
from nori_ai_broker.host import QueryResult, _response, _validate_query
from nori_ai_broker.wire import mask_text

REGISTRATION, RULES = M.REGISTRATION, M.REGISTRATION.code_review
READ, SEARCH = REGISTRATION.intents[RULES.intent].file_read.tool, REGISTRATION.intents[RULES.intent].tool
START = datetime(2026, 12, 28, 1, 0, tzinfo=UTC)
JOB = M.JOB | {"permission_codes": ["AI_CODE_READ"], "created_at": START, "expires_at": START + timedelta(seconds=180), "calls_used": 3}
COMMIT = "0123456789abcdef0123456789abcdef01234567"
REPOSITORY = "nori-tc-gateway"


class Code:
    """소스 저장소입니다. `files`는 {(저장소, 경로): 글}이고, 글 대신 {줄 번호: 줄}이면 그 줄만 압니다. 운영처럼 조각의 글은 가려서 줍니다.

    `closed`는 줄 번호들입니다. 그 줄이 든 조각은 글을 볼 승인이 없을 때처럼 글 없이 줍니다.
    """

    def __init__(self, files, *, refused=None, commit=COMMIT, closed=()):
        self.files = {key: dict(enumerate(text.removesuffix("\n").split("\n"), 1)) if isinstance(text, str) else dict(text) for key, text in files.items()}
        self.refused, self.commit, self.closed, self.calls = refused or {}, commit, closed, []

    def respond(self, tool, value):
        """(상태, 조각들, 빠진 것)입니다."""
        self.calls.append((tool, value))
        if status := self.refused.get(tool):
            return status, [], []
        status, rows, missing = self.read(value) if tool == READ else self.search(value)
        if any("startLine" in row and "snippet" not in row for row in rows):
            status, missing = "PARTIAL", [*missing, "publicProjection"]
        return status, [{"ref": f"f{index}", "values": row | {"commit": self.commit}} for index, row in enumerate(rows)], missing

    def pieces(self, key, first, last, size=1800):
        rows, held, start = [], [], None
        for number in [*(number for number in sorted(self.files[key]) if first <= number <= last), None]:
            if held and (number is None or number != start + len(held) or sum(map(len, held)) + len(held) + len(self.files[key][number]) > size):
                end = start + len(held) - 1
                rows.append({"path": key[1], "repository": key[0], "startLine": start, "endLine": end}
                            | ({} if any(start <= line <= end for line in self.closed) else {"snippet": mask_text("\n".join(held) + "\n")}))
                held = []
            if number is not None:
                start = number if not held else start
                held.append(self.files[key][number])
        return rows

    def read(self, target):
        name, _, lines = target.partition("#L")
        repository, _, path = name.rpartition(":")
        found = [key for key in self.files if (not repository or key[0] == repository) and (key[1] == path or key[1].endswith("/" + path))]
        found = [key for key in found if "/test/" not in key[1]] or found
        if len(found) > 1:
            return "PARTIAL", [{"path": key[1], "repository": key[0], "totalLines": max(self.files[key])} for key in found], ["ambiguousFile"]
        if not found:
            return "EMPTY", [], []
        total = max(self.files[found[0]])
        first, _, last = lines.partition("-L")
        first, last = (int(first), int(last or first)) if lines else (1, total)
        rows = [row | {"totalLines": total} for row in self.pieces(found[0], first, last)]
        missing = ["lineRange"] * (last > total) + ["itemLimit"] * (len(rows) > 100)
        return "PARTIAL" if missing or not rows else "SUCCESS", rows[:100], missing

    def search(self, symbol):
        owner, _, member = symbol.partition(".")
        word, declared, used = re.compile(rf"(?<!\w){re.escape(member or owner)}(?!\w)"), [], []
        for key, lines in self.files.items():
            source = Source(key[1], lines)
            if member and source.member(owner) is None:
                continue
            if (span := source.member(member or owner)) is not None:
                declared += self.pieces(key, *span)
            elif not member and (at := next((number for number in sorted(lines) if word.search(lines[number]) and "import" not in lines[number]), None)):
                used += self.pieces(key, at - 15, at + 25)
        rows = declared + [row for row in used if "/test/" not in row["path"]] or used
        return "PARTIAL" if len(rows) > 8 else "SUCCESS" if rows else "EMPTY", rows[:8], ["searchLimit"] * (len(rows) > 8)


class Store(M.Store):
    """단계 원장입니다. `reply(단계, 입력, 본문)`이 27B의 답이고, None이면 응답을 받지 못한 것입니다. 27B를 한 번 부를 때마다 `seconds`가 지납니다."""

    def __init__(self, code, reply=None, *, budget=30, seconds=20, config=None, job=JOB):
        super().__init__(config=config)
        self.code, self.answered, self.call_budget, self.seconds, self.job = code, reply or (lambda *_: {"checks": []}), budget, seconds, dict(job)
        self.now, self.bodies = START + timedelta(seconds=20), {}

    def patch(self, monkeypatch):
        super().patch(monkeypatch)

        async def current(*_):
            return dict(self.job) if self.live else None

        async def clock(_db):
            return self.now

        async def queue(_store, _job, _worker, _ownership, name, role, data):
            if name in self.stages:
                return self.stages[name]["input"] == data
            assert role == "writing" and name in scheduler.ANSWER_WAITS
            if self.job["calls_used"] >= self.call_budget:
                return False
            self.job["calls_used"] += 1
            self.stages[name] = {"state": "PENDING", "input": data, "result": None}
            return True

        async def configured(*_):
            return SimpleNamespace(profiles={"w": self.config}, systems={"TC": SimpleNamespace(routes={"writing": ["w"]}, call_budget=self.call_budget)})

        for module, name, function in ((execution, "_current", current), (scheduler, "current_time", clock), (scheduler, "queue_stage", queue), (runtime, "runtime", configured)):
            monkeypatch.setattr(module, name, function)

    async def extend_review(self, job):
        if not self.live:
            return None
        self.job["expires_at"] = self.job["created_at"] + timedelta(seconds=900)
        return dict(self.job)

    async def call(self, _store, job, _registration, requirement, position, request):
        assert job["expires_at"] == self.job["expires_at"], "저장된 기한과 다른 실행 신원입니다"
        name = f"{execution.CALL_PREFIX}{requirement['index']}/{position}"
        if name in self.stages:
            assert self.stages[name]["input"] == request
            return self.stages[name]["result"]
        tool, contract = request["tool"], TC_TOOLS[request["tool"]]
        resource = _validate_query(contract.input_schema, request["arguments"], request["targets"])
        status, items, missing = self.code.respond(tool, resource)
        if status in {"SUCCESS", "PARTIAL", "EMPTY"}:
            now = datetime.now(UTC)
            envelope = {"version": "1", "systemId": "TC", "jobId": str(job["id"]), "toolId": tool, "status": status, "errorCode": None, "warnings": [], "missingFields": missing,
                        "observedAt": utc_text(now), "retentionMeta": {"missingRanges": [], "unverifiedRanges": []}, "data": {"items": [item | {"text": "자료"} for item in items]}}
            result = _response((200, envelope), SimpleNamespace(system_id="TC", job_id=job["id"]), tool, contract, resource, now + timedelta(minutes=1)).stored()
        else:
            result = QueryResult(status).stored()
        self.stages[name] = {"state": "CONFIRMED", "input": request, "result": result}
        return result

    async def drive(self, _state, job, name, scopes, documents, sources, data):
        assert job["expires_at"] == self.job["expires_at"] and not documents and not sources and (scopes or name == scheduler.REVIEW_KIND_STAGE)
        if self.stages[name]["state"] != "PENDING":
            return
        assert len({json.dumps(scope, sort_keys=True) for scope in scopes}) <= 256
        _, body, _ = self.config.prepare(data)
        self.bodies[name] = body
        self.now += timedelta(seconds=self.seconds)
        output = self.answered(name, data["text"], body)
        if output is None:
            self.stages[name] |= {"state": "FAILED", "result": {"error": "LLM_UNAVAILABLE"}}
            return
        Draft202012Validator(body["response_format"]["json_schema"]["schema"]).validate(output)
        self.stages[name] |= {"state": "CONFIRMED", "result": {"structured": output}}

    @property
    def asked(self):
        """27B를 부른 검토 단계입니다."""
        return [name.removeprefix("code-review.") for name in self.bodies if name != scheduler.REVIEW_KIND_STAGE]


def plan(question, kind="review", *, planned=None, prior=None, job=JOB):
    """길잡이까지 정한 계획입니다."""
    return code_review.planned_review(planned or M.refused(question), question, REGISTRATION, job["id"], prior, kind)


def run(monkeypatch, planned, store):
    """검토의 결과입니다. 작업을 놓쳤으면 None입니다."""
    store.patch(monkeypatch)
    return asyncio.run(code_review.review(store, dict(store.job), REGISTRATION, planned, {}, store.drive))


def text_of(result, base=None):
    return code_review.combined(base, result, JOB["id"]).assistant_text


def finding(at, case="값이 비었을 때", result="처리가 멈춘다", wrong=True):
    return {"at": at, "case": case, "flow": f"{at}번 줄을 실행한다", "result": result, "wrong": wrong}


def verdict(name="DEFECT", way="먼저 검사한다", follow="차례로 실행된다"):
    return {"follow": follow, "stops": 0, "verdict": name, "way": way}
