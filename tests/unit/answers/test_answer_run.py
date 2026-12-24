"""실행기가 요청문을 내보내고, 응답을 다시 넣으면 실제 broker 코드로 답까지 이어지는지 확인합니다."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "answers"))
import expected as X  # noqa: E402
import run as R  # noqa: E402
import score as S  # noqa: E402
from nori_ai_broker.understanding.precedents import DIMENSIONS  # noqa: E402

QUESTION = X.load_questions()["TC-0001"]
VECTOR = [1.0] + [0.0] * (DIMENSIONS - 1)
READING = {"needs": [{"request": QUESTION.text[:R.REQUEST_LENGTH], "intent": "connection", "subjects": ["EQP-C101"]}]}

# 모델이 답을 쓰는 단계는 풀어 쓸 글이 있는 문서 문항으로 봅니다.
GUIDE = X.load_questions()["TC-0427"]
GUIDE_READING = {"needs": [{"request": GUIDE.text[:R.REQUEST_LENGTH], "intent": "howTo", "subjects": []}]}
WRITTEN = "「권한 그룹」 행의 방패 「권한 관리」를 누릅니다."


def _run(responses, *, server_only, question=QUESTION, profiles=None, check=True):
    options = R.Options({(question.id, stage): value for stage, value in responses.items()}, profiles or {}, server_only, R.CONFIG, check)
    return R.run(question, options)


def _graded(answer, question=QUESTION):
    return S.score(X.expect(question), answer, S.load_documents(), S.today_of(question)).status


def test_missing_responses_are_exported_one_stage_at_a_time():
    given = {}
    for stage, value in (("embedding", VECTOR), ("classification", GUIDE_READING), ("writing", {"sentences": [{"text": WRITTEN, "facts": [2]}]})):
        outcome = _run(given, server_only=False, question=GUIDE)
        assert (outcome.status, outcome.request.stage) == ("PENDING", stage)
        given[stage] = value
    outcome = _run(given, server_only=False, question=GUIDE)
    assert outcome.status == "ANSWERED" and outcome.answer == f"{WRITTEN}[1]" and outcome.rejected == ()
    assert _graded(outcome.answer, GUIDE) == "PASS"


def test_a_dropped_document_sentence_is_asked_again():
    told = "「권한 그룹」 행에서 방패 「권한 관리」로 넘어갑니다."
    given = {"embedding": VECTOR, "classification": GUIDE_READING, "writing": {"sentences": [{"text": told, "facts": [2]}]}}
    outcome = _run(given, server_only=False, question=GUIDE)
    assert (outcome.status, outcome.request.stage, outcome.request.data["check"]) == ("PENDING", "check", True)
    assert [row["text"] for row in json.loads(outcome.request.data["text"])["sentences"]] == [told]
    kept = _run(given | {"check": {"verdicts": [{"id": 1, "supported": True}]}}, server_only=False, question=GUIDE)
    assert kept.answer == f"{told}[1]" and kept.rejected == ()
    dropped = _run(given | {"check": {"verdicts": [{"id": 1, "supported": False}]}}, server_only=False, question=GUIDE)
    assert told not in dropped.answer and len(dropped.rejected) == 1
    for reply in ({"verdicts": []}, "깨진 응답"):
        assert _run(given | {"check": reply}, server_only=False, question=GUIDE).answer == dropped.answer
    assert _run(given, server_only=False, question=GUIDE, check=False).answer == dropped.answer


def test_a_question_of_values_ends_without_a_writing_request():
    outcome = _run({"embedding": VECTOR, "classification": READING}, server_only=False)
    assert outcome.status == "ANSWERED" and _graded(outcome.answer) == "PASS"
    assert outcome.calls == ({"tool": "tc.eqp.getConnectionState", "arguments": {"eqp": "EQP-C101"}},)
    assert outcome.answer == _run({"classification": READING}, server_only=True).answer


def test_text_over_the_limit_ends_without_a_writing_request():
    class Small:
        def prepare(self, _data):
            raise R.ModelInputError("근거 입력 토큰 한도를 넘었습니다")

    given = {"embedding": VECTOR, "classification": GUIDE_READING}
    outcome = _run(given, server_only=False, question=GUIDE, profiles={"writing": Small()})
    assert outcome.status == "ANSWERED" and outcome.answer == _run(given, server_only=True, question=GUIDE).answer


def test_server_only_needs_no_writing_response():
    outcome = _run({"classification": READING}, server_only=True)
    assert outcome.status == "ANSWERED" and _graded(outcome.answer) == "PASS"


def test_missing_ranges_are_reported_with_the_call():
    question = X.load_questions()["TC-0227"]
    reading = {"needs": [{"request": question.text[:R.REQUEST_LENGTH], "intent": "communications", "subjects": ["EQP-L754"]}]}
    outcome = R.run(question, R.Options({(question.id, "classification"): reading}, {}, True, R.CONFIG, True))
    assert [call["missing"] for call in outcome.calls] == [(("2026-12-13T15:00:00Z", "2026-12-13T19:00:00Z"),)]


def test_broken_responses_are_failures():
    assert _run({"classification": {"needs": "없음"}}, server_only=True).status == "FAILED"
    assert _run({"embedding": [1.0]}, server_only=True).status == "FAILED"


def test_files_can_be_replayed_and_scored(tmp_path, capsys):
    responses = tmp_path / "responses.jsonl"
    responses.write_text(json.dumps({"id": QUESTION.id, "content": json.dumps(READING, ensure_ascii=False)}, ensure_ascii=False) + "\n", encoding="utf-8")
    out = tmp_path / "out"
    assert R.main(["--out", str(out), "--ids", f"{QUESTION.id},TC-0002", "--responses", str(responses), "--server-only"]) == 0
    answers = [json.loads(line) for line in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]
    requests = [json.loads(line) for line in (out / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["id"] for row in answers] == [QUESTION.id] and [(row["id"], row["stage"]) for row in requests] == [("TC-0002", "embedding")]
    capsys.readouterr()
    assert S.main([str(out / "answers.jsonl")]) == 0
    assert capsys.readouterr().out.startswith(f"{QUESTION.id}\tdata\tPASS")


def test_exported_bodies_are_in_the_order_the_model_server_gets(tmp_path):
    from nori_ai_broker.model_contract import canonical

    profile = {"transport": "vllm-openai", "endpoint": "test", "quality": "validated", "model": "test-model", "tokenizer": "test-tokenizer",
               "template": "test-template", "timeout_seconds": 5, "input_tokens": 60000, "output_tokens": 512, "context_tokens": 60512,
               "evidence_tokens": 60000, "template_token_overhead": 32, "prompt": "JSON 객체를 작성합니다.",
               "output_schema": {"type": "object", "properties": {"decision": {"type": "string"}}, "required": ["decision"], "additionalProperties": False}}
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({role: profile | {"role": role} for role in ("classification", "writing")}), encoding="utf-8")
    given = [{"id": GUIDE.id, "stage": "embedding", "content": VECTOR}]
    order = {"classification": ["intent", "request", "subjects"], "writing": ["facts", "text"], "check": ["id", "supported"]}
    written = {"sentences": [{"text": "「권한 그룹」 행에서 방패 「권한 관리」로 넘어갑니다.", "facts": [2]}]}
    replies = {"classification": GUIDE_READING, "writing": written, "check": None}
    for stage, listed in (("classification", "needs"), ("writing", "sentences"), ("check", "verdicts")):
        responses = tmp_path / "responses.jsonl"
        responses.write_text("".join(json.dumps(row) + "\n" for row in given), encoding="utf-8")
        assert R.main(["--out", str(tmp_path), "--ids", GUIDE.id, "--responses", str(responses), "--profiles", str(profiles)]) == 0
        row, = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
        assert row["stage"] == stage
        assert list(row["body"]["response_format"]["json_schema"]["schema"]["properties"][listed]["items"]["properties"]) == order[stage]
        assert json.dumps(row["body"], ensure_ascii=False, separators=(",", ":")).encode() == canonical(row["body"])
        given.append({"id": GUIDE.id, "stage": stage, "content": replies[stage]})


def test_unknown_questions_and_stages_are_refused(tmp_path):
    with pytest.raises(ValueError, match="모르는 문항"):
        R.main(["--out", str(tmp_path), "--ids", "TC-없음"])
    responses = tmp_path / "responses.jsonl"
    responses.write_text(json.dumps({"id": QUESTION.id, "stage": "other", "content": "{}"}), encoding="utf-8")
    with pytest.raises(ValueError, match="모르는 단계"):
        R.load_responses([responses])
