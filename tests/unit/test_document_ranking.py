"""질문에 맞는 절을 고르는 순서와, 한 라운드가 담는 근거의 크기를 봅니다."""

import json

import pytest
from investigation_case import Host, investigate, load, need_item

from nori_ai_broker.knowledge.search import rank_parents, search_round
from nori_ai_broker.knowledge.workflow import document_request, observation_request

NEAR, FAR = [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]


def chunk(section, body, vector, *, line=1, parent=None):
    return {"bucket": "documents", "objectKey": f"{section}.md", "revision": "r1", "aclRevision": 1, "title": "안내", "section": section,
            "parentBody": parent or body, "parentFrom": 1, "parentTo": 99, "parentChildren": [], "lineFrom": line, "lineTo": line,
            "input": f"안내 > {section}\n{body}", "vector": vector}


def filler(section, size, vector):
    """제목과 절 이름까지 더해 정확히 그 바이트인 절입니다."""
    return chunk(section, "가", vector, parent="x" * (size - len(("안내" + section).encode())))


def request(name="need", query="통신 복구", targets=(), **extra):
    return {"id": name, "query": query, "targets": list(targets), **extra}


def names(rows):
    return [row["section"] for row in rows]


def size(rows):
    return sum(len((row["title"] + row["section"] + row["parentBody"]).encode()) for row in rows)


SMALL = {"parents": 6, "bytes": 2688}


# 1. 순서

def test_meaning_leads_then_the_written_identifier_then_words():
    rows = [chunk("far", "전혀 다른 이야기", FAR), chunk("words", "통신 장애 복구", FAR), chunk("exact", "POOL_EMPTY", FAR),
            chunk("near", "끊어진 선을 다시 잇습니다", NEAR)]
    assert names(rank_parents(rows, "통신 장애 복구 POOL_EMPTY", NEAR)) == ["near", "exact", "words"]


def test_a_named_target_comes_before_an_equally_close_section():
    rows = [chunk("a", "응답 대기", NEAR), chunk("b", "대상은 ETC-01", NEAR), chunk("c", "응답 대기", FAR)]
    assert names(rank_parents(rows, "대기", NEAR, ["ETC-01"]))[0] == "b"
    # 이름의 일부만 같은 것은 그 이름이 아닙니다.
    rows[1] = chunk("b", "대상은 ETC-010", NEAR)
    assert names(rank_parents(rows, "대기", NEAR, ["ETC-01"]))[0] == "a"


def test_chunks_of_a_section_are_joined_with_the_best_of_each_score():
    whole = "선을 잇습니다 통신 복구"
    rows = [chunk("a-near", "선을 잇습니다", NEAR), chunk("both", "선을 잇습니다", NEAR, parent=whole),
            chunk("both", "통신 복구", FAR, line=2, parent=whole), chunk("other", "점심 안내", FAR)]
    found = rank_parents(rows, "통신 복구", NEAR)
    assert names(found) == ["both", "a-near"]
    assert found[0]["parentBody"] == whole and found[0].keys() >= rows[1].keys()


def test_a_single_section_is_found_by_words_or_meaning_and_not_otherwise():
    assert names(rank_parents([chunk("only", "통신 복구", FAR)], "통신 복구", NEAR)) == ["only"]
    assert names(rank_parents([chunk("only", "점심", NEAR)], "통신 복구", NEAR)) == ["only"]
    assert rank_parents([chunk("only", "점심", FAR)], "통신 복구", NEAR) == []
    assert rank_parents([], "통신 복구", NEAR) == []


def test_without_a_vector_only_words_and_identifiers_count():
    rows = [chunk("a", "점심", NEAR), chunk("b", "통신", NEAR), chunk("c", "통신 복구", FAR), chunk("d", "E_77", FAR)]
    assert names(rank_parents(rows, "통신 복구 E_77", None)) == ["d", "c", "b"]


def test_equal_scores_keep_the_document_order_and_rounding_noise_does_not_rank():
    vector = [((number * 37) % 101) / 101 + .01 for number in range(1024)]
    rows = [chunk(f"s{number:02d}", "통신" if number == 41 else "점심", list(vector)) for number in reversed(range(60))]
    assert names(rank_parents(rows, "통신", vector, parent_limit=4)) == ["s41", "s00", "s01", "s02"]


# 2. 한 라운드의 크기

def test_a_round_holds_thirty_six_sections_and_twenty_one_thousand_bytes():
    small, = search_round([(request(), NEAR, [filler(f"s{number:02d}", 100, NEAR) for number in range(42)], {})])
    assert names(small["parents"]) == [f"s{number:02d}" for number in range(36)]
    exact, = search_round([(request(), NEAR, [filler(f"s{number:02d}", 1000, NEAR) for number in range(36)], {})])
    assert len(exact["parents"]) == 21 and size(exact["parents"]) == 21_000


