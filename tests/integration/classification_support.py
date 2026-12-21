import re

from nori_ai_broker.understanding.types import JsonValue

# 항목표의 후보 줄 `- <S 번호> 「<원문>」[ (<번호>·…와 겹침)]: 후보 <의도>[(<뜻>)].[ 참고: …] 선택지: …`입니다.
_CANDIDATE_LINE = re.compile(
    r"^- (S\d+) 「.*?」(?: \([^()\n]*와 겹침\))?: 후보 ([A-Za-z0-9_.-]+?)(?:\(|\.(?: 참고: | 선택지: ))",
    re.MULTILINE | re.DOTALL,
)


# 질문은 항목표의 첫 구획에 원문 그대로 들어갑니다.
_QUESTION = re.compile(r"\A질문: «(.*?)»\n\n", re.DOTALL)


def classification_question(payload: dict) -> str:
    text = payload["messages"][1]["content"]
    match = _QUESTION.match(text)
    assert match is not None, "분류 항목표에 질문이 없습니다"
    return match[1]


def verdict(payload: dict, **requested: tuple[str, ...]) -> dict[str, JsonValue]:
    """시험에 지정한 의도와 산출물에 해당하는 닫힌 판단을 반환합니다.

    선택지는 송신 스키마(`response_format.json_schema.schema`)에서 고릅니다. 스키마에 없는 후보의 의도는
    메시지 본문(`messages[1].content`) 항목표의 후보 줄에서 읽습니다.
    """
    intents = {ref: intent for ref, intent in _CANDIDATE_LINE.findall(payload["messages"][1]["content"])}
    schema = payload["response_format"]["json_schema"]["schema"]["properties"]
    judgements = schema["a_verdicts"]["properties"]
    missing = judgements.keys() - intents.keys()
    assert not missing, f"항목표에서 후보 의도를 읽지 못했습니다: {sorted(missing)}"
    matched = {intents[ref] for ref in judgements if intents[ref] in requested}
    candidates = {}
    for ref, item in judgements.items():
        options = item["properties"]["b_choice"]["enum"]
        if intents[ref] in requested and "KEEP" in options:
            choice = "KEEP"
        else:
            choice = next((intent for intent in requested if intent in options and intent not in matched), "NOT_REQUEST")
            if choice not in options:
                choice = "NONE"
            if choice in requested:
                matched.add(choice)
        candidates[ref] = {"b_choice": choice}
    coverage = {}
    for ref, item in schema["b_coverage"]["properties"].items():
        options = item["properties"]["b_choice"]["enum"]
        choice = next((intent for intent in requested if intent in options and intent not in matched), "NOT_REQUEST")
        if choice not in options:
            choice = "NONE"
        outputs = item["properties"]["c_outputs"].get("items", {}).get("enum", [])
        coverage[ref] = {"b_choice": choice, "c_outputs": [name for name in requested.get(choice, ()) if name in outputs]}
    points = {}
    for ref, item in schema["c_points"]["properties"].items():
        choice_schema = item["properties"]["b_choice"]
        choices = [value for value in choice_schema["items"]["enum"]
                   if value != "NONE" and any(value in names for names in requested.values())]
        points[ref] = {"b_choice": choices[:choice_schema["maxItems"]] or ["NONE"]}
    return {"a_verdicts": candidates, "b_coverage": coverage, "c_points": points, "d_extra": []}
