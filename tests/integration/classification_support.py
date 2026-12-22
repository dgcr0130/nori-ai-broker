import json

from nori_ai_broker.understanding.types import SPECIAL_INTENTS, JsonValue


def classification_question(payload: dict) -> str:
    return json.loads(payload["messages"][1]["content"])["question"]


def needs(payload: dict, *rows: tuple[str, str, tuple[str, ...]] | tuple[str, str, tuple[str, ...], tuple[str, ...]]
          ) -> dict[str, JsonValue]:
    """(원문 구절, 의도, 대상[, 기간 이름])을 순서대로 적은 분류 응답입니다."""
    fields = payload["response_format"]["json_schema"]["schema"]["properties"]["needs"]["items"]["properties"]
    question = classification_question(payload)
    result: list[JsonValue] = []
    for phrase, intent, subjects, *times in rows:
        assert phrase in question
        item: dict[str, JsonValue] = {"request": phrase[:fields["request"]["maxLength"]], "intent": intent, "subjects": list(subjects)}
        if "times" in fields:
            item["times"] = list(times[0]) if times else []
        if "calc" in fields:
            item["calc"] = "없음"
        result.append(item)
    return {"needs": result}


def verdict(payload: dict, **requested: tuple[str, ...]) -> dict[str, JsonValue]:
    """시험에 지정한 의도를 요청 순서대로 적은 분류 응답입니다.

    대상은 송신 스키마(`response_format.json_schema.schema`)의 후보를 모두 씁니다. 산출물은 서버가 원문에서 정하므로
    지정한 이름은 응답에 넣지 않고 시험을 읽는 사람을 위한 표시로만 둡니다.
    """
    fields = payload["response_format"]["json_schema"]["schema"]["properties"]["needs"]["items"]["properties"]
    subjects = tuple(fields["subjects"]["items"].get("enum", [])[:fields["subjects"]["maxItems"]])
    times = tuple(name for name in fields["times"]["items"]["enum"] if name != "앞결과") if "times" in fields else ()
    documents = {"explain", "howTo", "adminHowTo"}
    return needs(payload, *(
        (classification_question(payload), intent, () if intent in SPECIAL_INTENTS or intent in documents else subjects, times)
        for intent in requested
    ))