def test_a_section_that_does_not_fit_gives_way_to_the_next():
    rows = [filler("a", 12000, NEAR), filler("b", 10000, NEAR), filler("c", 8900, NEAR), filler("d", 200, NEAR), filler("e", 100, NEAR)]
    found, = search_round([(request(), NEAR, rows, {})])
    assert names(found["parents"]) == ["a", "c", "e"] and size(found["parents"]) == 21_000


def test_requirements_take_turns():
    other = [0.0, 1.0, 0.0]
    rows = [filler(f"a{number:02d}", 2100, NEAR) for number in range(12)] + [filler(f"b{number:02d}", 2100, other) for number in range(12)]
    first, second = search_round([(request("one"), NEAR, rows, {}), (request("two"), other, rows, {})])
    assert names(first["parents"]) == [f"a{number:02d}" for number in range(5)]
    assert names(second["parents"]) == [f"b{number:02d}" for number in range(5)]


# 3. 조사에 딸린 문서

def test_documents_beside_an_investigation_stay_small():
    many, = search_round([(request(evidenceLimit=SMALL), NEAR, [filler(f"s{number:02d}", 100, NEAR) for number in range(12)], {})])
    assert len(many["parents"]) == 6
    large, = search_round([(request(evidenceLimit=SMALL), NEAR, [filler(f"s{number:02d}", 896, NEAR) for number in range(12)], {})])
    assert len(large["parents"]) == 3 and size(large["parents"]) == 2688


@pytest.mark.parametrize("first", [True, False])
def test_the_small_size_holds_beside_a_document_requirement(first):
    # 두 요구가 같은 절을 찾습니다. 문서 요구가 고른 절도 조사에는 한도만큼만 붙습니다.
    rows = [filler(f"s{number:02d}", 580, NEAR) for number in range(36)]
    queries = [(request("probe", evidenceLimit=SMALL), NEAR, rows, {}), (request("guide"), NEAR, rows, {})]
    found = {row["id"]: row["parents"] for row in search_round(queries if first else queries[::-1])}
    assert len(found["guide"]) == 36 and size(found["guide"]) == 20_880
    assert names(found["probe"]) == ["s00", "s01", "s02", "s03"]


def test_investigations_in_one_round_share_the_small_size():
    other = [0.0, 1.0, 0.0]
    rows = [filler(f"a{number:02d}", 600, NEAR) for number in range(6)] + [filler(f"b{number:02d}", 600, other) for number in range(6)]
    one, two = search_round([(request("one", evidenceLimit=SMALL), NEAR, rows, {}), (request("two", evidenceLimit=SMALL), other, rows, {})])
    assert names(one["parents"]) == ["a00", "a01"] and names(two["parents"]) == ["b00", "b01"]


def test_the_request_of_an_investigation_carries_the_small_size(monkeypatch):
    rules = load()
    need, item = investigate(monkeypatch, Host(rules)), need_item(rules) | {"optionalDocument": "document.user"}
    made = observation_request(item, rules.intents["probe"], need)
    assert made["evidenceLimit"] == SMALL
    # 저장한 라운드 입력과 다시 만든 요청을 비교하므로 언제 만들어도 같아야 합니다.
    assert json.loads(json.dumps(made)) == observation_request(item, rules.intents["probe"], need)


@pytest.mark.parametrize(("body", "found"), [
    ("POOL_EMPTY 통신 장애가 나면 연결 풀의 크기를 봅니다", True),
    ("HELLO 통신 장애 안내", False), ("통신 장애 안내", False), ("POOL_EMPTY_2 통신 장애 안내", False),
])
def test_a_document_that_names_one_found_problem_is_enough(monkeypatch, body, found):
    # 오류 코드, 예외, 오류 내용, 메시지 이름을 모두 담은 문서는 없습니다.
    rules = load()
    need, item = investigate(monkeypatch, Host(rules)), need_item(rules) | {"optionalDocument": "document.user"}
    made = observation_request(item, rules.intents["probe"], need)
    assert made["problems"] == ["POOL_EMPTY", "IllegalStateException", "응답이 없습니다"]
    result, = search_round([(made, NEAR, [chunk("guide", body, NEAR)], {})])
    assert result["sufficient"] is found
    # 문서로 묻는 요구는 부른 이름을 모두 담아야 합니다.
    asked = {key: value for key, value in made.items() if key != "problems"}
    result, = search_round([(asked, NEAR, [chunk("guide", body, NEAR)], {})])
    assert not result["sufficient"]


# 조회 대상의 이름

