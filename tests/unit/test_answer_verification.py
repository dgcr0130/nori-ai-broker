import json
from uuid import uuid4

import pytest
from answer_cases import DAY, JOB, answered, drafted, fact, gathered, guided, need, number, operand, registration

from nori_ai_broker.answers import _evidence_id, answer_draft, guide_schema, writing_input
from nori_ai_broker.jobs import Outcome
from nori_ai_broker.wire import mask_text


def _counts(made=drafted):
    facts = {"failed": fact("실패 횟수", 11, "integer", unit="건", summary=True), "passed": fact("성공 횟수", 19, "integer", unit="건", summary=True)}
    return made(need(operand(facts)), question="EQP-A 실패 횟수와 성공 횟수 알려 줘")


@pytest.mark.parametrize(("text", "words"), [
    ("EQP-A의 실패 횟수는 11건입니다. 직전에 장치 전체가 중단되었습니다.", ["실패"]),
    ("EQP-A의 성공 횟수는 11건입니다.", ["실패"]),
    ("EQP-A의 실패 횟수는 11초입니다.", ["실패"]),
    ("EQP-A 설비의 성공 횟수는 19건입니다.", ["실패"]),
    ("EQP-A의 실패 횟수는 11건이고 성공 횟수는 19건입니다.", ["실패"]),
])
def test_sentence_rejects_unproved_content_even_if_citation_number_is_valid(text, words):
    results, draft = _counts()
    built, reasons = answered(results, draft, (text, [number(draft, *words)]))
    assert len(reasons) == 1 and text not in built.assistant_text
    # 버린 문장의 값은 서버 문장이 대신 답합니다.
    assert "실패 횟수는 11건입니다" in built.assistant_text and "성공 횟수는 19건입니다" in built.assistant_text
    assert built.result_status == "SUCCESS"


def _event(observation, minute, cause=None, **changed):
    record = {"observation": observation, "target": "EQP-A", "incident": "I-A", "time": f"2026-12-23T09:{minute}:00Z",
              "causeObservation": cause} | changed
    return {"record": record, "paths": {name: name for name in record}, "tool": "sample.read", "row": observation.lower(),
            "scopes": [{"toolId": "sample.read", "resourceId": "sample", "rowId": observation.lower(), "fieldId": name,
                        "requiredPermissions": ["READ"], "contractDigest": "a" * 64} for name in record]}


def _related(*events):
    results, draft = drafted(need(operand({"n": fact("관측", {"a": "ALARM"})}, eventRecords=list(events)), investigation=True,
                                  identifier="00000000-0000-5000-8000-000000000002"))
    return answered(results, draft)[0]


def test_event_order_and_explicit_cause_use_distinct_bound_observations():
    first, second = _event("FAULT-A", "00"), _event("FAULT-B", "10", "FAULT-A")
    built = _related(first, second)
    line = next(sentence for sentence in built.payload["answer"]["sentences"] if "원인입니다" in sentence["text"])
    assert line["text"] == ("EQP-A의 사건 I-A에서 FAULT-A(2026-12-23 18:00:00) 관측이 FAULT-B(2026-12-23 18:10:00) 관측의 원인입니다.")
    assert len(line["citations"]) == 2 and built.result_status == "SUCCESS"

    order = _related(first, _event("FAULT-B", "10"))
    assert "보다 먼저 발생했습니다" in order.assistant_text and "장애 원인은 확인할 수 없습니다" in order.assistant_text
    assert order.result_status == "PARTIAL"
    for changed in (_event("FAULT-B", "10"), _event("FAULT-B", "10", "FAULT-A", incident="I-B"),
                    _event("FAULT-B", "10", "FAULT-A", target="EQP-B"), _event("FAULT-B", "00", "FAULT-A")):
        assert "원인입니다" not in _related(first, changed).assistant_text


