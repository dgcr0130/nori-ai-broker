from collections import Counter
from types import SimpleNamespace

import pytest

from nori_ai_broker.model_contract import RuntimeConfig
from nori_ai_broker.scheduler import has_slot


@pytest.mark.parametrize("slot", ["running", "waiting"])
def test_reserved_sums_fit_global_limits(slot, receiver, registration):
    raw = receiver.config(registration, n=3, q=3)
    field = f"reserved_{slot}"
    raw["systems"]["system-a"][field] = 2
    raw["systems"]["system-b"][field] = 1
    limits = RuntimeConfig.model_validate(raw).systems
    assert getattr(limits["system-a"], field) == 2
    assert getattr(limits["system-b"], field) == 1

    raw["systems"]["system-b"][field] = 2
    with pytest.raises(ValueError, match="전체 .*보장"):
        RuntimeConfig.model_validate(raw)


@pytest.mark.parametrize("slot", ["running", "waiting"])
def test_reserved_fit_system_limits(slot, receiver, registration):
    raw = receiver.config(registration, n=3, q=3)
    system = raw["systems"]["system-a"]
    field = f"reserved_{slot}"
    system.update({slot: 1, field: 1})
    assert getattr(RuntimeConfig.model_validate(raw).systems["system-a"], field) == 1

    system[field] = 2
    with pytest.raises(ValueError, match="시스템별 .*보장"):
        RuntimeConfig.model_validate(raw)


@pytest.mark.parametrize("explicit_zero", [False, True], ids=["missing", "explicit-zero"])
def test_stored_revision_without_reserved_fields_loads(receiver, registration, explicit_zero):
    raw = receiver.config(registration)
    if explicit_zero:
        raw["systems"]["system-a"].update(reserved_running=0, reserved_waiting=0)
    config = RuntimeConfig.model_validate(raw)
    assert all(limits.reserved_running == limits.reserved_waiting == 0 for limits in config.systems.values())
    assert all(
        "reserved_running" not in limits and "reserved_waiting" not in limits
        for limits in config.model_dump()["systems"].values()
    )
    stored = config.model_dump()
    assert RuntimeConfig.model_validate(stored).model_dump() == stored
    assert {name: (limits.running, limits.waiting) for name, limits in config.systems.items()} == {
        "system-a": (4, 6), "system-b": (4, 6),
    }


def test_only_classification_profiles_register_instruction_tokens(receiver, registration):
    raw = receiver.config(registration)
    raw["profiles"]["a-classification"].update(prompt="", instruction_tokens=100)
    config = RuntimeConfig.model_validate(raw)
    assert config.profiles["a-classification"].instruction_tokens == 100
    # 값을 적지 않은 기존 판본은 저장 모양과 지문이 그대로입니다.
    stored = config.model_dump()["profiles"]
    assert [name for name, profile in stored.items() if "instruction_tokens" in profile] == ["a-classification"]

    for role, changes, message in (
        ("writing", {"instruction_tokens": 100}, "분류 지시문의 토큰 한도"),
        ("classification", {"instruction_tokens": 512}, "분류 지시문의 토큰 한도"),
        ("writing", {"prompt": ""}, "프롬프트와 결과 스키마"),
    ):
        broken = receiver.config(registration)
        broken["profiles"][f"a-{role}"].update(changes)
        with pytest.raises(ValueError, match=message):
            RuntimeConfig.model_validate(broken)


@pytest.mark.parametrize("slot", ["RUNNING", "WAITING"])
def test_has_slot_keeps_unused_reservations_for_others(slot):
    limits_a = SimpleNamespace(running=4, waiting=4, reserved_running=0, reserved_waiting=0)
    limits_b = SimpleNamespace(running=2, waiting=2, reserved_running=1, reserved_waiting=1)
    config = SimpleNamespace(running=4, waiting=4, systems={"a": limits_a, "b": limits_b})
    used = Counter(a=2)
    counts = {slot: used}
    assert has_slot(counts, config, "a", slot)
    used["a"] = 3
    assert not has_slot(counts, config, "a", slot)
    assert has_slot(counts, config, "b", slot)
    assert not has_slot(counts, config, "unknown", slot)
    used["b"] = 1
    assert not has_slot(counts, config, "a", slot)
    assert not has_slot(counts, config, "b", slot)
    used["a"] = 1
    assert has_slot(counts, config, "b", slot)
    used["b"] = 2
    assert not has_slot(counts, config, "b", slot)
    assert has_slot(counts, config, "a", slot)
