"""승인된 실제 위젯·업무 호출 트레이스로 순차와 허용 병렬을 대조합니다.

NORI_BROKER_WORKFLOW_TRACE와 그 _SHA256에 고정 JSON과 해시를 지정합니다.
문항별 준비한 DAG, 범위·입력 지문, 양쪽 실제 원격 호출 ID·시각과 DB 확정 시각,
분리된 반복, 위젯 표시 및 독립 채점의 원본 지문을 포함합니다.
"""

import json
from itertools import combinations
from typing import Annotated, Literal

from pydantic import Field

from _comparison import (
    ComparisonTrace, Digest, Interval, Millis, RunTrace, TraceModel, approved_trace, comparison_report, validate_pairs,
)


class BranchPlan(TraceModel):
    branch_id: str
    stage: Literal["host", "search", "model"]
    depends_on: list[str]
    request_digest: Digest
    scope_digest: Digest


class CasePlan(TraceModel):
    branches: list[BranchPlan]
    parallel_pairs: list[Annotated[list[str], Field(min_length=2, max_length=2)]]


class BranchCall(Interval):
    call_id: str
    branch_id: str
    request_digest: Digest
    authorized_scope: Digest
    committed_ms: Millis | None


class WorkflowRun(RunTrace):
    workflow: Literal["serial", "parallel"]
    branches_by_case: dict[str, list[BranchCall]]


class WorkflowTrace(ComparisonTrace[WorkflowRun]):
    plan: dict[str, CasePlan]


def _branch_plan(plan):
    branches = {branch.branch_id: branch for branch in plan.branches}
    assert len(branches) == len(plan.branches)
    for branch in branches.values():
        needs = set(branch.depends_on)
        assert needs.issubset(branches) and branch.branch_id not in needs and len(needs) == len(branch.depends_on)
    parents = {}
    pending = dict(branches)
    while pending:
        ready = {name for name, branch in pending.items() if set(branch.depends_on).issubset(parents)}
        assert ready, "승인된 분기 DAG가 순환합니다"
        for name in ready:
            parents[name] = set(pending[name].depends_on)
            for dependency in pending[name].depends_on:
                parents[name].update(parents[dependency])
            del pending[name]
    allowed = {frozenset(pair) for pair in plan.parallel_pairs}
    assert len(allowed) == len(plan.parallel_pairs)
    for pair in allowed:
        assert len(pair) == 2 and pair.issubset(branches)
        left, right = pair
        assert left not in parents[right] and right not in parents[left], "의존 분기를 병렬로 승인할 수 없습니다"
    return branches, allowed


def _verify_branches(run, question, planned, previously_seen):
    branches, allowed = _branch_plan(planned)
    received = run.branches_by_case[question.case_id]
    calls = {call.branch_id: call for call in received}
    assert len(calls) == len(received) and set(calls).issubset(branches)
    if question.complete:
        assert set(calls) == set(branches)
    intervals = {}
    for branch_id, call in calls.items():
        plan = branches[branch_id]
        assert call.call_id not in previously_seen and call.call_id
        previously_seen.add(call.call_id)
        assert call.request_digest == plan.request_digest and call.authorized_scope == plan.scope_digest
        assert question.accepted_ms is not None and question.accepted_ms <= call.start_ms <= question.deadline_ms
        assert call.start_ms < call.end_ms <= run.end_ms
        if call.committed_ms is not None:
            assert call.end_ms <= call.committed_ms <= run.end_ms
        if question.complete:
            assert call.committed_ms is not None and call.committed_ms <= question.widget_ms
        intervals.setdefault(plan.stage, []).append((call.start_ms, call.end_ms))
        for dependency in plan.depends_on:
            prior = calls.get(dependency)
            assert prior and prior.committed_ms is not None and prior.committed_ms <= call.start_ms, (
                "의존 분기는 선행 결과를 DB에서 확정한 뒤 송신해야 합니다"
            )
    for stage, spans in intervals.items():
        recorded = {(span.start_ms, span.end_ms) for span in question.stages.get(stage, [])}
        assert set(spans).issubset(recorded), "단계 p95 자료가 실제 분기 호출 구간을 누락했습니다"
    overlaps = set()
    for first, second in combinations(calls.values(), 2):
        if max(first.start_ms, second.start_ms) < min(first.end_ms, second.end_ms):
            pair = frozenset((first.branch_id, second.branch_id))
            assert run.workflow == "parallel" and pair in allowed, "승인 범위 밖의 분기 호출이 중첩되었습니다"
            overlaps.add(pair)
    return overlaps


def test_actual_widget_workflow_respects_dependencies_and_compares_efficiency(record_property):
    trace = approved_trace("NORI_BROKER_WORKFLOW_TRACE", WorkflowTrace)
    runs = validate_pairs(trace)
    assert set(trace.plan) == {question.case_id for question in runs[0].questions}
    assert any(branch.depends_on for plan in trace.plan.values() for branch in plan.branches)
    previously_seen = set()
    overlap_counts = {}
    for pair in trace.pairs:
        assert pair.baseline.workflow == "serial" and pair.candidate.workflow == "parallel"
    for run in runs:
        assert set(run.branches_by_case) == set(trace.plan)
        observed_parallel = False
        observed_dependency = False
        measured_overlaps = 0
        for question in run.questions:
            plan = trace.plan[question.case_id]
            overlaps = _verify_branches(run, question, plan, previously_seen)
            measured_overlaps += len(overlaps)
            observed_parallel |= bool(overlaps) and question.complete
            observed_dependency |= question.complete and any(branch.depends_on for branch in plan.branches)
        assert observed_dependency, "반복에서 실제 의존 분기의 DB 확정과 위젯 완료를 함께 확인해야 합니다"
        if run.workflow == "parallel":
            assert observed_parallel, "허용 병렬에서 실제 원격 실행의 중첩과 위젯 완료를 관측해야 합니다"
        overlap_counts[run.run_id] = measured_overlaps
    report = comparison_report(trace)
    report["observed_parallel_branch_pairs"] = overlap_counts
    record_property("workflow_comparison", json.dumps(report, sort_keys=True))
    assert all(not question.access_violation for run in runs for question in run.questions)
