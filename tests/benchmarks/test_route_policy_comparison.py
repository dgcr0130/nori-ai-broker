"""실측 TC 라우팅 비교를 판정합니다.

NORI_BROKER_ROUTE_TRACE와 그 _SHA256에는 승인된 비교 JSON과 고정 해시를
지정합니다. 서버별 동일 입력 사전 실행, 두 정책 반복, 각 시점의 후보·점유·
관측 상태, 서버 실행과 위젯 표시의 원본 지문을 포함합니다.
"""

import json
from collections import Counter, defaultdict
from fractions import Fraction
from math import isclose
from statistics import median
from typing import Annotated, Literal

from pydantic import Field

from _comparison import (
    ComparisonTrace, Digest, Interval, Millis, RunTrace, TraceModel, _percentile, approved_trace, comparison_report,
    validate_pairs,
)

Role = Literal["classification", "writing"]
Policy = Literal["utilization", "estimated_completion"]


class ModelServer(TraceModel):
    host: str
    endpoint: str
    pool: str
    physical_group: str
    model_revision: Digest
    role_profiles: dict[Role, Digest]


class CalibrationCall(Interval):
    call_id: str
    request_digest: Digest
    output_tokens: Annotated[int, Field(gt=0)]


class Observation(TraceModel):
    observed_ms: Millis
    samples: Annotated[int, Field(gt=0)]
    estimated_ms: Annotated[float, Field(gt=0)]


class Candidate(TraceModel):
    profile: str
    server: str
    used: Annotated[list[Millis], Field(min_length=3, max_length=3)]
    limits: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=3, max_length=3)]
    last_turn: Millis
    observation: Observation | None

    @property
    def utilization(self):
        return max(Fraction(used, limit) for used, limit in zip(self.used, self.limits, strict=True))


class RouteDecision(TraceModel):
    call_id: str
    job_id: str
    role: Role
    selected_ms: Millis
    selected_profile: str
    selected_endpoint: str
    selected_pool: str
    selected_group: str
    selected_utilization: Annotated[float, Field(ge=0, lt=1)]
    effective_policy: Policy
    eligible: Annotated[list[Candidate], Field(min_length=1)]
    server_received_count: Literal[0, 1]
    server_interval: Interval | None


class RouteRun(RunTrace):
    policy: Policy
    observation_gap: Interval
    decisions: Annotated[list[RouteDecision], Field(min_length=1)]


class RouteTrace(ComparisonTrace[RouteRun]):
    servers: Annotated[dict[str, ModelServer], Field(min_length=2, max_length=2)]
    calibration: dict[Role, dict[str, Annotated[list[CalibrationCall], Field(min_length=2)]]]
    minimum_speed_gap_ms: Annotated[int, Field(gt=0)]
    freshness_ms: Annotated[int, Field(gt=0)]
    minimum_samples: Annotated[int, Field(gt=0)]


def _verify_calibration(trace, run_start):
    first, second = trace.servers.values()
    roles = {"classification", "writing"}
    assert set(trace.calibration) == set(first.role_profiles) == roles
    assert first.model_revision == second.model_revision and first.role_profiles == second.role_profiles
    for boundary in ("host", "endpoint", "pool", "physical_group"):
        assert getattr(first, boundary) != getattr(second, boundary), "별도 물리 서버 두 대의 실행 근거가 필요합니다"
    call_ids = set()
    tokens = {}
    for role, sources in trace.calibration.items():
        assert set(sources) == set(trace.servers)
        flattened = [call for calls in sources.values() for call in calls]
        assert len({call.request_digest for call in flattened}) == 1, "서버별 사전 부하는 같은 입력이어야 합니다"
        for call in flattened:
            assert call.start_ms < call.end_ms <= run_start and call.call_id not in call_ids
            call_ids.add(call.call_id)
        durations = [median(call.end_ms - call.start_ms for call in calls) for calls in sources.values()]
        assert abs(durations[0] - durations[1]) >= trace.minimum_speed_gap_ms
        tokens[role] = median(call.output_tokens for call in flattened)
    assert tokens["classification"] < tokens["writing"], "실측 사전 부하에서 짧은 분류와 긴 작성을 확인할 수 없습니다"
    return call_ids


