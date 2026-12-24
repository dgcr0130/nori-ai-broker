"""가림 규칙(`mask_text`)이 비밀값은 가리고 식별자는 그대로 두는지 확인합니다. TC 백엔드가 같은 규칙을 옮겨 씁니다."""

import json
from random import Random
from time import perf_counter
from uuid import UUID

import pytest

from nori_ai_broker.wire import mask_text


MASK = "[마스킹]"
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


# 1. 식별자와 전화번호

@pytest.mark.parametrize("make", [
    lambda random: f"{random.getrandbits(128):032x}", lambda random: f"{random.getrandbits(160):040x}",
    lambda random: str(UUID(int=random.getrandbits(128), version=4)),
], ids=["추적 ID", "커밋", "UUID"])
def test_random_identifiers_are_never_changed(make) -> None:
    random = Random(20261224)
    assert [value for value in (make(random) for _ in range(100_000)) if mask_text(value) != value] == []


@pytest.mark.parametrize("identifier", [
    "a01012345678bcde", "01012345678abcdef0123456", "0" * 26 + "a01012345678" + "b" * 26,  # 16자, 24자, 64자
    "01012345-6780-1012-9345-678901012345", "a0101234-5678-4abc-8def-010123456789",
])
@pytest.mark.parametrize("text", ["{}", "추적 {}의 처리 흐름", "trace={}", "comm:gateway:{}", '{{"traceId":"{}"}}', "({}),", "/{}/"])
def test_whole_word_identifier_is_not_a_phone_number(identifier: str, text: str) -> None:
    assert mask_text(text.format(identifier)) == text.format(identifier)


@pytest.mark.parametrize("text", [
    "a01012345678bcd",  # 15자
    "a" + "0" * 26 + "a01012345678" + "b" * 26,  # 65자
    "A01012345678BCDEF", "a01012345678bcdeF", "A0101234-5678-4ABC-8DEF-010123456789",  # 대문자
    "xa01012345678bcdef", "a01012345678bcdefg", "_a01012345678bcdef", "a01012345678bcdef_", "ga0101234-5678-4abc-8def-010123456789",
])
def test_other_words_follow_the_phone_rule(text: str) -> None:
    assert MASK in mask_text(text)


@pytest.mark.parametrize(("text", "expected"), [
    ("tel01012345678", f"tel{MASK}"), ("전화01012345678입니다", f"전화{MASK}입니다"), ("010-1234-5678", MASK),
    ("+82 10-1234-5678", MASK), ("01012345678", MASK), (f"{TRACE} 010-1234-5678", f"{TRACE} {MASK}"),
    ("0101234567890123", "0101234567890123"),
])
def test_phone_numbers_are_masked_as_before(text: str, expected: str) -> None:
    assert mask_text(text) == expected


# 2. 비밀값과 이름

KEYS = ("api_key", "api-key", "apiKey", "password", "passwd", "secret", "token", "accessToken", "PASSWORD",
        "표시 이름", "이름", "성명", "displayName", "display_name")


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", ["x", "두 낱말, 쉼표;와 }", "O'Brien"])
@pytest.mark.parametrize("depth", [1, 2, 3])
def test_json_strings_are_masked_to_the_closing_quote(key: str, value: str, depth: int) -> None:
    """`depth`는 JSON을 문자열로 다시 담은 횟수입니다."""
    for separators in ((",", ":"), (", ", ": "), (" , ", " : ")):
        text = {"앞": "가", key: value, "뒤": "나"}
        for _ in range(depth):
            text = json.dumps(text, ensure_ascii=False, separators=separators)
        masked = mask_text(text)
        assert value not in masked and "낱말" not in masked and "Brien" not in masked
        assert "앞" in masked and "가" in masked and "뒤" in masked and "나" in masked and masked.count(MASK) == 1
        assert mask_text(masked) == masked


@pytest.mark.parametrize(("text", "expected"), [
    ('{"password":"x"}', f'{{"{MASK}"}}'), (r'{\"token\":\"x\"}', rf'{{\"{MASK}\"}}'), ("{'secret':'x'}", f"{{'{MASK}'}}"),
    ('{"token" : "x"}', f'{{"{MASK}"}}'), ('"password":"ab\\"cd","n":1', f'"{MASK}","n":1'),  # 값 안의 이스케이프된 따옴표
    ('{"password":"잘린 본문', f'{{"{MASK}'), ('"token":"잘린 줄\n다음 줄', f'"{MASK}\n다음 줄'),
    ('"password":\'x\'', f'"{MASK}\''), ('{"token":12345}', f'{{"{MASK}}}'),
    # 따옴표로 감싸지 않은 키는 전과 같습니다.
    ("password=x", MASK), ("token: x, 다음", f"{MASK}, 다음"), ('password="x"', f'{MASK}"'), ("이름: 홍길동 님", f"{MASK} 님"),
    ('이름="홍길동"', MASK), ('이름="""홍길동"""', MASK), ("Bearer abc.def", MASK), ("a@b.co.kr", MASK), ("SENTINEL_x1", MASK),
])
def test_secret_values_are_masked(text: str, expected: str) -> None:
    assert mask_text(text) == expected and mask_text(expected) == expected


@pytest.mark.parametrize("key", ["password", "이름"])
@pytest.mark.parametrize("text", ['{{"{}":""}}', '{{"{}" : "", "n":1}}', r'{{\"{}\":\"\"}}', "{{'{}':''}}", '"{}":""'])
def test_empty_values_have_nothing_to_mask(key: str, text: str) -> None:
    assert mask_text(text.format(key)) == text.format(key)


@pytest.mark.parametrize("text", [
    '{"max_tokens":512,"tokenizer":"qwen"}', '{"paramName":"RF_POWER"}', '"password", "token"', '{"secretary":"가"}', '메시지 이름을 "S1F1"로',
])
def test_similar_words_are_not_secrets(text: str) -> None:
    assert mask_text(text) == text


@pytest.mark.parametrize("unit", [
    " ", "\\", '"token":', '"token":"",', '"token":"a', 'token:\\"', '"이름":', '"이름":"",', "a1", "1", "01234567-", "010-1234-",
    f"{TRACE} ", "a" * 65 + " ", "표시 ",
])
@pytest.mark.parametrize("head", ["", '"token"', "token:", '"token":"', '"이름"', "이름:"])
def test_long_text_is_read_in_linear_time(unit: str, head: str) -> None:
    text = head + unit * (40_000 // len(unit))
    started = perf_counter()
    mask_text(text)
    # 되돌아가며 다시 읽으면 4만 자에서 수십 초가 걸립니다. 평소에는 0.1초 안에 끝납니다.
    assert perf_counter() - started < 2