@pytest.mark.parametrize(("query", "subjects", "body", "found"), [
    ("etc-01 통신 복구", ["ETC-01"], "통신 복구 절차", True),
    ("etc-01 통신 복구", [], "통신 복구 절차", False),  # 이름을 모르면 지금처럼 문서에서 찾습니다
    ("etc-01 통신 복구", ["ETC-01"], "점심 안내", False),  # 이름을 빼도 물은 말은 문서에 있어야 합니다
    ("etc-01 pool_empty 통신 복구", ["ETC-01"], "통신 복구 절차", False),  # 오류 코드
    ("etc-01 pool_empty 통신 복구", ["ETC-01"], "POOL_EMPTY 통신 복구 절차", True),
    ("etc-01 s6f11 통신 복구", ["ETC-01"], "S1F1 통신 복구 절차", False),  # 메시지 이름
    ("etc-01 /api/line-groups 통신 복구", ["ETC-01"], "통신 복구 절차", False),  # API 경로
    ("etc-01 dlq_read 통신 복구", ["ETC-01"], "통신 복구 절차", False),  # 권한 코드
    ("etc-010 통신 복구", ["ETC-01"], "통신 복구 절차", False),  # 이름의 일부만 같습니다
])
def test_the_name_of_the_asked_target_is_not_looked_for_in_documents(query, subjects, body, found):
    asked = request(query=query, targets=["ETC-01"] if "etc-01 " in query else (), subjects=subjects)
    result, = search_round([(asked, NEAR, [chunk("절", body, NEAR)], {})])
    assert result["sufficient"] is found


def test_a_name_in_the_title_or_section_counts_as_found():
    row = chunk("POOL_EMPTY 대응", "통신 복구 절차", NEAR)
    result, = search_round([(request(query="pool_empty 통신 복구"), NEAR, [row], {})])
    # 판정에만 쓰고 답에 쓰는 본문은 그대로입니다.
    assert result["sufficient"] and [item["parentBody"] for item in result["parents"]] == ["통신 복구 절차"]
    result, = search_round([(request(query="pool_empty 통신 복구"), NEAR, [row | {"section": "대응", "title": "POOL_EMPTY 안내"}], {})])
    assert result["sufficient"]


def test_found_problems_and_review_hints_are_judged_as_before():
    row = chunk("절", "통신 복구 절차", NEAR)
    problem, = search_round([(request(query="etc-01 통신 복구", subjects=["ETC-01"], problems=["POOL_EMPTY"]), NEAR, [row], {})])
    assert not problem["sufficient"]
    # 검수가 남긴 낱말로 다시 볼 때는 부른 대상도 문서에 있어야 합니다.
    hinted = {"query": "없는말", "targets": ["ETC-01"], "subjects": ["ETC-01"], "reviewHints": {"words": ["통신"], "locations": []}}
    result, = search_round([(request(**hinted), NEAR, [row], {})])
    assert not result["sufficient"]


@pytest.mark.parametrize(("called", "kept"), [(["B-1", "B-2"], {"subjects": ["B-1"]}), (["B-2"], {}), ([], {}), (None, {})])
def test_a_document_request_carries_only_the_names_in_its_query(called, kept):
    rules, question = load(), "B-1 통신 장애 복구 방법을 알려 주세요"
    item = need_item(rules) | {"optionalDocument": "document.user", "span": {"start": 0, "end": len(question)}}
    before = document_request(item, rules.intents["probe"], {}, question)
    made = document_request(item if called is None else item | {"subjects": called}, rules.intents["probe"], {}, question)
    # 이름이 없으면 전에 저장한 라운드 입력과 같은 모양이라 이어서 돌 수 있습니다.
    assert made == before | kept and "subjects" not in before


# 4. 승인된 절

def test_an_approved_section_comes_first_and_settles_the_search():
    rows = [chunk("near", "선을 잇습니다", NEAR), chunk("approved", "점심", FAR, line=1), chunk("approved", "선을 잇습니다", NEAR, line=2),
            *(chunk(f"s{number:02d}", "선을 잇습니다", NEAR) for number in range(38))]
    place = {name: rows[1][name] for name in ("bucket", "objectKey", "revision", "section", "lineFrom", "lineTo")}
    plain, = search_round([(request(query="ZXQ_1 확인"), NEAR, rows, {})])
    hinted, = search_round([(request(query="ZXQ_1 확인", reviewHints={"words": [], "locations": [place]}), NEAR, rows, {})])
    assert not plain["sufficient"] and hinted["sufficient"]
    assert names(hinted["parents"])[0] == "approved" and names(hinted["parents"]).count("approved") == 1
    assert len(hinted["parents"]) == 36


def test_a_vector_of_another_space_is_a_failure_not_an_empty_result():
    bad, good = search_round([(request("bad"), [1.0, 0.0], [chunk("a", "통신 복구", NEAR)], {}),
                              (request("good"), NEAR, [chunk("a", "통신 복구", NEAR)], {})])
    assert bad["failed"] and bad["parents"] == [] and not good["failed"] and names(good["parents"]) == ["a"]
