"""대상 유형의 별칭, 기본 대상, 종류가 섞인 행의 등록 형식을 확인합니다."""

import json
from datetime import UTC, datetime

import pytest
import yaml
from conftest import CONFIG_ROOT, TC_TOOLS
from wide import SUMMARY, failures, load, raw

from nori_ai_broker.references import resolve_references
from nori_ai_broker.registration import HostRegistration, _workflow
from nori_ai_broker.understanding.reading import instructions


def test_new_keys_are_optional() -> None:
    value = yaml.safe_load((CONFIG_ROOT / "tc.yaml").read_text("utf-8"))
    for identifier in value["identifiers"].values():
        identifier.pop("aliases", None)
    for intent in value["intents"].values():
        for key in ("defaultTarget", "mixedRows", "defaultMinutes", "summary", "returns"):
            intent.pop(key, None)
    registration = _workflow(json.dumps(value, ensure_ascii=False).encode(), HostRegistration("", "", "", "", "", 8, "", TC_TOOLS))[0]
    assert not any(registration.aliases.values())
    assert all(rule.default_target is None and not rule.mixed_rows and rule.default_minutes is None and not rule.summary
               and rule.returns is None for rule in registration.intents.values())


def test_registered_values_are_read() -> None:
    registration = load(raw())
    assert set(registration.aliases) == {"SERVICE", "LINE"}
    assert registration.aliases["SERVICE"]["tc-gateway"] == ("게이트웨이", "gateway", "TC Gateway")
    assert registration.intents["errors"].default_target == "tc-business"
    assert registration.intents["model"].mixed_rows and not registration.intents["connection"].mixed_rows


@pytest.mark.parametrize("aliases", [
    [],
    {"gateway": ["게이트웨이"]},  # 정식 값이 reference에 맞지 않습니다
    {"tc-gateway": "게이트웨이"},
    {"tc-gateway": [""]},
    {"tc-gateway": [" "]},
    {"tc-gateway": [1]},
    {"tc-gateway": ["가" * 501]},
    {"tc-gateway": ["게이트웨이", "게이트웨이"]},
    {"tc-gateway": ["gateway", "Gateway"]},
    {"tc-gateway": ["서버"], "tc-business": ["서버"]},
    {"tc-gateway": ["tc-business"], "tc-business": []},  # 다른 정식 값을 표현으로 쓸 수 없습니다
    {"tc-gateway": [], "TC-Gateway": []},
    {"tc-gateway": [f"관문{index}" for index in range(17)]},
])
def test_wrong_aliases_are_rejected(aliases: object) -> None:
    value = raw()
    value["identifiers"]["SERVICE"]["aliases"] = aliases
    with pytest.raises(ValueError):
        load(value)


def test_alias_limits_are_inclusive() -> None:
    value = raw()
    names = {f"LINE-A{index}": [f"{index}동 {part}구역" for part in range(16)] for index in range(64)}
    value["identifiers"]["LINE"]["aliases"] = names
    assert len(load(value).aliases["LINE"]) == 64
    names["LINE-B"] = []
    with pytest.raises(ValueError):
        load(value)


@pytest.mark.parametrize(("intent", "default"), [
    ("errors", "tc-unknown"), ("errors", ""), ("errors", None), ("errors", 1), ("overview", "3번 라인"),
])
def test_wrong_default_target_is_rejected(intent: str, default: object) -> None:
    value = raw()
    value["intents"][intent]["defaultTarget"] = default
    with pytest.raises(ValueError):
        load(value)


def test_default_target_needs_a_target_type() -> None:
    value = raw()
    value["intents"]["errors"]["targetType"] = None
    with pytest.raises(ValueError):
        load(value)


def test_default_target_uses_the_registered_name() -> None:
    value = raw()
    value["intents"]["errors"]["defaultTarget"] = "TC-Gateway"
    assert load(value).intents["errors"].default_target == "tc-gateway"


@pytest.mark.parametrize("mixed", [None, 1, "true"])
def test_mixed_rows_must_be_a_boolean(mixed: object) -> None:
    value = raw()
    value["intents"]["model"]["mixedRows"] = mixed
    with pytest.raises(ValueError):
        load(value)


