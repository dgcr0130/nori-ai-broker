"""승인된 후보 A와 독립 상류 계측기로 성공 헤더·관측 상실·대사 반환을 실측합니다.

NORI_BROKER_LIVE_DRAIN_CONFIG는 승인된 격리 클러스터의 수신기·브로커·제어·DB 및 계측기를 고정합니다.
두 실측은 수신기를 강제 종료하고 같은 digest·PVC를 쓰는 새 Pod를 확인합니다.
"""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from time import monotonic, sleep
from typing import Annotated, Literal
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row
from pydantic import Field, ValidationError, model_validator

from nori_ai_broker.json_codec import read_json
from nori_ai_broker.model_contract import Name, canonical, proof_time, read_bearer, verify_proof
from nori_ai_broker.model_egress import _binding

from _live_models import (
    AcceptanceConfig, BGE_DECODE_LIMIT, Call, DrainTimeline, ImageDigest, KubeName, LiveModels, Pod, Port,
    RecorderTarget, Target, Uid, VLLM_FINISH_REASONS, _ProbeClient, _bge_metrics, _embedding_input_count,
    _finish_counts, _response_finish_reason, approved, forward, kubectl, read_input, verify_pod,
)

SETTLE_SECONDS = 180


@pytest.mark.parametrize(("boundary", "reason"), [
    pytest.param("busy_headers", "헤더 직전·직후", id="busy_headers"),
    pytest.param("body_as_headers", "상류 200 헤더", id="body_as_headers"),
    pytest.param("after_restart_only", "연결 종료 직전", id="after_restart_only"),
    pytest.param("completed_before_stop", "강제 종료 전", id="completed_before_stop"),
    pytest.param("released_before_evidence", "증거 전", id="released_before_evidence"),
    pytest.param("release_changed", "첫 반환 시각", id="release_changed"),
])
def test_drain_timeline_rejects_missing_or_early_evidence(boundary, reason):
    trace = {
        "sent": 1.0, "headers": 1.4, "header_status": 200, "body_end": 1.5, "disconnect": 1.25,
        "samples": [[0.8, 0], [0.9, 0], [1.1, 0], [1.2, 1], [1.3, 0], [1.45, 0], [1.55, 0]],
        "before_stop": 409, "after_boot": 409, "outcome": "pool_drained", "already_released": False,
        "evidence_at": 3.0, "first_release": 3.1, "repeat_release": 3.1,
    }
    validate = {
        "busy_headers": _validate_headers, "body_as_headers": _validate_headers,
        "after_restart_only": _validate_disconnect, "completed_before_stop": _validate_recovery,
        "released_before_evidence": _validate_recovery, "release_changed": _validate_recovery,
    }[boundary]
    validate(trace, 0.21)
    broken = deepcopy(trace)
    if boundary == "busy_headers":
        broken["samples"][4][1] = 1
    elif boundary == "body_as_headers":
        del broken["headers"]
    elif boundary == "after_restart_only":
        broken["samples"] = broken["samples"][4:]
    elif boundary == "completed_before_stop":
        broken.update(before_stop=200, outcome="completed")
    elif boundary == "released_before_evidence":
        broken.update(already_released=True, first_release=2.9, repeat_release=2.9)
    else:
        broken["repeat_release"] = 3.2
    with pytest.raises(AssertionError, match=reason):
        validate(broken, 0.21)


def test_drain_timeline_rejects_incomplete_or_unordered_recorder_data():
    raw = {
        "run_id": "d5eac91c-2e0d-4d5b-8d31-3c24fd902e8c", "now": 3.0, "interval": 0.05,
        "wall_offset": 1_800_000_000, "complete": True, "proxy_ports": {"qwen": 8040}, "events": [],
        "samples": [{"endpoint": "qwen", "at": at, "probe": "vllm-metrics", "load": 0} for at in (1.0, 2.0)],
    }
    timeline = DrainTimeline.model_validate(raw)
    assert [sample.at for sample in timeline.samples] == [1.0, 2.0]
    for invalid in ({**raw, "complete": False}, {**raw, "samples": raw["samples"][::-1]}):
        with pytest.raises(ValidationError):
            DrainTimeline.model_validate(invalid)


@pytest.mark.parametrize("scenario", [
    "external_after_send", "external_before_disconnect", "external_after_headers", "excess_load",
    "counter_excess", "counter_shortfall", "missing_start", "missing_end", "clean_stop", "clean_length", "clean_abort",
    "bge_clean", "bge_no_inputs", "bge_external", "bge_shortfall", "bge_missing_start", "bge_missing_end",
    "bge_501", "bge_timeout", "bge_process_changed", "bge_counter_decrease", "bge_exponent", "bge_precision_limit",
    "bge_slots_only", "bge_failed_test_input", "bge_decode_before_send", "bge_missing_process_header", "bge_busy_boundary",
])
def test_drain_timeline_rejects_external_engine_load(scenario):
    if scenario.startswith("bge_"):
        _check_bge_scenario(scenario)
        return

    endpoint = "qwen"
    call_id = "fc00f83f-32ef-4690-92ea-17d76c178b87"
    disconnect = scenario in {"external_before_disconnect", "clean_abort"}
    reason = "abort" if disconnect else "length" if scenario == "clean_length" else "stop"
    samples = []
    for index, load in enumerate([0, 0, 1, 0, 0, 0, 0]):
        counts = {key: {"engine=0": 0} for key in ("stop", "length", "abort", "error", "repetition")}
        counts[reason]["engine=0"] = 3 + (index >= 3)
        counts["error"]["engine=0"] = 1
        samples.append({
            "endpoint": endpoint, "at": index / 10, "probe": "vllm-metrics", "load": load,
            "finish_counts": counts,
        })
    events = [{"endpoint": endpoint, "call_id": call_id, "at": 0.15, "kind": "sent"}]
    if disconnect:
        events.append({"endpoint": endpoint, "call_id": call_id, "at": 0.25, "kind": "disconnect"})
    else:
        events.extend([
            {"endpoint": endpoint, "call_id": call_id, "at": 0.35, "kind": "headers", "status": 200},
            {"endpoint": endpoint, "call_id": call_id, "at": 0.45, "kind": "body_end", "finish_reason": reason},
        ])
    if scenario in {"external_after_send", "external_before_disconnect"}:
        for sample in samples[3:]:
            sample["finish_counts"][reason]["engine=0"] = 3
            sample["finish_counts"]["error"]["engine=0"] = 2
    elif scenario == "external_after_headers":
        samples[4]["load"] = 1
        samples[-1]["finish_counts"]["error"]["engine=0"] = 2
    elif scenario == "excess_load":
        samples[2]["load"] = 2
    elif scenario == "counter_excess":
        samples[-1]["finish_counts"][reason]["engine=0"] = 5
    elif scenario == "counter_shortfall":
        samples[-1]["finish_counts"][reason]["engine=0"] = 3
    elif scenario == "missing_start":
        samples[0]["finish_counts"] = None
    elif scenario == "missing_end":
        samples[-1]["finish_counts"] = None

    raw = {
        "run_id": "d5eac91c-2e0d-4d5b-8d31-3c24fd902e8c", "now": 0.61, "interval": 0.05,
        "wall_offset": 1_800_000_000, "complete": True, "proxy_ports": {endpoint: 8040},
        "events": events, "samples": samples,
    }

    def checked_trace():
        return _measurement_trace(
            DrainTimeline.model_validate(raw), endpoint, 0.0, 0.6, {call_id} if events else set(), 0.11,
        )

    if scenario.startswith("clean_"):
        trace = checked_trace()
        (_validate_disconnect if disconnect else _validate_headers)(trace, 0.11)
    else:
        detail = {
            "excess_load": "열린 호출",
            "missing_start": "구간 시작·끝",
            "missing_end": "구간 시작·끝",
        }.get(scenario, "증가분")
        with pytest.raises(pytest.skip.Exception, match=rf"^판정 불가\(외부 호출\).*{detail}"):
            checked_trace()