def test_field_and_document_values_are_normalized_against_selected_source():
    count = fact("횟수", {"row-a": 21}, "integer", unit="건")
    count["values"][0]["sourceValue"] = 20
    item = need(operand({"count": count}))
    assert answer_draft(JOB, gathered(item), registration({"count": "횟수"}), "").evidence == []
    count["values"][0]["sourceValue"] = 21
    saved, = answer_draft(JOB, gathered(item), registration({"count": "횟수"}), "").evidence
    assert saved["sourceType"] == "SYSTEM" and saved["body"] == "[횟수] 21"
    assert saved["evidenceId"] != _evidence_id(uuid4(), 1)
    for _ in range(100):
        identifier = _evidence_id(uuid4(), 1)
        assert mask_text(identifier) == identifier and len(identifier) == 32


def test_canonical_row_digest_is_only_preserved_in_its_approved_tool_and_field():
    row_id = "comm:tel01012345678:" + "a" * 64
    assert mask_text(row_id) != row_id
    instant = "2026-12-08T13:37:33.180591667Z"
    assert mask_text(instant) != instant
    citation = {"sourceType": "SYSTEM", "location": {"toolId": "notice.read", "ref": row_id,
                                                       "field": "observation", "observedAt": instant}}
    payload = {"answer": {"kind": "ANSWER", "text": "조회 자료를 확인했습니다.", "citations": [citation], "sentences": []}}
    scope = {"toolId": "notice.read", "resourceId": "allowed", "rowId": row_id, "fieldId": "observation",
             "requiredPermissions": ["READ"], "contractDigest": "a" * 64}
    assert Outcome("SUCCEEDED", "SUCCESS", payload=payload, source_dependencies={"hostScopes": [scope]})
    for unavailable in ([], [scope | {"fieldId": "unrelated"}], [scope | {"toolId": "unrelated"}]):
        with pytest.raises(ValueError):
            Outcome("SUCCEEDED", "SUCCESS", payload=payload, source_dependencies={"hostScopes": unavailable})


def test_latest_instant_uses_complete_time_window_and_retains_nanos_without_misreading_phone():
    earlier, later = "2026-12-23T13:37:31Z", "2026-12-23T13:37:33.180591667Z"

    def built(complete):
        times = fact("통신 시각", {"row-0": earlier, "row-1": later}, "instant", complete=complete, displaySelector="LATEST")
        return drafted(need(operand({"time": times}, "SUCCESS" if complete else "PARTIAL", period=DAY),
                            error=None if complete else "PARTIAL"))

    results, draft = built(True)
    latest, = draft.evidence
    assert later in latest["body"].replace("\u202f", "") and "전체 2건을 대조했습니다" in latest["body"]
    assert latest["location"]["ref"] == "row-1" and mask_text(latest["body"]) == latest["body"]
    assert "마지막 통신 시각은 2026-12-23 22:37:33입니다" in answered(results, draft)[0].assistant_text
    results, draft = built(False)
    text = answered(results, draft)[0].assistant_text
    assert "마지막 통신 시각은" not in text and "2026-12-23 22:37:31" in text and "2026-12-23 22:37:33" in text


def _profile(**changed):
    from nori_ai_broker.model_contract import ModelProfile

    return ModelProfile.model_validate({
        "transport": "vllm-openai", "role": "writing", "endpoint": "qwen", "quality": "validated", "model": "chat-model",
        "tokenizer": "test-tokenizer", "template": "test-template", "timeout_seconds": 5, "input_tokens": 8192,
        "output_tokens": 512, "context_tokens": 8704, "evidence_tokens": 7000, "template_token_overhead": 32,
        "prompt": "요청 내용에 맞는 JSON 객체를 작성합니다.",
        "output_schema": {"type": "object", "properties": {"decision": {"type": "string"}},
                          "required": ["decision"], "additionalProperties": False}} | changed)


def test_writing_request_is_greedy_so_the_same_facts_get_the_same_answer():
    _, draft = _counts(guided)
    _, body, _ = _profile().prepare(writing_input(draft))
    assert body["temperature"] == 0
    sentence = body["response_format"]["json_schema"]["schema"]["properties"]["sentences"]["items"]
    assert sentence["properties"]["facts"]["items"]["enum"] == list(range(1, 21))


