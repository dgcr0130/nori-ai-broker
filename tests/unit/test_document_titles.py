"""답에 나오는 내부 문서 경로를 화면의 근거 목록에서 찾을 수 있는 문서 제목으로 바꿉니다."""

import asyncio
import json

import pytest
from answer_cases import JOB, answered, document, drafted, fact, gathered, need, operand
from investigation_case import Host, answer, investigate, load
from test_answer_writing import guided_rules
from test_investigation_answers import advised

from nori_ai_broker.answers import (
    accepted_sentences, answer_draft, build_result, check_input, cited_pieces, restyled_result, sent_facts, sentences_to_check, writing_input,
)
from nori_ai_broker.knowledge.documents import document_titles, with_document_titles
from nori_ai_broker.knowledge.index import load_titles

LIVE, STATE, ADMIN = "00.rag/user/live-map-status.md", "00.rag/user/state-reference.md", "00.rag/admin/backup-and-recovery.md"
TITLES = {LIVE: "Live-Map 상태 보기", STATE: "상태 값 참조"}
NEED = "00000000-0000-5000-8000-000000000001"


# 경로와 제목의 짝

def test_only_visible_documents_written_in_the_body_are_paired() -> None:
    body = f"상태는 {LIVE}에서 보고, 복구는 {ADMIN}를, 정책은 03-alert-policy.md를 따른다."
    assert document_titles(body, TITLES) == {LIVE: TITLES[LIVE]}  # 볼 수 없는 문서와 등록되지 않은 문서는 제목이 없습니다
    assert document_titles(f"backup/{LIVE} {LIVE}2 {LIVE}.bak my-{LIVE}", TITLES) == {} == document_titles(body, {})
    assert document_titles(body, {LIVE: "담당 test@example.com"}) == {}


class Stored:
    """활성 색인 하나와 저장 문서의 제목을 가진 DB 대역입니다. 현재 판본과의 대조는 통합 시험이 봅니다."""

    def __init__(self, state: dict | None, titles: dict[tuple[str, str], str]) -> None:
        self.state, self.titles, self.rows, self.statements = state, titles, [], []

    async def execute(self, statement: str, args: tuple) -> "Stored":
        self.statements.append(statement)
        self.rows = [self.state] if "rag_state" in statement else [
            {"bucket": ref["bucket"], "objectKey": ref["objectKey"], "title": self.titles[ref["bucket"], ref["objectKey"]]} for ref in args[0].obj]
        return self

    async def fetchone(self) -> dict | None:
        return self.rows[0]

    async def fetchall(self) -> list[dict]:
        return self.rows


READ, ADMIN_READ = "AI_DOC_READ", "AI_ADMIN_DOC_READ"
AREAS = [{"bucket": bucket, "prefix": prefix, "permissions": permissions} for bucket, prefix, permissions in (
    ("tc", "00.rag/user/", [READ]), ("tc", "00.rag/admin/", [ADMIN_READ, READ]), ("old", "00.rag/user/", [ADMIN_READ]))]
SAVED = {("tc", LIVE): "Live-Map 상태 보기", ("tc", ADMIN): "백업·복구", ("old", LIVE): "예전 보기", ("tc", STATE): "상태 값 참조", ("tc", "etc/note.md"): "메모"}
INDEXED = [{"bucket": bucket, "objectKey": key} for bucket, key in SAVED if key != STATE]  # 상태 값 참조는 저장만 하고 게시하지 않았습니다


@pytest.mark.parametrize(("permissions", "titles"), [
    ({READ, ADMIN_READ}, {"tc": {LIVE: "Live-Map 상태 보기", ADMIN: "백업·복구"}, "old": {LIVE: "예전 보기"}}),
    ({READ}, {"tc": {LIVE: "Live-Map 상태 보기"}}),
    ({ADMIN_READ}, {"old": {LIVE: "예전 보기"}}),
    (set(), {}),
])
def test_titles_are_read_from_every_area_the_reader_may_see(permissions: set[str], titles: dict) -> None:
    stored = Stored({"policy": AREAS, "documents": INDEXED}, SAVED)
    assert asyncio.run(load_titles(stored, "tc", permissions)) == titles
    assert not any("parents" in statement for statement in stored.statements)