def _mock_bge_metrics(status=200, value=b"13", *, process_header=True, timeout=False):
    from nori_ai_broker.model_receiver import ReceiverEndpoint

    def reply(request):
        assert request.url.path == "/metrics"
        assert request.headers["Authorization"] == "Bearer test-bge"
        if timeout:
            raise httpx.ReadTimeout("시험 시간 초과")
        return httpx.Response(
            status, headers={"Process-Start-Time-Unix": "123"} if process_header else {},
            stream=httpx.ByteStream(b"llamacpp:prompt_tokens_total 9e+07\nllamacpp:n_decode_total " + value + b"\n"),
        )

    async def read():
        endpoint = ReceiverEndpoint.model_construct(upstream_url="http://test.invalid/v1", drain_probe="llama-slots")
        async with _ProbeClient(transport=httpx.MockTransport(reply), trust_env=False) as client:
            return await _bge_metrics(client, endpoint, "test-bge")

    return asyncio.run(read())


def _check_bge_scenario(scenario):
    call_id = "fc00f83f-32ef-4690-92ea-17d76c178b87"
    outside = "eea4bbb9-d1f3-4980-a374-9e41fbd560d1"
    call_ids = {call_id}
    samples = [
        {"endpoint": "bge", "at": index / 10, "probe": "llama-slots", "load": int(index in (2, 3)),
         "decode_total": 12 + (index >= 4), "process_start": "123"}
        for index in range(8)
    ]
    events = [
        {"endpoint": "bge", "call_id": outside, "at": 0.16, "kind": "sent", "input_count": 1},
        {"endpoint": "bge", "call_id": outside, "at": 0.22, "kind": "headers", "status": 400},
        {"endpoint": "bge", "call_id": outside, "at": 0.24, "kind": "body_end"},
        {"endpoint": "bge", "call_id": call_id, "at": 0.25, "kind": "sent", "input_count": 1},
        {"endpoint": "bge", "call_id": call_id, "at": 0.36, "kind": "headers", "status": 200},
        {"endpoint": "bge", "call_id": call_id, "at": 0.43, "kind": "body_end"},
    ]
    if scenario == "bge_no_inputs":
        del events[3:]
        call_ids.clear()
        for sample in samples:
            sample["decode_total"] = 12
    elif scenario == "bge_external":
        for sample in samples[5:]:
            sample["decode_total"] += 1
    elif scenario == "bge_shortfall":
        events[3]["input_count"] = 2
    elif scenario == "bge_missing_start":
        samples[0].pop("decode_total")
    elif scenario == "bge_missing_end":
        samples[-1].pop("decode_total")
    elif scenario in {"bge_501", "bge_timeout", "bge_exponent", "bge_precision_limit", "bge_missing_process_header"}:
        options = {
            "bge_501": {"status": 501}, "bge_timeout": {"timeout": True}, "bge_exponent": {"value": b"1e+06"},
            "bge_precision_limit": {"value": b"1000000"}, "bge_missing_process_header": {"process_header": False},
        }
        samples[-1].pop("decode_total")
        samples[-1].pop("process_start")
        samples[-1].update(_mock_bge_metrics(**options[scenario]))
    elif scenario == "bge_process_changed":
        samples[-1]["process_start"] = "456"
    elif scenario == "bge_counter_decrease":
        samples[5]["decode_total"] = 12
    elif scenario == "bge_slots_only":
        for sample in samples[4:]:
            sample["decode_total"] = 12
    elif scenario == "bge_failed_test_input":
        events[4]["status"] = 400
    elif scenario == "bge_decode_before_send":
        for sample in samples[2:4]:
            sample["decode_total"] = 13
    elif scenario == "bge_busy_boundary":
        samples[-2]["load"] = 1

    raw = {
        "run_id": "d5eac91c-2e0d-4d5b-8d31-3c24fd902e8c", "now": 0.71, "interval": 0.05,
        "wall_offset": 1_800_000_000, "complete": True, "proxy_ports": {"bge": 8040},
        "events": events, "samples": samples,
    }
    timeline = DrainTimeline.model_validate(raw)
    if scenario in {"bge_clean", "bge_no_inputs"}:
        try:
            trace = _measurement_trace(timeline, "bge", 0.0, 0.7, call_ids, 0.11)
        except pytest.skip.Exception as error:
            pytest.fail(str(error))
        if scenario == "bge_clean":
            assert trace["first_decode_at"] == 0.4
            assert trace["decode_upper_seconds"] == pytest.approx(0.26)
        else:
            assert "first_decode_at" not in trace
        return

    detail = {
        "bge_process_changed": "시작 시각", "bge_counter_decrease": "감소",
        "bge_slots_only": "도착을 입증", "bge_failed_test_input": "정상 종료",
        "bge_decode_before_send": "시험 송신 이전", "bge_busy_boundary": "연속 유휴",
        "bge_external": "증가분", "bge_shortfall": "증가분",
    }.get(scenario, "n_decode_total")
    with pytest.raises(pytest.skip.Exception, match=rf"^판정 불가\(외부 호출\).*{detail}"):
        _measurement_trace(timeline, "bge", 0.0, 0.7, call_ids, 0.11)