def test_an_input_saved_before_the_model_wrote_only_documents_is_refused():
    """값과 로그까지 풀어 쓰게 하던 옛 입력에는 `guide`가 없습니다. 거절하면 작성 단계만 실패하고 서버 문장으로 답합니다."""
    from nori_ai_broker.answers import GUIDE_PROMPT
    from nori_ai_broker.model_contract import ModelInputError

    text = json.dumps({"question": "배포 방법", "groups": [{"about": "문서 안내 > 배포", "state": "확인함", "document": True,
                                                       "facts": [{"id": 1, "text": "「배포」를 누른다."}]}]}, ensure_ascii=False)
    saved = json.dumps(json.loads(text) | {"referenceTime": "2026-12-24 12:00:00"}, ensure_ascii=False)
    # 한도에 걸린 절을 `notSent`만 남겨 저장한 입력도 읽습니다.
    cut = json.loads(text)
    cut["groups"].append({"about": "문서 안내 > 확인", "state": "확인함", "document": True, "facts": [], "notSent": 3})
    wide = _profile(input_tokens=11_264, output_tokens=1024, context_tokens=12_288, evidence_tokens=10_300)
    for given in (text, json.dumps(cut, ensure_ascii=False)):
        _, body, _ = wide.prepare({"writing": True, "guide": True, "text": given})
        schema = body["response_format"]["json_schema"]["schema"]["properties"]["sentences"]
        assert body["messages"][0]["content"] == f"{wide.prompt}\n\n{GUIDE_PROMPT}"
        assert (schema["maxItems"], schema["items"]["properties"]["text"]["maxLength"]) == (8, 200)
    for refused in ({"writing": True, "text": saved}, {"writing": True, "text": text}, {"guide": True, "text": text},
                    {"writing": True, "guide": True, "check": True, "text": text}):
        with pytest.raises(ModelInputError):
            wide.prepare(refused)


def test_a_reply_of_eight_long_sentences_is_read():
    from nori_ai_broker.answers import _WRITING_OUTPUT

    reply = {"sentences": [{"text": "가" * 200, "facts": [1]}] * 8}
    assert _WRITING_OUTPUT.is_valid(reply) and not _WRITING_OUTPUT.is_valid({"sentences": reply["sentences"] * 2})


@pytest.mark.parametrize(("text", "size"), [
    ("", 0), ("a", 1), ("abc 1.\n", 5), ("한글 abc", 5), ("힣가", 2), ("가" * 110, 77), ("가" * 111, 78),
    ("ㄱ" * 10, 21), ("漢字" * 5, 21), ("‘따옴표’", 7), ("·…", 4), ("🐱" * 10, 28), ("é", 2),  # 근거를 재지 않은 글자는 바이트로 셉니다
])
def test_writing_input_counts_seven_tenths_of_letters_and_other_bytes(text, size):
    from nori_ai_broker.model_adapter import _writing_size

    assert _writing_size(text) == size


def test_writing_limits_use_that_count():
    from nori_ai_broker.answers import GUIDE_PROMPT
    from nori_ai_broker.model_adapter import _writing_size
    from nori_ai_broker.model_contract import ModelInputError

    data = writing_input(_counts(guided)[1])
    size, prompt = _writing_size(data["text"]), _writing_size(f"{_profile().prompt}\n\n{GUIDE_PROMPT}")
    assert size < len(data["text"].encode())
    whole = size + prompt + 32
    for changed in ({"evidence_tokens": size}, {"input_tokens": whole, "context_tokens": whole + 512, "evidence_tokens": size}):
        assert _profile(**changed).prepare(data)[2] == whole
    for changed in ({"evidence_tokens": size - 1}, {"input_tokens": whole - 1, "context_tokens": whole + 511, "evidence_tokens": size}):
        with pytest.raises(ModelInputError):
            _profile(**changed).prepare(data)