@pytest.mark.parametrize("state", [None, {"policy": AREAS, "documents": []}, {"policy": [], "documents": INDEXED}])
def test_no_index_or_no_area_has_no_titles(state: dict | None) -> None:
    assert asyncio.run(load_titles(Stored(state, SAVED), "tc", {READ, ADMIN_READ})) == {}


@pytest.mark.parametrize(("text", "shown"), [
    (f"{LIVE}에서 확인합니다.", "「Live-Map 상태 보기」 문서에서 확인합니다."),
    (f"확인 경로는 {LIVE}다.", "확인 경로는 「Live-Map 상태 보기」 문서다."),
    (f"{LIVE} 문서에서 확인합니다.", "「Live-Map 상태 보기」 문서에서 확인합니다."),
    ("보기(live-map-status.md)를 따릅니다.", "보기(「Live-Map 상태 보기」 문서)를 따릅니다."),
    ("live-map-status.md 문서를 봅니다.", "「Live-Map 상태 보기」 문서를 봅니다."),
    (f"상태는 {LIVE}, 값은 {STATE}와 state-reference.md.", "상태는 「Live-Map 상태 보기」 문서, 값은 「상태 값 참조」 문서와 「상태 값 참조」 문서."),
])
def test_a_path_is_shown_as_the_title(text: str, shown: str) -> None:
    assert with_document_titles(text, TITLES) == shown and with_document_titles(shown, TITLES) == shown
    assert with_document_titles(text, {}) == text


@pytest.mark.parametrize("text", [
    "정책은 03-alert-policy.md에 있습니다.", f"복구는 {ADMIN}를 따릅니다.", "my-live-map-status.md", "새live-map-status.md", "x/live-map-status.md2",
    "x/live-map-status.md", "live-map-status.md2", "live-map-status.md.bak", "live-map-status.md/a", "00.rag/admin/live-map-status.md",
])
def test_other_names_are_left_alone(text: str) -> None:
    assert with_document_titles(text, TITLES) == text


def test_a_file_name_of_two_documents_is_left_alone() -> None:
    titles = {"00.rag/user/guide.md": "사용 안내", "00.rag/admin/guide.md": "운영 안내"}
    assert with_document_titles("guide.md와 00.rag/admin/guide.md", titles) == "guide.md와 「운영 안내」 문서"


# 답 글

BODIES = (f"상태를 읽는 방법은 {LIVE}에서 확인한다.", f"「배포」를 누른다. 값의 뜻은 {STATE}를, 정책은 03-alert-policy.md를 따른다.")
SENTENCE = f"상태를 읽는 방법은 {LIVE}에서 확인합니다."
BARE = "상태를 읽는 방법은 live-map-status.md에서 확인합니다."  # 규칙은 버리지만 모델이 다시 확인해 줍니다


def found(titles: dict | None) -> dict:
    """본문에 다른 문서의 경로가 있는 문서 요구입니다. `titles`가 None이면 짝을 남기기 전에 저장한 검색 결과입니다."""
    item = document(*BODIES) | {"id": NEED}
    item["parents"] = [value["documents"][0] | value["record"] | ({} if titles is None else {"documentTitles": document_titles(value["record"]["body"], titles)})
                       for value in item["facts"]["answer"]["values"]]
    return item


def texts(built) -> list[str]:
    """답 글을 이루는 문장입니다. 문장·화면 조각·전체 글이 같은 글인지도 함께 봅니다."""
    sentences = [sentence["text"] for sentence in built.payload["answer"]["sentences"]]
    assert [block["content"] for block in built.payload["blocks"]] == sentences and built.payload["answer"]["text"] == built.assistant_text
    assert all(text in built.assistant_text for text in sentences)
    return sentences


def test_model_sentences_and_quotes_show_titles() -> None:
    results, draft = drafted(found(TITLES), document=True)
    built, reasons = answered(results, draft, (SENTENCE, [1]), ("「삭제」를 누릅니다.", [2]))
    assert reasons == ["QUOTE"] and texts(built) == [
        "상태를 읽는 방법은 「Live-Map 상태 보기」 문서에서 확인합니다.",
        "문서에는 ‘「배포」를 누른다. 값의 뜻은 「상태 값 참조」 문서를, 정책은 03-alert-policy.md를 따른다.’라고 적혀 있습니다."]
    assert built.assistant_text.endswith("[2]") and built.result_status == "SUCCESS"
    # 근거의 원문과 위치는 문서 그대로입니다.
    assert [item["maskedText"] for item in built.evidence] == list(BODIES)
    assert {item["location"]["objectKey"] for item in built.evidence} == {"guide.md"}