def test_drain_timeline_records_only_bge_metric_and_input_count():
    assert _mock_bge_metrics() == {"decode_total": 13, "process_start": "123"}
    assert _mock_bge_metrics(value=b"999999") == {"decode_total": 999_999, "process_start": "123"}
    assert _mock_bge_metrics(value=b"0") == {"decode_total": 0, "process_start": "123"}
    assert _mock_bge_metrics(value=b"13.0")["decode_total"] is None
    assert _embedding_input_count(b'{"input":["text","more text"]}') == 2
    assert _embedding_input_count(b'{"input":[]}') is None


def test_drain_timeline_reads_attribution_from_the_same_engine_probe():
    from nori_ai_broker.model_receiver import ReceiverEndpoint, drain_load

    metrics = (
        b'vllm:num_requests_running{engine="0",model_name="local-test"} 1.0\n'
        b'vllm:num_requests_waiting{engine="0",model_name="local-test"} 0.0\n'
        b'vllm:request_success_total{engine="0",finished_reason="stop",model_name="local-test"} 1.2e1\n'
        b'vllm:request_success_total{finished_reason="length",model_name="local-test",engine="0"} 2.0\n'
        b'vllm:request_success_total{engine="0",finished_reason="abort",model_name="local-test"} 0.0\n'
        b'vllm:request_success_total{engine="0",finished_reason="error",model_name="local-test"} 0.0\n'
        b'vllm:request_success_total{engine="0",finished_reason="repetition",model_name="local-test"} 0.0\n'
    )

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield metrics[:100]
            yield metrics[100:]

    def reply(request):
        requests.append(request.url.path)
        return httpx.Response(200, stream=Body())

    requests = []
    endpoint = ReceiverEndpoint.model_construct(upstream_url="http://test.invalid/v1", drain_probe="vllm-metrics")

    async def read_probe():
        async with _ProbeClient(transport=httpx.MockTransport(reply), trust_env=False) as client:
            assert await drain_load(client, endpoint, "") == 1
            return _finish_counts(client.body)

    counts = asyncio.run(read_probe())
    series = 'engine="0",model_name="local-test"'
    assert requests == ["/metrics"]
    assert counts == {reason: {series: count} for reason, count in (
        ("stop", 12), ("length", 2), ("abort", 0), ("error", 0), ("repetition", 0),
    )}
    assert _finish_counts(metrics.replace(b'finished_reason="error"', b'finished_reason="abort"')) is None
    assert _finish_counts(metrics.replace(b'1.2e1', b'1.2')) is None
    assert _response_finish_reason(b'{"choices":[{"finish_reason":"length"}]}') == "length"
    assert _response_finish_reason(b'{"choices":[{"finish_reason":"tool_calls"}]}') is None


def _continuous(samples, max_gap):
    assert all(load is not None for _, load in samples), "배출 조회 실패로 유효한 엔진 표본이 없습니다"
    assert all(0 < right[0] - left[0] <= max_gap for left, right in zip(samples, samples[1:])), (
        "엔진 표본 공백이 허용 간격을 넘었습니다"
    )


def _inconclusive(detail):
    pytest.skip(f"판정 불가(외부 호출) · {detail}")


def _check_open_calls(samples, events):
    opened = set()
    marks = iter(events)
    event = next(marks, None)
    for at, load in samples:
        while event is not None and event.at <= at:
            if event.kind == "sent":
                opened.add(event.call_id)
            elif event.kind in {"body_end", "disconnect", "failed"}:
                opened.discard(event.call_id)
            event = next(marks, None)
        if load is not None and load > len(opened):
            _inconclusive(f"실행·대기 {load:g}건이 시험의 열린 호출 {len(opened)}건을 초과했습니다")


def _check_finish_counts(start, end, expected):
    if not start or not end or start.keys() != VLLM_FINISH_REASONS or end.keys() != VLLM_FINISH_REASONS:
        _inconclusive("구간 시작·끝의 vLLM 종료 카운터를 동일한 사유별로 읽지 못했습니다")
    for reason, initial in start.items():
        final = end[reason]
        if not initial or initial.keys() != final.keys() or any(final[key] < count for key, count in initial.items()):
            _inconclusive("구간 중 vLLM 종료 카운터의 시계열이 바뀌거나 초기화되었습니다")
        delta = sum(final.values()) - sum(initial.values())
        if delta != expected[reason]:
            _inconclusive(f"종료 사유 {reason} 증가분 {delta}건과 시험 종료 {expected[reason]}건이 다릅니다")


def _has_bge_metrics(sample):
    return bool(sample.process_start) and sample.decode_total is not None and sample.decode_total < BGE_DECODE_LIMIT


def _bge_measurement(window, events, call_ids, gap):
    if any(entry.probe != "llama-slots" for entry in window):
        _inconclusive("BGE 경계에 /slots 표본이 필요합니다")
    if any(not _has_bge_metrics(entry) for entry in window):
        _inconclusive("BGE /metrics의 정확한 n_decode_total 정수 표본과 프로세스 시작 헤더가 필요합니다")
    start, end = window[0], window[-1]
    if any(entry.process_start != start.process_start for entry in window):
        _inconclusive("구간 중 BGE 프로세스 시작 시각이 바뀌었습니다")
    if any(right.decode_total < left.decode_total for left, right in zip(window, window[1:])):
        _inconclusive("구간 중 BGE n_decode_total 카운터가 감소했습니다")

    # 시험 입력이 decode 전에 중단되면 시험 밖 decode가 그 증가분을 대신 채울 수 있습니다.
    sent_times = []
    expected = 0
    for call_id in call_ids:
        items = [event for event in events if event.call_id == call_id]
        marks = {event.kind: event for event in items}
        sent, headers, ended = marks.get("sent"), marks.get("headers"), marks.get("body_end")
        if (len(items) != 3 or sent is None or headers is None or ended is None or not sent.input_count
                or not window[1].at < sent.at < headers.at < ended.at < window[-2].at or headers.status != 200):
            _inconclusive("BGE 시험 입력 수와 정상 종료를 함께 확인할 수 없습니다")
        sent_times.append(sent.at)
        expected += sent.input_count

    delta = end.decode_total - start.decode_total
    if expected and not delta:
        _inconclusive("BGE n_decode_total 증가가 없어 시험 입력의 도착을 입증할 수 없습니다")
    if delta != expected:
        _inconclusive(f"BGE n_decode_total 증가분 {delta}회와 시험 입력 {expected}개가 다릅니다")
    _continuous([(entry.at, entry.decode_total) for entry in window], gap)
    trace = {"samples": [(entry.at, entry.load) for entry in window]}
    if sent_times:
        sent = min(sent_times)
        first = next(entry.at for entry in window if entry.decode_total > start.decode_total)
        if first <= sent:
            _inconclusive("BGE n_decode_total이 첫 시험 송신 이전에 증가했습니다")
        # decode가 관측되기까지 걸린 시간을 사용해 실제 도착 시각을 보수적으로 평가합니다.
        trace.update(sent=sent, first_decode_at=first, decode_upper_seconds=first - sent + gap)
    return trace