@pytest.mark.parametrize(("sent", "limit"), [((1,), 20), ((3, 20), 20), ((2, 21), 50), ((50,), 50), ((7, 51), 100), ((148, 3), 200), ((200,), 200), ((201,), 250), ((250,), 250),
                                             ((9, 251), 300)])
def test_the_schema_of_a_written_answer_is_one_of_a_few(sent, limit):
    """질문마다 다른 형식을 보내면 모델 서버가 형식마다 문법을 새로 만들어 메모리에 쌓습니다."""
    schema = guide_schema([{"facts": [{"id": number, "text": "가"}]} for number in sent])
    fields = schema["properties"]["sentences"]["items"]["properties"]
    assert fields["facts"]["items"]["enum"] == list(range(1, limit + 1)) and fields["text"]["maxLength"] == 200
    assert schema == guide_schema([{"facts": [{"id": max(sent), "text": "나"}]}])


def test_writing_reply_can_only_point_to_the_sent_facts():
    from jsonschema import Draft202012Validator

    from nori_ai_broker.model_adapter import _writing_groups
    from nori_ai_broker.model_contract import ModelInputError

    results, draft = _counts(guided)
    sent = _writing_groups(writing_input(draft)["text"])
    validator = Draft202012Validator(guide_schema(sent))
    sentence = {"text": "EQP-A의 실패 횟수는 11건입니다.", "facts": [1]}
    assert validator.is_valid({"sentences": [sentence]})
    for invalid in ({"sentences": []}, {"sentences": [sentence | {"facts": [21]}]}, {"sentences": [sentence | {"facts": []}]},
                    {"sentences": [sentence | {"extra": 1}]}, {"sentences": [sentence | {"text": "가" * 201}]},
                    {"sentences": [sentence] * 9}):
        assert not validator.is_valid(invalid)
    assert answered(results, draft, ("EQP-A의 실패 횟수는 11건입니다.", [9]))[1] == ["FACT_REFERENCE"]
    # 보내지 않은 4번은 형식에는 맞고 대조할 때 버립니다.
    assert validator.is_valid({"sentences": [sentence | {"facts": [4]}]}) and len(draft.facts) == 3
    assert answered(results, draft, ("EQP-A의 실패 횟수는 11건입니다.", [4]))[1] == ["FACT_REFERENCE"]
    for malformed in ("", "[]", '{"facts": []}', '{"question": "a", "groups": []}', '{"groups": [{"facts": [{"id": 1, "text": "a"}]}]}',
                      json.dumps({"question": "a", "groups": [{"facts": [{"id": 1, "text": "a"}, {"id": 1, "text": "b"}]}]})):
        with pytest.raises(ModelInputError):
            _writing_groups(malformed)


@pytest.mark.parametrize(("facts", "status", "text"), [
    (True, "PARTIAL", "일부 자료를 확인할 수 없습니다."),
    (False, "PARTIAL", "현재 확인된 관측만으로 요청하신 내용을 알 수 없습니다."),
])
def test_requested_output_missing_from_read_is_partial_not_retention(facts, status, text):
    # 읽은 자료에 요청 산출물이 없으면(값 없음·필드 차단) 확인 불가로 안내하고 보존 범위·자료 장애로 말하지 않습니다(운영 9dd17841).
    from nori_ai_broker.execution import public_outcome

    values = {"workflowName": {"kind": "string", "values": [{"value": "ALARM", "scopes": []}], "complete": True}} if facts else {}
    need = {"id": "00000000-0000-5000-8000-000000000001", "intent": "flows", "error": "PARTIAL", "clarification": [],
            "scopes": [], "facts": values, "inputs": [{"status": "SUCCESS", "facts": values, "scopes": [], "warnings": []}]}
    outcome = public_outcome({"error": None, "requirements": [need], "hasFacts": facts})
    assert (outcome.job_status, outcome.result_status, outcome.assistant_text) == (status, "PARTIAL", text)