def test_a_file_name_kept_by_the_second_check_shows_the_title() -> None:
    results, draft = drafted(found(TITLES), document=True)
    accepted, rejected = accepted_sentences({"sentences": [{"text": BARE, "facts": [1]}]}, draft, draft, frozenset({(0, BARE)}))
    assert rejected == [] and [text for text, _ in accepted] == [BARE]
    assert texts(build_result(results, draft, accepted)) == ["상태를 읽는 방법은 「Live-Map 상태 보기」 문서에서 확인합니다."]


def test_a_search_saved_without_titles_keeps_the_paths() -> None:
    results, draft = drafted(found(None), document=True)
    built, _ = answered(results, draft, (SENTENCE, [1]))
    assert texts(built) == [SENTENCE] and built.result_status == "SUCCESS"
    assert texts(answered(results, draft)[0]) == [f"문서에는 ‘{body}’라고 적혀 있습니다." for body in BODIES]


def test_the_model_and_the_checks_see_the_original_paths() -> None:
    reply = {"sentences": [{"text": SENTENCE, "facts": [1]}, {"text": f"「배포」로 값을 {STATE}에 담아 둡니다.", "facts": [2]}]}
    seen = []
    for titles in (TITLES, None):
        _, draft = drafted(found(titles), document=True)
        asked = sentences_to_check(reply, draft, sent_facts(draft, None))
        assert [item.text for item in asked] == [reply["sentences"][1]["text"]]
        seen.append((writing_input(draft), check_input(draft, asked, cited_pieces(reply, draft)), accepted_sentences(reply, draft, draft)[1],
                     [text for text, _ in accepted_sentences(reply, draft, draft)[0]]))
    assert seen[0] == seen[1] and LIVE in json.loads(seen[0][0]["text"])["groups"][0]["facts"][0]["text"] and TITLES[LIVE] not in repr(seen)


def test_a_log_that_names_a_file_is_shown_as_it_was_recorded() -> None:
    log = f"cannot read {LIVE} after 3000ms"
    item = need(operand({"log": fact("실행 로그", {"r1": log})}), identifier="00000000-0000-5000-8000-000000000002")
    results = gathered(item, found(TITLES) | {"intent": "guide"})
    text = answered(results, answer_draft(JOB, results, guided_rules(), "로그와 상태 보는 방법"))[0].assistant_text
    assert log in text and "문서에는 ‘상태를 읽는 방법은 「Live-Map 상태 보기」 문서에서 확인한다.’" in text


def test_the_guide_beside_an_investigation_shows_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = load()
    line = f"POOL_EMPTY이면 {LIVE}에서 상태를 본다."
    item = advised(investigate(monkeypatch, Host(rules)), ("오류 표", line))
    before = answer(rules, item)[1]
    item["supplement"]["parents"][0]["documentTitles"] = document_titles(line, TITLES)
    built = answer(rules, item)[1]
    assert f"문서에는 ‘{line}’라고" in before.assistant_text and texts(built)
    assert built.assistant_text == before.assistant_text.replace(LIVE, "「Live-Map 상태 보기」 문서")
    assert [entry["maskedText"] for entry in built.evidence] == [entry["maskedText"] for entry in before.evidence]


def test_a_restyled_answer_keeps_the_titles() -> None:
    results, draft = drafted(found(TITLES), document=True)
    first, _ = answered(results, draft, (SENTENCE, [1]))
    saved = {"answer": first.payload["answer"], "evidence": [dict(item) for item in first.evidence], "dependencies": first.source_dependencies}
    again = restyled_result(JOB, gathered() | {"restyled": "LIST", "restyledSnapshot": saved, "restyledScopes": []})
    assert "「Live-Map 상태 보기」 문서에서" in again.assistant_text and ".md" not in again.assistant_text