def _measurement_trace(timeline, endpoint, start, end, call_ids, gap, *, single_endpoint=True):
    window = [sample for sample in timeline.samples if sample.endpoint == endpoint and start <= sample.at <= end]
    samples = [(entry.at, entry.load) for entry in window]
    if (len(window) < 4 or window[0].at != start or window[-1].at != end
            or any(entry.load != 0 for entry in (*window[:2], *window[-2:]))):
        _inconclusive("구간 양쪽의 연속 유휴 두 표본이 필요합니다")
    events = [event for event in timeline.events if start <= event.at <= end]
    if window[0].probe != "vllm-metrics":
        return _bge_measurement(window, [event for event in events if event.endpoint == endpoint], call_ids, gap)

    if single_endpoint and any(event.endpoint != endpoint for event in events):
        _inconclusive("단일 엔진 측정 구간에 다른 엔진으로 향한 프록시 송신이 있습니다")
    events = [event for event in events if event.endpoint == endpoint]
    if any(event.call_id not in call_ids for event in events):
        _inconclusive("시험 호출 ID에 속하지 않는 프록시 송신이 있습니다")
    _check_open_calls(samples, events)

    assert all(entry.probe == "vllm-metrics" for entry in window), "승인된 엔진 배출 조회 방식이 다릅니다"

    expected = Counter()
    for call_id in call_ids:
        items = [event for event in events if event.call_id == call_id]
        trace = _call_event_trace(items)
        sent = trace.get("sent")
        terminal = next((event for event in items if event.kind in {"body_end", "disconnect"}), None)
        assert sent is not None and window[1].at < sent, "구간 시작 유휴 두 표본 뒤 시험 송신이 필요합니다"
        assert terminal is not None and sent < terminal.at < window[-2].at, "구간 종료 유휴 두 표본 전 시험 종료가 필요합니다"
        if terminal.kind == "disconnect":
            expected["abort"] += 1
        elif trace["header_status"] == 200 and terminal.finish_reason is not None:
            expected[terminal.finish_reason] += 1
        else:
            _inconclusive("시험 호출의 정상 종료 사유를 확인하지 못했습니다")

    _check_finish_counts(window[0].finish_counts, window[-1].finish_counts, expected)
    _continuous(samples, gap)
    if len(call_ids) == 1:
        return {**_call_event_trace(events), "samples": samples}
    return {"samples": samples}


def _validate_headers(trace, max_gap):
    headers = trace.get("headers")
    assert headers is not None and trace.get("header_status") == 200, "독립 상류 200 헤더 시각이 필요합니다"
    sent, body_end = trace["sent"], trace.get("body_end")
    assert body_end is not None and sent < headers < body_end, "송신·헤더·본문 종료 시각의 순서가 잘못되었습니다"
    samples = trace["samples"]
    _continuous(samples, max_gap)
    previous = [(at, load) for at, load in samples if at < sent]
    assert len(previous) >= 2 and [load for _, load in previous[-2:]] == [0, 0], "송신 전 유휴 두 번이 필요합니다"
    left = [(at, load) for at, load in samples if at < headers]
    right = [(at, load) for at, load in samples if at >= headers]
    assert left and right and left[-1][1] == right[0][1] == 0 and right[0][0] - left[-1][0] <= max_gap, (
        "헤더 직전·직후의 인접 유효 표본 모두 유휴여야 합니다"
    )
    assert right[-1][0] >= body_end and all(load == 0 for _, load in right), "헤더 이후 엔진 실행·대기가 남았습니다"
    busy = [at for at, load in left if sent <= at and load > 0]
    assert busy, "송신 뒤 실제 비유휴 표본이 필요합니다"
    first_busy = busy[0] - sent
    return first_busy, first_busy + max_gap


def _validate_disconnect(trace, max_gap):
    sent, closed = trace.get("sent"), trace.get("disconnect")
    assert sent is not None and closed is not None and sent < closed, "송신 및 수신기 연결 종료 시각이 필요합니다"
    assert trace.get("headers", closed) >= closed and trace.get("body_end", closed) >= closed, (
        "연결을 끊기 전에 상류 응답이 시작됐습니다"
    )
    samples = trace["samples"]
    _continuous(samples, max_gap)
    before = [(at, load) for at, load in samples if sent <= at < closed]
    assert before and before[-1][1] > 0 and closed - before[-1][0] <= max_gap, "연결 종료 직전 비유휴 표본이 필요합니다"
    after = [(at, load) for at, load in samples if at >= closed]
    idle = []
    for at, load in after:
        if load == 0:
            idle.append(at)
        else:
            idle.clear()
    assert len(idle) >= 2, "연결 종료 뒤 연속 두 유휴가 필요합니다"
    # 종료와 인접한 같은 시계에서 마지막 비유휴 이후 최초 유휴의 관측 상한을 구합니다.
    return idle[0] - closed


def _validate_recovery(trace, _max_gap):
    assert trace["before_stop"] == 409, "강제 종료 전 호출은 수신·미종결이어야 합니다"
    assert trace["after_boot"] == 409 and trace["outcome"] == "pool_drained", "재기동 직후 보류와 배출 증거가 필요합니다"
    first = trace["first_release"]
    assert not trace["already_released"] and first is not None and trace["evidence_at"] <= first, "증거 전 정원 반환이 발생했습니다"
    assert trace["repeat_release"] == first, "반복 대사에서 첫 반환 시각이 바뀌었습니다"


LEDGER_QUERY = """
import json, os, sqlite3, sys
from pathlib import Path

group, *selected = sys.argv[1:]
uri = Path(os.environ["NORI_MODEL_RECEIVER_STATE"]).as_uri() + "?mode=ro"
with sqlite3.connect(uri, uri=True, timeout=2) as db:
    generation, = db.execute("SELECT generation FROM receiver_group WHERE group_id = ?", (group,)).fetchone()
    count, pending = db.execute(
        "SELECT count(*), count(*) - count(terminal) FROM receiver_call WHERE group_id = ?", (group,),
    ).fetchone()
    calls = {}
    for call_id in selected:
        rows = db.execute(
            "SELECT attempt, terminal FROM receiver_call WHERE group_id = ? AND call_id = ?", (group, call_id),
        ).fetchall()
        calls[call_id] = [[attempt, json.loads(terminal) if terminal else None] for attempt, terminal in rows]
print(json.dumps({"generation": generation, "count": count, "pending": pending, "calls": calls}))
"""
RECEIVER_BOUNDARY = """
import json, os
from pathlib import Path

raw = json.loads(Path(os.environ["NORI_MODEL_RECEIVER_CONFIG"]).read_bytes())
print(json.dumps({
    "interval": raw["drain_interval_seconds"],
    "endpoints": {name: [config["upstream_url"], config["drain_probe"]]
                  for name, config in raw["endpoints"].items()},
}))
"""