def _routing_choice(trace, run, decision):
    assert len({item.profile for item in decision.eligible}) == len(decision.eligible)
    assert len({item.server for item in decision.eligible}) == len(decision.eligible)
    for item in decision.eligible:
        assert item.server in trace.servers and item.utilization < 1, "선택 후보가 한도 또는 등록을 벗어났습니다"
        assert item.observation is None or item.observation.observed_ms <= decision.selected_ms
    fresh = all(
        item.observation is not None and item.observation.samples >= trace.minimum_samples
        and decision.selected_ms - item.observation.observed_ms <= trace.freshness_ms
        for item in decision.eligible
    )
    estimated = run.policy == "estimated_completion" and fresh
    expected_policy = "estimated_completion" if estimated else "utilization"
    assert decision.effective_policy == expected_policy, "관측 유실 또는 만료 후 기준 점유율로 복귀해야 합니다"
    chosen = min(
        decision.eligible,
        key=lambda item: (item.observation.estimated_ms if estimated else item.utilization, item.last_turn, item.profile),
    )
    assert decision.selected_profile == chosen.profile
    server = trace.servers[chosen.server]
    assert (decision.selected_endpoint, decision.selected_pool, decision.selected_group) == (
        server.endpoint, server.pool, server.physical_group,
    )
    assert isclose(decision.selected_utilization, chosen.utilization)
    return chosen.server, estimated


def test_actual_route_policies_compare_equivalent_workloads_and_fall_back(record_property):
    trace = approved_trace("NORI_BROKER_ROUTE_TRACE", RouteTrace)
    runs = validate_pairs(trace)
    call_ids = _verify_calibration(trace, min(run.start_ms for run in runs))
    served = {"classification": set(), "writing": set()}
    gap_offsets = set()
    selection_metrics = {}
    for pair in trace.pairs:
        assert pair.baseline.policy == "utilization" and pair.candidate.policy == "estimated_completion"
    for run in runs:
        gap = run.observation_gap
        assert run.start_ms <= gap.start_ms < gap.end_ms <= run.end_ms
        gap_offsets.add((gap.start_ms - run.start_ms, gap.end_ms - run.start_ms))
        by_job = {item.job_id: item for item in run.questions if item.job_id is not None}
        used_estimates, lost_observation = False, False
        roles = set()
        durations = defaultdict(list)
        for decision in run.decisions:
            assert decision.call_id not in call_ids and decision.job_id in by_job
            call_ids.add(decision.call_id)
            question = by_job[decision.job_id]
            assert question.accepted_ms <= decision.selected_ms <= question.deadline_ms
            server, estimated = _routing_choice(trace, run, decision)
            used_estimates |= estimated and len(decision.eligible) == 2 and decision.selected_ms < gap.start_ms
            lost_observation |= (
                not estimated and len(decision.eligible) == 2 and gap.start_ms <= decision.selected_ms < gap.end_ms
            )
            interval = decision.server_interval
            assert decision.server_received_count == int(interval is not None)
            if interval:
                assert decision.selected_ms <= interval.start_ms < interval.end_ms <= run.end_ms
                if question.complete:
                    assert interval.end_ms <= question.widget_ms
                served[decision.role].add(server)
                roles.add(decision.role)
                durations[(decision.selected_endpoint, decision.role)].append(interval.end_ms - interval.start_ms)
        assert roles == set(served), "반복마다 두 모델 역할의 실제 서버 실행이 필요합니다"
        if run.policy == "estimated_completion":
            assert used_estimates and lost_observation, "같은 반복에서 유효 ETA와 관측 유실 후 복귀를 모두 관측해야 합니다"
        selection_metrics[run.run_id] = {
            "effective_policies": dict(Counter(decision.effective_policy for decision in run.decisions)),
            "server_spans": [
                {"endpoint": endpoint, "role": role, "samples": len(values), "p95_ms": _percentile(values)}
                for (endpoint, role), values in sorted(durations.items())
            ],
        }
    assert len(gap_offsets) == 1, "관측 유실의 시작과 지속 시간도 대조군에 고정해야 합니다"
    assert all(servers == set(trace.servers) for servers in served.values())
    report = comparison_report(trace)
    report["route_decisions"] = selection_metrics
    record_property("route_comparison", json.dumps(report, sort_keys=True))
    assert all(not question.access_violation for run in runs for question in run.questions)
