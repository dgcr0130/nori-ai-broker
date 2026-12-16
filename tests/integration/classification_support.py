import json

from nori_ai_broker.understanding.types import JsonValue


def verdict(payload: dict, **requested: tuple[str, ...]) -> dict[str, JsonValue]:
    """시험에 지정한 의도와 산출물에 해당하는 닫힌 판단을 반환합니다."""
    document = json.loads(payload["messages"][1]["content"])
    schema = payload["response_format"]["json_schema"]["schema"]["properties"]
    matched = {candidate["intent"] for candidate in document["candidates"].values()
               if candidate["intent"] in requested}
    candidates = {}
    for ref, candidate in document["candidates"].items():
        options = {option["value"] for option in candidate["options"]}
        if candidate["intent"] in requested and "KEEP" in options:
            choice = "KEEP"
        else:
            choice = next((intent for intent in requested if intent in options and intent not in matched), "NOT_REQUEST")
            if choice not in options:
                choice = "NONE"
            if choice in requested:
                matched.add(choice)
        candidates[ref] = {"b_choice": choice}
    coverage = {}
    for ref, item in document["uncovered"].items():
        options = {option["value"] for option in item["options"]}
        choice = next((intent for intent in requested if intent in options and intent not in matched), "NOT_REQUEST")
        coverage[ref] = {"b_choice": choice,
                         "c_outputs": [name for name in requested.get(choice, ()) if name in item["outputs"].get(choice, ())]}
    points = {}
    for ref, point in document["points"].items():
        choices = [option["value"] for option in point["options"]
                   if option["value"] != "NONE" and any(option["value"] in names for names in requested.values())]
        if not point["multiple"]:
            choices = choices[:1]
        points[ref] = {"b_choice": choices or ["NONE"]}
    assert candidates.keys() == schema["a_verdicts"]["properties"].keys()
    assert coverage.keys() == schema["b_coverage"]["properties"].keys()
    assert points.keys() == schema["c_points"]["properties"].keys()
    return {"a_verdicts": candidates, "b_coverage": coverage, "c_points": points, "d_extra": []}