class DatabaseTarget(AcceptanceConfig):
    pod: Pod
    port: Port
    database: Literal["nori_ai_broker"]
    user: Name
    password_file: str


class DrainCase(Target):
    receiver_release: KubeName
    receiver_pvc_uid: Uid
    candidate_digest: ImageDigest
    recorder: RecorderTarget
    broker: Pod
    broker_port: Port
    egress: Pod
    control: Pod
    database: DatabaseTarget
    control_token_file: str
    service_token_file: str
    actor_assertion_file: str
    header_prompts: Annotated[list[str], Field(min_length=2)]
    disconnect_prompt: str
    interrupted_query: str
    following_query: str
    reconcile_interval_seconds: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def isolated_pods(self):
        candidates = self.receiver, self.broker, self.egress, self.control
        pods = (*candidates, self.recorder.pod, self.database.pod)
        if len({pod.uid for pod in pods}) != len(pods) or any(
            pod.image_digest != self.candidate_digest for pod in candidates
        ):
            raise ValueError("독립 계측 Pod와 후보 A digest의 브로커·집행기·수신기·제어 Pod가 필요합니다")
        if len({len(prompt.encode("utf-8")) for prompt in self.header_prompts}) != len(self.header_prompts):
            raise ValueError("서로 다른 길이의 생성 질문이 필요합니다")
        return self


@dataclass
class DrainRun:
    case: DrainCase
    directory: Path


@pytest.fixture(scope="module")
def drain_run():
    case, directory = approved(
        "NORI_BROKER_LIVE_DRAIN_CONFIG", DrainCase,
        "승인된 격리 클러스터·후보 A digest·독립 계측·브로커 DB/제어 접속 파일이 필요합니다",
    )
    return DrainRun(case, directory)


def _exec(case, pod, *command):
    verify_pod(case, pod)
    return kubectl(case, "-n", pod.namespace, "exec", pod.name, "-c", pod.container, "--", *command)


def _ledger(case, *call_ids):
    return read_json(_exec(case, case.receiver, "python", "-c", LEDGER_QUERY, case.group, *call_ids))


def _pvc(case):
    document = verify_pod(case, case.receiver)
    volume, = [entry for entry in document["spec"]["volumes"] if entry["name"] == "state"]
    claim = volume["persistentVolumeClaim"]["claimName"]
    pvc = read_json(kubectl(case, "-n", case.receiver.namespace, "get", "pvc", claim, "-o", "json"))
    assert pvc["metadata"]["uid"] == case.receiver_pvc_uid and pvc["status"]["phase"] == "Bound"


def _restart(case):
    old = case.receiver
    _pvc(case)
    kubectl(case, "-n", old.namespace, "delete", "pod", old.name, "--grace-period=0", "--force", "--wait=false")
    selector = f"app.kubernetes.io/name=nori-ai-model-receiver,app.kubernetes.io/instance={case.receiver_release}"

    def ready():
        pods = read_json(kubectl(case, "-n", old.namespace, "get", "pods", "-l", selector, "-o", "json"))["items"]
        matches = [
            pod for pod in pods
            if pod["metadata"]["uid"] != old.uid and not pod["metadata"].get("deletionTimestamp")
            and any(item["name"] == old.container and item["ready"]
                    for item in pod["status"].get("containerStatuses", []))
        ]
        if len(matches) == 1:
            data = matches[0]["metadata"]
            pod = Pod(namespace=old.namespace, name=data["name"], uid=data["uid"],
                      container=old.container, image_digest=case.candidate_digest)
            return case.model_copy(update={"receiver": pod})
        return None

    restarted = _wait(ready, "같은 digest로 재기동한 수신기 Pod를 관측하지 못했습니다", SETTLE_SECONDS, pause=0.2)
    _pvc(restarted)
    return restarted


def _wait(observe, message, seconds=SETTLE_SECONDS, *, pause=0.05, inconclusive=False):
    until = monotonic() + seconds
    while monotonic() < until:
        if evidence := observe():
            return evidence
        sleep(pause)
    if inconclusive:
        _inconclusive(message)
    pytest.fail(message, pytrace=False)


def _terminal(models, client, call, token_file):
    binding = call.binding
    return models.control(client, token_file, f"calls/{binding['call_id']}/{binding['attempt']}", binding)


def _pool_drained(models, client, call, token_file):
    def query():
        reply = _terminal(models, client, call, token_file)
        assert reply.status_code in {200, 409}, "수신기 종료 조회에 보류 또는 서명 증거가 필요합니다"
        return reply.json() if reply.status_code == 200 else None

    proof = _wait(query, "두 유휴 관측 후 수신기의 배출 증거를 받지 못했습니다")
    verify_proof(models.group.controller_key, proof, {
        **call.binding, "kind": "terminal", "sealed": True, "state": "ended", "outcome": "pool_drained",
        "response_sha256": None, "upstream_status": None,
    })
    assert proof["body"]["ended_at"] == proof["body"]["observed_at"]
    return proof


@contextmanager
def _recorder(case):
    recorder = case.recorder
    pod = verify_pod(case, recorder.pod)
    ip = ip_address(pod["status"]["podIP"])
    authority = f"[{ip}]" if ip.version == 6 else str(ip)
    with forward(case, recorder.pod, recorder.observation_port) as port, httpx.Client(
        base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10,
    ) as client:
        def snapshot():
            result = client.get(f"/_nori_drain/{recorder.run_id}")
            assert result.status_code == 200, "독립 상류 계측기의 실행 ID 또는 접근 경계를 확인해 주세요"
            timeline = DrainTimeline.model_validate(read_json(result.content))
            assert timeline.run_id == recorder.run_id and timeline.interval < recorder.max_poll_gap_seconds
            return timeline

        configured = read_json(_exec(case, case.receiver, "python", "-c", RECEIVER_BOUNDARY))
        initial = snapshot()
        for endpoint, (url, probe) in configured["endpoints"].items():
            assert url == f"http://{authority}:{initial.proxy_ports[endpoint]}/v1", "수신 상류는 승인한 계측 Pod여야 합니다"
            assert probe in {"vllm-metrics", "llama-slots", "llama-metrics"}
        yield snapshot, configured["interval"]


def _sample_rows(timeline, endpoint, since, expected):
    samples = [entry for entry in timeline.samples if entry.endpoint == endpoint and entry.at >= since]
    assert all(entry.probe in expected for entry in samples), "승인된 엔진 배출 조회 방식이 다릅니다"
    return [(entry.at, entry.load) for entry in samples]