def test_unknown_identifier_key_is_rejected() -> None:
    value = raw()
    value["identifiers"]["SERVICE"]["alias"] = {}
    with pytest.raises(ValueError):
        load(value)


def test_selected_target_is_authorized_by_its_registered_name() -> None:
    fields = {"resourceRefs": [{"type": "SERVICE", "ref": "TC-GATEWAY"}, {"type": "SERVICE", "ref": "tc-other"},
                               {"type": "EQP", "ref": "etc_004"}]}
    asked: list[tuple[str, str]] = []

    def authorize(kind: str, value: str) -> str:
        asked.append((kind, value))
        return value

    candidates, *_ = resolve_references(fields, load(raw()), datetime(2026, 12, 2, tzinfo=UTC), authorize)
    assert candidates == {("SERVICE", "tc-gateway"): "tc-gateway", ("SERVICE", "tc-other"): None, ("EQP", "etc_004"): "etc_004"}
    assert asked == [("SERVICE", "tc-gateway"), ("EQP", "etc_004")]


def changed(name: str = "failures", **extra: object) -> dict[str, object]:
    value = raw()
    value["intents"]["failures"] = failures()
    value["intents"][name].update(extra)
    return value


def test_summary_paths_are_read() -> None:
    assert dict(load(changed()).intents["failures"].summary) == SUMMARY


@pytest.mark.parametrize("summary", [
    None, [], {}, "total", {"count": "total.count"}, SUMMARY | {"rows": "name"},
    SUMMARY | {"count": "total.firstAt"}, SUMMARY | {"first": "total.count"}, SUMMARY | {"last": "name"},
    SUMMARY | {"last": "total.missing"}, SUMMARY | {"count": None}, SUMMARY | {"count": ["total.count"]},
    SUMMARY | {"last": "total.firstAt"},
])
def test_wrong_summary_is_rejected(summary: object) -> None:
    with pytest.raises(ValueError):
        load(changed(summary=summary))


def test_summary_needs_the_fields_and_one_time_output() -> None:
    with pytest.raises(ValueError):
        load(changed("errors", summary=SUMMARY))  # 이 도구에는 total이 없습니다
    value = changed()
    outputs = value["intents"]["failures"]["outputs"]
    outputs["again"] = outputs["at"] | {"description": "다시 본 시각", "matches": ["다시"]}
    with pytest.raises(ValueError):
        load(value)


@pytest.mark.parametrize("minutes", [1, 1440, 44640])
def test_default_minutes_are_read(minutes: int) -> None:
    assert load(changed(defaultMinutes=minutes)).intents["failures"].default_minutes == minutes


@pytest.mark.parametrize("minutes", [0, -1, 44641, 1.5, "60", True, None])
def test_wrong_default_minutes_are_rejected(minutes: object) -> None:
    with pytest.raises(ValueError):
        load(changed(defaultMinutes=minutes))


def test_default_minutes_need_a_required_period() -> None:
    with pytest.raises(ValueError):
        load(changed("serviceLogs", defaultMinutes=60))
    with pytest.raises(ValueError):
        load(changed(defaultMinutes=60, fields=["target"]))


def test_returns_replaces_only_its_own_line() -> None:
    before, after = (instructions(load(value)).splitlines() for value in (changed(), changed(returns="장애 이름·시각·건수")))
    different = [(old, new) for old, new in zip(before, after, strict=True) if old != new]
    assert different == [("- failures (조회): 서비스의 장애 기록을 읽습니다. 돌려주는 값: 장애 이름, 장애 발생 시각, 장애 건수.",
                          "- failures (조회): 서비스의 장애 기록을 읽습니다. 돌려주는 값: 장애 이름·시각·건수.")]


@pytest.mark.parametrize("text", ["가", "가" * 300])
def test_returns_length_is_inclusive(text: str) -> None:
    assert load(changed(returns=text)).intents["failures"].returns == text


@pytest.mark.parametrize("text", ["", " ", "가" * 301, "한 줄\n두 줄", 1, None, ["값"]])
def test_wrong_returns_are_rejected(text: object) -> None:
    with pytest.raises(ValueError):
        load(changed(returns=text))
