from datetime import UTC, datetime

import pytest

from nori_ai_broker.references import _valid_window, resolve_references

from conftest import workflow


REFERENCE = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)


def test_selection_supports_existing_eqp_and_unicode_boundaries():
    registration = workflow("tc")
    names = ["PHOTO_001", "EQP_001", "ETCH_002", "설" * 64, "설" * 65]
    fields = {"resourceRefs": [{"type": "EQP", "ref": item} for item in names]}
    candidates, period, _, _ = resolve_references(fields, registration, REFERENCE, lambda *_: ())
    assert [value for (_, value), scope in candidates.items() if scope is not None] == names[:-1] and period is None
    assert candidates[("EQP", names[-1])] is None


def test_request_time_offsets_preserve_actual_instants_and_null():
    registration = workflow("tc")
    fields = {"resourceRefs": None, "context": {"timezone": "America/New_York",
              "referenceTime": "2026-12-02T00:00:00Z",
              "timeWindow": {"from": "2026-12-01T09:00:00.123456789+09:00", "to": "2026-12-01T10:00:00+09:00"}}}
    targets, period, zone, reference = resolve_references(fields, registration, REFERENCE, lambda *_: ())
    assert not targets
    assert period == ("2026-12-01T00:00:00.123456789Z", "2026-12-01T01:00:00Z")
    assert zone.key == "America/New_York" and reference == REFERENCE
    fields["context"]["timeWindow"] = None
    assert resolve_references(fields, registration, REFERENCE, lambda *_: ())[1] is None


@pytest.mark.parametrize(("end", "expected"), [
    ("2026-12-01T00:00:00.000000001Z", False),
    ("2026-12-01T00:01:00.000000001Z", True),
    ("2026-12-01T00:01:00.000000002Z", False),
])
def test_window_preserves_exact_order_and_duration_at_nanosecond_precision(end, expected):
    assert _valid_window(["2026-12-01T00:00:00.000000001Z", end], 1) is expected