def _measurement_boundary(snapshot, endpoint, after, probe, gap, *, start=False):
    def observed():
        timeline = snapshot()
        samples = [entry for entry in timeline.samples if entry.endpoint == endpoint and entry.at > after]
        if any(entry.probe != probe for entry in samples):
            _inconclusive("측정에 필요한 엔진 조회 방식이 다릅니다")
        if len(samples) < 2 or [entry.load for entry in samples[-2:]] != [0, 0]:
            return None
        first, last = samples[-2:]
        if not (0 < last.at - first.at <= gap and timeline.now - last.at <= gap):
            return None
        boundary = first if start else last
        if probe == "vllm-metrics" and not boundary.finish_counts:
            _inconclusive("측정 경계의 vLLM 종료 카운터를 읽지 못했습니다")
        if probe == "llama-slots" and not _has_bge_metrics(boundary):
            _inconclusive("측정 경계의 BGE /metrics n_decode_total과 프로세스 시작 헤더를 읽지 못했습니다")
        return timeline, boundary.at

    return _wait(observed, "측정 경계에서 연속 유휴 두 표본을 읽지 못했습니다", inconclusive=True)


def _call_trace(timeline, endpoint, call_id, since, *, single=True):
    events = [entry for entry in timeline.events if entry.at >= since]
    if single and any(entry.call_id != call_id or entry.endpoint != endpoint for entry in events):
        _inconclusive("격리 구간에 시험 호출 ID와 일치하지 않는 프록시 송신이 있습니다")
    items = [entry for entry in events if entry.call_id == call_id and entry.endpoint == endpoint]
    return {**_call_event_trace(items), "samples": _sample_rows(timeline, endpoint, since, {"vllm-metrics"})}


def _call_event_trace(items):
    kinds = [entry.kind for entry in items]
    assert len(set(kinds)) == len(kinds) and "failed" not in kinds, "같은 바인딩의 중복 송신 또는 프록시 오류입니다"
    result = {entry.kind: entry.at for entry in items}
    result["header_status"] = next((entry.status for entry in items if entry.kind == "headers"), None)
    return result


def _launching_busy(snapshot, endpoint, call_id, since):
    timeline = snapshot()
    trace = _call_trace(timeline, endpoint, call_id, since)
    events = [entry for entry in timeline.events if entry.at >= since and entry.call_id == call_id]
    _check_open_calls(trace["samples"], events)
    sent = trace.get("sent")
    return sent is not None and any(at > sent and load is not None and load > 0 for at, load in trace["samples"])


def _disconnect_trace(snapshot, endpoint, call_id, since, gap):
    disconnect = _wait(
        lambda: _call_trace(snapshot(), endpoint, call_id, since).get("disconnect"),
        "독립 계측기의 수신기 연결 종료 시각이 없습니다",
    )
    timeline, end = _measurement_boundary(snapshot, endpoint, disconnect, "vllm-metrics", gap)
    trace = _measurement_trace(timeline, endpoint, since, end, {call_id}, gap)
    return timeline, trace, _validate_disconnect(trace, gap)


def test_non_streaming_headers_follow_engine_completion(drain_run, record_property):
    case, directory = drain_run.case, drain_run.directory
    models = LiveModels(case, directory)
    profile, embedding = models.profile("classification"), models.profile("query_embedding")
    gap = case.recorder.max_poll_gap_seconds
    upper_bounds = []
    with _recorder(case) as (snapshot, interval), models.connect() as (client, _):
        for prompt in case.header_prompts:
            _, since = _measurement_boundary(snapshot, profile.endpoint, snapshot().now, "vllm-metrics", gap, start=True)
            path, payload, _ = profile.prepare({"text": prompt})
            call = models.call(profile, path, payload)
            _, proof = models.infer(client, call, profile.timeout_seconds)
            assert proof["body"]["outcome"] == "completed" and proof["body"]["upstream_status"] == 200
            body_end = _wait(
                lambda: _call_trace(snapshot(), profile.endpoint, call.binding["call_id"], since).get("body_end"),
                "독립 계측기의 응답 본문 종료 시각이 없습니다",
            )
            timeline, end = _measurement_boundary(snapshot, profile.endpoint, body_end, "vllm-metrics", gap)
            trace = _measurement_trace(timeline, profile.endpoint, since, end, {call.binding["call_id"]}, gap)
            first_busy, upper = _validate_headers(trace, gap)
            upper_bounds.append(upper)
            record_property("header_timing", {
                "call": call.binding["call_id"], "sent": trace["sent"], "headers": trace["headers"],
                "body_end": trace["body_end"], "first_busy_after_send": first_busy, "preprocessing_upper": upper,
            })
        assert interval >= max(upper_bounds), "배출 주기 D가 지표에 잡히지 않은 전처리 구간의 상한보다 짧습니다"
        record_property("preprocessing_upper_seconds", max(upper_bounds))
        record_property("drain_interval_seconds", interval)

        _, since = _measurement_boundary(snapshot, profile.endpoint, snapshot().now, "vllm-metrics", gap, start=True)
        path, payload, _ = profile.prepare({"text": case.disconnect_prompt})
        call = models.call(profile, path, payload)
        call_id = call.binding["call_id"]
        with ThreadPoolExecutor(max_workers=1) as thread:
            future = thread.submit(models.infer, client, call, profile.timeout_seconds)
            _wait(lambda: _launching_busy(snapshot, profile.endpoint, call_id, since), "분리 직전 엔진 비유휴가 필요합니다")
            assert _terminal(models, client, call, case.control_token_file).status_code == 409
            restarted = _restart(case)
            drain_run.case = restarted
            assert isinstance(future.exception(timeout=profile.timeout_seconds + 5), httpx.HTTPError)
        timeline, trace, residual = _disconnect_trace(snapshot, profile.endpoint, call_id, since, gap)
        record_property("disconnect_at", trace["disconnect"])
        record_property("residual_upper_seconds", residual)
        record_property("recorder_run", timeline.run_id)
        other = LiveModels(restarted, directory)
        with other.connect() as (reopened, _):
            _pool_drained(other, reopened, call, restarted.control_token_file)

        begin, bge_since = _measurement_boundary(
            snapshot, embedding.endpoint, snapshot().now, "llama-slots", gap, start=True,
        )
        timeline, bge_end = _measurement_boundary(snapshot, embedding.endpoint, begin.now, "llama-slots", gap)
        record_property("bge_probe", "llama-slots + llama-metrics")
        _measurement_trace(timeline, embedding.endpoint, bge_since, bge_end, set(), gap)


