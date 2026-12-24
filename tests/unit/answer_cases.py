"""답 만들기 시험이 함께 쓰는 조회 결과입니다. 값과 이름은 모두 가짜입니다."""

from types import SimpleNamespace
from uuid import UUID

from nori_ai_broker.answers import accepted_sentences, answer_draft, build_result

JOB = {"id": UUID("00000000-0000-4000-8000-000000000001")}
SEEN = "2026-12-24T02:59:58Z"
DAY = ["2026-12-22T15:00:00Z", "2026-12-23T15:00:00Z"]
TOOL = "sample.read"
DIGEST = "a" * 64


def scope(row, path):
    return {"toolId": TOOL, "resourceId": "sample", "rowId": row, "fieldId": path,
            "requiredPermissions": ["READ"], "contractDigest": DIGEST}


def fact(label, values, kind="string", *, unit=None, complete=True, period=None, display=None, summary=False, **extra):
    """`values`는 {행: 값}입니다. 하나뿐인 건수는 정수를 그대로 줍니다."""
    if summary:
        found = [{"value": values, "row": "summary", "field": "total", "sourceValue": values, "observedAt": SEEN,
                  "scopes": [scope("summary", "total")]}]
    else:
        found = [{"value": value, "row": row, "field": label, "sourceValue": value, "observedAt": SEEN,
                  "scopes": [scope(row, label)]} for row, value in values.items()]
    return {"values": found, "unit": unit or kind, "kind": kind, "complete": complete, "read": complete, "source": TOOL,
            "target": None, "period": period, "label": label, "displayValues": display or {}, "completeScopes": [],
            **({"summary": True} if summary else {}), **extra}


def operand(facts, status="SUCCESS", *, target="EQP-A", period=None, role=None, **extra):
    for item in facts.values():
        item.update(target=target, period=period)
    return {"status": status, "target": target, "period": period, "facts": facts, "role": role, "scopes": [scope(None, None)],
            "warnings": [], "missingFields": [], "retention": None, **extra}


def need(*operands, requested=None, identifier="r1", error=None, **extra):
    names = requested or list(dict.fromkeys(name for item in operands for name in item["facts"]))
    for item in operands:
        if item["status"] in {"SUCCESS", "EMPTY"}:
            item.setdefault("absentOutputs", [name for name in names if name not in item["facts"]])
    facts = {name: value for item in operands for name, value in item["facts"].items()}
    return {"id": identifier, "intent": "sample", "inputs": list(operands), "facts": facts, "requested": names,
            "scopes": [entry for item in operands for entry in item["scopes"]], "error": error, "clarification": [],
            "operation": None, "comparison": None, **extra}


def registration(labels, *, document=False, aliases=None, mixed_rows=False):
    rule = SimpleNamespace(outputs={name: SimpleNamespace(description=label) for name, label in labels.items()},
                           target_type="device", document=document, mixed_rows=mixed_rows, companions=())
    return SimpleNamespace(timezone="Asia/Seoul", intents={"sample": rule}, aliases={"device": aliases or {}})


def gathered(*needs):
    return {"error": None, "requirements": list(needs), "hasFacts": any(item["facts"] for item in needs)}


def drafted(*needs, question="EQP-A 상태 알려 줘", **options):
    labels = {name: value["label"] for item in needs for name, value in item["facts"].items()} | options.pop("labels", {})
    results = gathered(*needs)
    return results, answer_draft(JOB, results, registration(labels, **options), question)


def guided(*needs, question="EQP-A 상태 알려 줘", **options):
    """앞 요구들의 값을 받아 쓰는 문서 질문입니다. 모델은 문서를 묻는 요구가 있을 때만 값을 함께 받습니다."""
    labels = {name: value["label"] for item in needs for name, value in item["facts"].items()} | options.pop("labels", {})
    rules = registration(labels, **options)
    rules.intents["guide"] = SimpleNamespace(outputs={}, target_type=None, document=True, mixed_rows=False, companions=())
    results = gathered(*needs, document("「배포」를 누른다.") | {"id": "00000000-0000-5000-8000-000000000009", "intent": "guide", "dependsOn": [item["id"] for item in needs]})
    return results, answer_draft(JOB, results, rules, question)


def answered(results, draft, *sentences, error=None):
    """`sentences`는 모델이 쓴 (문장, 사실 번호들)입니다. (결과, 버린 이유들)을 돌려줍니다."""
    raw = {"sentences": [{"text": text, "facts": list(numbers)} for text, numbers in sentences]}
    accepted, rejected = accepted_sentences(raw, draft, draft) if sentences else ([], [])
    return build_result(results, draft, accepted, writing_error=error), [item["reason"] for item in rejected]


def number(draft, *words):
    """글에 낱말이 모두 있는 사실의 번호입니다."""
    found = [item.number for item in draft.facts if all(word in item.text for word in words)]
    assert len(found) == 1, [item.text for item in draft.facts]
    return found[0]


def document(*bodies, title="운영 안내", section="연결 절차", error=None):
    records = [{"title": title, "section": section, "lineFrom": index, "lineTo": index, "body": body}
               for index, body in enumerate(bodies, 1)]
    reference = {"bucket": "docs", "objectKey": "guide.md", "revision": DIGEST, "aclRevision": "1"}
    item = {"values": [{"value": record["body"], "field": None, "record": record, "documents": [reference], "row": None,
                        "scopes": [scope(None, None)]} for record in records],
            "unit": "string", "kind": "string", "complete": True, "source": TOOL, "target": None, "period": None,
            "label": "문서", "displayValues": {}, "completeScopes": []}
    return need(operand({"answer": item} if bodies else {}, target=None), requested=["answer"], error=error,
                documents=[reference] if bodies else [])