@contextmanager
def _read_only_database(case, directory):
    db = case.database
    password = read_input(directory / db.password_file).decode("utf-8").rstrip("\r\n")
    with forward(case, db.pod, db.port) as port:
        try:
            connection = psycopg.connect(
                host="127.0.0.1", hostaddr="127.0.0.1", port=port, dbname=db.database, user=db.user,
                password=password, row_factory=dict_row, autocommit=True, connect_timeout=4,
                options="-c default_transaction_read_only=on -c statement_timeout=5000 -c timezone=UTC",
            )
        except psycopg.Error:
            pytest.fail("격리 브로커 DB의 읽기 전용 연결을 설정할 수 없습니다", pytrace=False)
        with connection:
            settings = connection.execute(
                """SELECT current_database() AS db, current_user AS role,
                          current_setting('transaction_read_only') AS read_only,
                          current_setting('track_commit_timestamp') AS commit_times"""
            ).fetchone()
            assert settings == {"db": db.database, "role": db.user, "read_only": "on", "commit_times": "on"}
            yield connection


def _submit(case, directory, broker, query):
    assertion = read_input(directory / case.actor_assertion_file).decode("ascii").strip()
    assert assertion and not any(char.isspace() for char in assertion), "격리 접수용 주체 증명 파일을 확인해 주세요"
    headers = {"Authorization": f"Bearer {read_bearer(directory / case.service_token_file)}",
               "X-Actor-Assertion": assertion,
               "Idempotency-Key": str(uuid4())}
    result = broker.post("/v1/query", headers=headers, json={"query": query})
    assert result.status_code == 202, f"격리 브로커의 새 Job 접수 상태가 {result.status_code}입니다"
    return UUID(result.json()["jobId"])


def _call_rows(db, job, group):
    return db.execute(
        """SELECT c.call_id, c.attempt, c.job_id, c.group_id, c.generation, c.ownership, c.digest, c.deadline,
                  c.endpoint, c.consumed_at, c.state, c.released_at, c.receipt, c.payload,
                  c.response IS NOT NULL AS published, pg_xact_commit_timestamp(c.xmin) AS committed_at
           FROM broker.model_call c WHERE c.job_id = %s AND c.group_id = %s AND c.role = 'classification'
           ORDER BY attempt""", (job, group),
    ).fetchall()


def _group(db, group):
    return db.execute("SELECT generation, fencing FROM broker.model_group WHERE id = %s", (group,)).fetchone()


def _pending_call(db, job, group):
    rows = _call_rows(db, job, group)
    assert len(rows) <= 1, "집행 시도가 중복 등록되었습니다"
    if rows and rows[0]["consumed_at"] is not None:
        assert rows[0]["state"] == "CONSUMED" and rows[0]["released_at"] is None, "강제 종료 전 브로커 호출이 종결됐습니다"
        return rows[0]
    return None


def _receiver_call(models, row):
    payload = row["payload"]
    return Call(f"/{row['endpoint']}/v1{payload['path']}", _binding(row), canonical(payload["body"]),
                models.runtime.endpoints[row["endpoint"]].credential)


def _blocked(models, client, call):
    with models.stream(client, call, 5) as response:
        assert response.status_code == 409, "보류 중 같은 그룹의 호출이 수신됐습니다"


def _reconcile(case):
    output = _exec(case, case.control, "python", "-m", "nori_ai_broker.model_egress",
                   "--reconcile", case.group, "--alert-after", "360")
    lines = output.splitlines()
    assert len(lines) == 1, "후보 A 제어 Pod의 대사 요약 한 줄이 필요합니다"
    return read_json(lines[0])


def _recorded_job(db, job):
    result = db.execute(
        "SELECT status, result IS NOT NULL AS saved FROM broker.job WHERE id = %s", (job,),
    ).fetchone()
    if result["status"] in {"QUEUED", "RUNNING"}:
        return None
    assert result == {"status": "SUCCEEDED", "saved": True}, "별도 질문이 실제 모델 실행·결과 저장에 도달하지 못했습니다"
    return True


def _require_drained_window(timeline, trace, proof, interval):
    observed = proof_time(proof["body"]["observed_at"]).timestamp() - timeline.wall_offset
    idle = []
    for at, load in trace["samples"]:
        if trace["disconnect"] <= at <= observed:
            if load == 0:
                idle.append(at)
            else:
                idle.clear()
    assert len(idle) >= 2 and idle[-1] - idle[0] >= interval, "종료 증거 전 D 간격의 연속 유휴 표본이 없습니다"


def test_disconnect_and_receiver_restart_release_once_and_next_question_succeeds(drain_run, record_property):
    case, directory = drain_run.case, drain_run.directory
    models = LiveModels(case, directory)
    profile, embedding = models.profile("classification"), models.profile("query_embedding")
    gap = case.recorder.max_poll_gap_seconds
    _pvc(case)
    verify_pod(case, case.egress)
    verify_pod(case, case.control)
    with (_recorder(case) as (snapshot, interval), _read_only_database(case, directory) as db,
          forward(case, case.broker, case.broker_port) as port, httpx.Client(
              base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10,
          ) as broker):
        active = db.execute("""SELECT r.fingerprint FROM broker.admission_gate g
                               JOIN broker.runtime_revision r ON r.revision = g.runtime_revision WHERE g.id""").fetchone()
        assert active == {"fingerprint": models.runtime_fingerprint}, "격리 브로커 활성 runtime이 승인된 서명 후보와 다릅니다"
        baseline = _ledger(case)
        group = _group(db, case.group)
        assert baseline["pending"] == 0 and group == {"generation": baseline["generation"], "fencing": False}
        with models.connect() as (client, _):
            _, since = _measurement_boundary(snapshot, profile.endpoint, snapshot().now, "vllm-metrics", gap, start=True)
            lost_job = _submit(case, directory, broker, case.interrupted_query)
            sent = _wait(lambda: _pending_call(db, lost_job, case.group), "접수 Job의 실제 모델 집행을 확인하지 못했습니다")
            lost = _receiver_call(models, sent)
            call_id, attempt = lost.binding["call_id"], lost.binding["attempt"]
            _wait(lambda: _launching_busy(snapshot, profile.endpoint, call_id, since), "강제 종료 전 상류 엔진이 비유휴여야 합니다")
            before = _terminal(models, client, lost, case.control_token_file).status_code
            assert before == 409, "강제 종료 전 수신 호출이 미종결이어야 합니다"
            assert _ledger(case, call_id)["calls"][call_id] == [[attempt, None]]
            assert _pending_call(db, lost_job, case.group) is not None
            restarted = _restart(case)
            drain_run.case = restarted

        other = LiveModels(restarted, directory)
        with other.connect() as (client, _):
            after = _terminal(other, client, lost, restarted.control_token_file).status_code
            assert after == 409, "재기동 직후 첫 제어 조회가 보류여야 합니다"
            duplicate = Call(lost.path, {
                **lost.binding, "call_id": str(uuid4()),
                "deadline": (datetime.now(UTC) + timedelta(seconds=profile.timeout_seconds)).isoformat(),
            }, lost.content, lost.credential)
            _blocked(other, client, lost)
            _blocked(other, client, duplicate)
            after_boot = _ledger(restarted, call_id, duplicate.binding["call_id"])
            assert after_boot["calls"] == {call_id: [[attempt, None]], duplicate.binding["call_id"]: []}
            assert (after_boot["count"], after_boot["generation"]) == (baseline["count"] + 1, group["generation"])
            _call_trace(snapshot(), profile.endpoint, call_id, since)

            def uncertain():
                row, = _call_rows(db, lost_job, case.group)
                assert row["released_at"] is None, "배출 증거 전 브로커 반환이 발생했습니다"
                return row["state"] == "UNCERTAIN"

            _wait(uncertain, "관측 상실 호출이 브로커 보류에 도달하지 못했습니다")
            proof = _pool_drained(other, client, lost, restarted.control_token_file)
            timeline, trace, residual = _disconnect_trace(snapshot, profile.endpoint, call_id, since, gap)
            _require_drained_window(timeline, trace, proof, interval)
            held, = _call_rows(db, lost_job, case.group)
            already_released = held["released_at"] is not None
            assert not already_released, "증거 전 정원 반환 또는 승인되지 않은 자동 대사가 발생했습니다"

            first_summary = _reconcile(restarted)
            assert first_summary["released"] == 1 and first_summary["held"] == []
            first, = _call_rows(db, lost_job, case.group)
            assert first["attempt"] == attempt and first["state"] == "COMPLETED" and first["receipt"] == proof
            assert first["released_at"] is not None and first["committed_at"] is not None
            assert first["released_at"] <= first["committed_at"]
            assert not first["published"]
            assert _group(db, case.group) == group
            second_summary = _reconcile(restarted)
            assert second_summary["released"] == 0
            repeated, = _call_rows(db, lost_job, case.group)
            _validate_recovery({
                "before_stop": before, "after_boot": after, "outcome": proof["body"]["outcome"],
                "already_released": already_released, "evidence_at": proof_time(proof["body"]["observed_at"]),
                "first_release": first["released_at"], "repeat_release": repeated["released_at"],
            }, gap)
            assert not repeated["published"] and _group(db, case.group) == group
            assert _ledger(restarted, call_id) == {
                "generation": group["generation"], "count": baseline["count"] + 1, "pending": 0,
                "calls": {call_id: [[attempt, proof]]},
            }
            _call_trace(snapshot(), profile.endpoint, call_id, since)
            reservation = db.execute(
                "SELECT slot, released_at FROM broker.reservation WHERE job_id = %s", (lost_job,),
            ).fetchone()
            assert reservation is not None

            probes = {profile.endpoint: "vllm-metrics", embedding.endpoint: "llama-slots"}
            next_boundary = snapshot().now
            next_starts = {
                endpoint: _measurement_boundary(snapshot, endpoint, next_boundary, probe, gap, start=True)[1]
                for endpoint, probe in probes.items()
            }
            next_since = min(next_starts.values())
            next_job = _submit(case, directory, broker, case.following_query)
            assert next_job != lost_job
            _wait(lambda: _recorded_job(db, next_job), "실제 후속 Job 결과가 저장되지 않았습니다")
            following, = _call_rows(db, next_job, case.group)
            new_call = str(following["call_id"])
            assert new_call != call_id and following["state"] == "COMPLETED" and following["published"]
            assert following["generation"] == first["generation"] and following["consumed_at"] >= first["released_at"]
            verify_proof(models.group.controller_key, following["receipt"], {
                **_binding(following), "kind": "terminal", "sealed": True, "state": "ended", "outcome": "completed",
            })
            following_rows = db.execute(
                "SELECT call_id, endpoint, consumed_at FROM broker.model_call WHERE job_id = %s", (next_job,),
            ).fetchall()
            following_ids = {str(row["call_id"]) for row in following_rows}
            active_endpoints = {row["endpoint"] for row in following_rows if row["consumed_at"] is not None}
            if active_endpoints - probes.keys():
                _inconclusive("후속 Job이 사전 측정 경계를 확보하지 않은 엔진을 사용했습니다")
            after_job = snapshot().now
            for endpoint, probe in probes.items():
                if endpoint in active_endpoints or probe == "llama-slots":
                    endpoint_ids = {str(row["call_id"]) for row in following_rows
                                    if row["endpoint"] == endpoint and row["consumed_at"] is not None}
                    final_timeline, end = _measurement_boundary(snapshot, endpoint, after_job, probe, gap)
                    if any(event.call_id not in following_ids and event.endpoint != embedding.endpoint
                           for event in final_timeline.events
                           if next_since <= event.at <= end):
                        _inconclusive("별도 Job 확인 구간에 시험 밖 프록시 송신이 있습니다")
                    measured = _measurement_trace(
                        final_timeline, endpoint, next_starts[endpoint], end, endpoint_ids, gap, single_endpoint=False,
                    )
                    if "first_decode_at" in measured:
                        record_property("bge_decode_timing", {
                            "sent": measured["sent"],
                            "first_decode_at": measured["first_decode_at"],
                            "decode_upper_seconds": measured["decode_upper_seconds"],
                        })
            final_timeline = snapshot()
            next_trace = _call_trace(final_timeline, following["endpoint"], new_call, next_since, single=False)
            assert next_trace["header_status"] == 200 and "body_end" in next_trace
            assert [event.kind for event in final_timeline.events if event.call_id == call_id].count("sent") == 1
            final_ledger = _ledger(restarted, call_id, new_call)
            assert final_ledger["calls"][call_id] == [[attempt, proof]]
            assert final_ledger["calls"][new_call] == [[following["attempt"], following["receipt"]]]
            assert final_ledger["generation"] == group["generation"] and final_ledger["pending"] == 0
            assert _group(db, case.group) == group
        for key, value in {
            "candidate_digest": case.candidate_digest, "recorder_run": timeline.run_id, "lost_job": str(lost_job),
            "lost_call": call_id, "attempt": attempt, "generation": group["generation"],
            "receiver_pod_uid": restarted.receiver.uid, "disconnect_at": trace["disconnect"],
            "residual_upper_seconds": residual, "drain_interval_seconds": interval,
            "reconcile_interval_seconds": case.reconcile_interval_seconds, "reconcile_commit_at": first["committed_at"],
            "first_release_at": first["released_at"], "job_reservation": reservation,
            "next_job": str(next_job), "next_call": new_call,
        }.items():
            record_property(key, value)
