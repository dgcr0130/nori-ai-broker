import argparse
import json
import os
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Annotated, Generic, Literal, TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from nori_ai_broker.json_codec import read_json
from nori_ai_broker.knowledge.documents import DocumentError, validate_document
from nori_ai_broker.knowledge.search import normalize, validate_vector


def safe_json(path):
    return json.loads(Path(path).read_text("utf-8"))


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n", "utf-8", newline="\n")


def build_input(corpus_path, query_path, root):
    documents, rejected = [], []
    for record in safe_json(corpus_path):
        bucket, key = record["bucket"], record["objectKey"]
        raw = (Path(root) / bucket / key).read_bytes()
        assert sha256(raw).hexdigest() == record["revision"], key
        prefix = key.rsplit("/", 1)[0] + "/"
        try:
            parsed = validate_document(raw, prefix=prefix)
        except DocumentError as failure:
            rejected.append({"objectKey": key, "reason": failure.reason, "line": failure.line})
            continue
        parents = [{
            "section": parent.section, "lineFrom": parent.line_from, "lineTo": parent.line_to,
            "body": parent.body, "children": [
                {"lineFrom": child.line_from, "lineTo": child.line_to, "body": child.body}
                for child in parent.children
            ],
        } for parent in parsed.parents]
        documents.append({**record, "title": parsed.title, "parents": parents})
    return {
        "documents": documents, "queries": safe_json(query_path), "rejected": rejected,
        "warmup": 5, "repeats": 12, "parents": 24, "keywordWeight": 0.4, "identifierWeight": 1.0, "minCosine": 0.35,
    }


def _percentile(values):
    return sorted(values)[(95 * len(values) + 99) // 100 - 1] if values else None


Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Millis = Annotated[int, Field(ge=0)]


class TraceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, allow_inf_nan=False)


class Interval(TraceModel):
    start_ms: Millis
    end_ms: Millis

    @model_validator(mode="after")
    def chronological(self):
        if self.end_ms < self.start_ms:
            raise ValueError("측정 구간의 종료가 시작보다 이릅니다")
        return self


class DeviceInterval(Interval):
    device: str


class RunConditions(TraceModel):
    broker_image: Digest
    host_image: Digest
    widget: Digest
    model_profiles: Digest
    authority: Digest
    facts_and_corpus: Digest
    budgets_and_capacity: Digest
    arrival_and_background_load: Digest
    clock_and_grading: Digest


class QuestionTrace(TraceModel):
    case_id: str
    job_id: str | None
    system: str
    request_digest: Digest
    permissions_digest: Digest
    context_digest: Digest
    arrival_offset_ms: Millis
    arrived_ms: Millis
    accepted_ms: Millis | None
    deadline_ms: Millis
    widget_ms: Millis | None
    expected_answerable: bool
    facts_and_sources_correct: bool
    justified_nonanswer_correct: bool
    access_violation: bool
    outcome: Literal["displayed", "rejected", "failed", "timed_out"]
    stages: dict[str, list[Interval]]
    prompt_tokens: Annotated[int, Field(ge=0)]
    completion_tokens: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def coherent(self):
        if (
            self.arrived_ms > self.deadline_ms
            or (self.accepted_ms is None) != (self.job_id is None)
            or (self.accepted_ms is not None and not self.arrived_ms <= self.accepted_ms <= self.deadline_ms)
            or (self.widget_ms is not None and (self.accepted_ms is None or self.widget_ms < self.accepted_ms))
            or (self.outcome == "displayed" and self.widget_ms is None)
            or (self.outcome == "rejected" and self.accepted_ms is not None)
        ):
            raise ValueError("접수·종결·위젯 표시의 실제 관측 순서가 맞지 않습니다")
        return self

    @property
    def timely_display(self):
        return self.outcome == "displayed" and self.widget_ms <= self.deadline_ms

    @property
    def complete(self):
        return self.expected_answerable and self.timely_display and self.facts_and_sources_correct

    def matching_input(self):
        return (self.case_id, self.system, self.request_digest, self.permissions_digest,
                self.context_digest, self.arrival_offset_ms, self.expected_answerable)


class RunTrace(Interval):
    run_id: str
    conditions: RunConditions
    source_digests: dict[Literal["widget", "broker", "server", "grading", "resources"], Digest]
    questions: Annotated[list[QuestionTrace], Field(min_length=1)]
    accelerator_basis: Literal["actual", "reservation"]
    accelerator: list[DeviceInterval]
    cpu_peak_cores: Annotated[float, Field(ge=0)]
    cpu_mean_cores: Annotated[float, Field(ge=0)]
    memory_peak_bytes: Annotated[int, Field(ge=0)]
    memory_mean_bytes: Annotated[int, Field(ge=0)]


RunT = TypeVar("RunT", bound=RunTrace)


class TracePair(TraceModel, Generic[RunT]):
    baseline: RunT
    candidate: RunT


class ComparisonTrace(TraceModel, Generic[RunT]):
    arrival_tolerance_ms: Millis
    p95_targets_ms: dict[str, Millis]
    pairs: Annotated[list[TracePair[RunT]], Field(min_length=2)]


def approved_trace(variable, trace_type):
    import pytest

    path = os.getenv(variable)
    if not path:
        pytest.skip(f"{variable} 미지정 · 별도 승인한 실측 트레이스가 필요합니다")
    expected = os.getenv(f"{variable}_SHA256")
    try:
        data = Path(path).read_bytes()
        if sha256(data).hexdigest() != expected:
            raise ValueError
        return trace_type.model_validate(read_json(data))
    except (OSError, ValueError, RecursionError):
        pytest.fail(f"{variable}의 고정 SHA-256 또는 실측 입력 계약을 확인해 주세요", pytrace=False)


def validate_pairs(trace):
    runs = [run for pair in trace.pairs for run in (pair.baseline, pair.candidate)]
    timeline = sorted(runs, key=lambda run: run.start_ms)
    assert len({run.run_id for run in runs}) == len(runs)
    assert all(first.end_ms <= second.start_ms for first, second in zip(timeline, timeline[1:]))
    assert all(run.conditions == runs[0].conditions and run.accelerator_basis == runs[0].accelerator_basis for run in runs)
    job_ids = [item.job_id for run in runs for item in run.questions if item.job_id is not None]
    assert len(set(job_ids)) == len(job_ids) and all(job_ids), "서로 다른 시행은 독립 Job을 사용해야 합니다"
    reference = [item.matching_input() for item in runs[0].questions]
    assert len({item[0] for item in reference}) == len(reference)
    assert set(trace.p95_targets_ms).issubset({item[1] for item in reference})
    for run in runs:
        assert run.end_ms - run.start_ms == runs[0].end_ms - runs[0].start_ms > 0
        assert [item.matching_input() for item in run.questions] == reference
        assert set(run.source_digests) == {"widget", "broker", "server", "grading", "resources"}
        actual_arrivals = [item.arrived_ms for item in run.questions]
        assert actual_arrivals == sorted(actual_arrivals)
        assert all(
            run.start_ms <= item.arrived_ms <= item.deadline_ms <= run.end_ms
            and (item.widget_ms is None or item.widget_ms <= run.end_ms)
            and abs(item.arrived_ms - run.start_ms - item.arrival_offset_ms) <= trace.arrival_tolerance_ms
            and all(item.arrived_ms <= span.start_ms <= span.end_ms <= run.end_ms
                    for spans in item.stages.values() for span in spans)
            for item in run.questions
        )
        assert run.cpu_mean_cores <= run.cpu_peak_cores and run.memory_mean_bytes <= run.memory_peak_bytes
        assert all(run.start_ms <= span.start_ms < span.end_ms <= run.end_ms for span in run.accelerator)
    for pair in trace.pairs:
        assert all(abs((before.arrived_ms - pair.baseline.start_ms) - (after.arrived_ms - pair.candidate.start_ms))
                   <= trace.arrival_tolerance_ms
                   for before, after in zip(pair.baseline.questions, pair.candidate.questions, strict=True))
    return runs


def _occupied_ms(intervals):
    by_device = defaultdict(list)
    for span in intervals:
        by_device[span.device].append((span.start_ms, span.end_ms))
    total = 0
    for spans in by_device.values():
        end = 0
        for begin, finish in sorted(spans):
            total += max(0, finish - max(end, begin))
            end = max(finish, end)
    return total


def _question_metrics(questions):
    stage_values = defaultdict(list)
    for question in questions:
        for stage, spans in question.stages.items():
            stage_values[stage].extend(span.end_ms - span.start_ms for span in spans)
    widget = [item.widget_ms - item.accepted_ms for item in questions if item.widget_ms is not None]
    correct = sum(item.complete for item in questions)
    return {
        "requests": len(questions), "answerable": sum(item.expected_answerable for item in questions),
        "admitted": sum(item.accepted_ms is not None for item in questions),
        "not_completed_in_time": sum(not item.timely_display for item in questions),
        "access_violations": sum(item.access_violation for item in questions),
        "correct_nonanswers": sum(not item.expected_answerable and item.timely_display and item.justified_nonanswer_correct
                                  for item in questions),
        "outcomes": dict(Counter(item.outcome for item in questions)),
        "widget": {"samples": len(widget), "p95_ms": _percentile(widget)},
        "stages": {stage: {"samples": len(values), "p95_ms": _percentile(values)} for stage, values in stage_values.items()},
        "tokens": {"prompt": sum(item.prompt_tokens for item in questions),
                   "completion": sum(item.completion_tokens for item in questions)},
        "correct_completions": correct,
    }


def summarize_run(run):
    systems = sorted({question.system for question in run.questions})
    overall = _question_metrics(run.questions)
    device_time = _occupied_ms(run.accelerator)
    complete = overall["correct_completions"]
    return {
        "run_id": run.run_id, "overall": overall, "accelerator_basis": run.accelerator_basis,
        "accelerator_ms": device_time, "accelerator_ms_per_correct": device_time / complete if complete else None,
        "cpu_peak_cores": run.cpu_peak_cores, "cpu_mean_cores": run.cpu_mean_cores,
        "memory_peak_bytes": run.memory_peak_bytes, "memory_mean_bytes": run.memory_mean_bytes,
        "systems": {system: _question_metrics([question for question in run.questions if question.system == system])
                    for system in systems},
    }


def comparison_report(trace):
    results = []
    for pair in trace.pairs:
        base = summarize_run(pair.baseline)
        candidate = summarize_run(pair.candidate)
        first, next_ = base["overall"], candidate["overall"]
        counts = ("correct_completions", "correct_nonanswers")
        latency = [(system, stats["widget"]["p95_ms"], candidate["systems"][system]["widget"]["p95_ms"])
                   for system, stats in base["systems"].items()]
        cost_a, cost_b = base["accelerator_ms_per_correct"], candidate["accelerator_ms_per_correct"]
        eligible = (
            cost_a is not None and cost_b is not None and base["accelerator_ms"] > 0 and candidate["accelerator_ms"] > 0
            and first["access_violations"] == next_["access_violations"] == 0
            and all(candidate["systems"][s][name] >= base["systems"][s][name]
                    for s in base["systems"] for name in counts)
            and all(before is not None and after is not None and after <= trace.p95_targets_ms.get(system, before)
                    for system, before, after in latency)
        )
        dominates = eligible and cost_b <= cost_a and all(after <= before for _, before, after in latency)
        improved = dominates and (
            cost_b < cost_a or next_["correct_completions"] > first["correct_completions"]
            or any(after < before for _, before, after in latency)
        )
        results.append({"baseline": base, "candidate": candidate, "eligible": eligible, "dominates": dominates,
                        "strictly_improved": improved})
    return {"pairs": results, "efficiency_advantage": all(item["dominates"] for item in results)
            and any(item["strictly_improved"] for item in results)}


def embed(fixture, url, model, space, batch_size):
    docs = [(child, f"{doc['title']} > {parent['section']}\n{child['body']}")
            for doc in fixture["documents"] for parent in doc["parents"] for child in parent["children"]]
    queries = [(query, normalize(query["text"])) for query in fixture["queries"]]
    sent, tokens = {}, {}
    with httpx.Client(base_url=url.rstrip("/") + "/", timeout=180.0, trust_env=False) as client:
        def run(rows, batch):
            timings = []
            usage = 0
            for start in range(0, len(rows), batch):
                subset = rows[start:start + batch]
                started = perf_counter()
                result = client.post("embeddings", json={"model": model, "input": [text for _, text in subset],
                                                         "encoding_format": "float"})
                result.raise_for_status()
                response = result.json()
                data = sorted(response["data"], key=lambda item: item["index"])
                assert len(data) == len(subset)
                for index, ((row, _), embedded) in enumerate(zip(subset, data, strict=True)):
                    assert index == embedded["index"]
                    validate_vector(embedded["embedding"], 1024)
                    row["vector"] = embedded["embedding"]
                timings.append((perf_counter() - started) * 1_000)
                usage += response.get("usage", {}).get("prompt_tokens", 0)
            return timings, usage

        run(queries[:fixture["warmup"]], 1)
        sent["ingest"], tokens["ingest"] = run(docs, batch_size)
        # 한 문서의 갱신 배치를 두 CPU 배포본에서 같은 순서로 재현합니다.
        first_doc = fixture["documents"][0]
        changed = [(dict(child), text + " 확인") for child, text in
                   docs[:sum(len(parent["children"]) for parent in first_doc["parents"])]]
        sent["update"], tokens["update"] = run(changed, batch_size)
        sent["query"], tokens["query"] = run(queries, 1)
        for _ in range(fixture["repeats"] - 1):
            values, used = run(queries, 1)
            sent["query"].extend(values)
            tokens["query"] += used
    fixture["space"] = space
    fixture["embedding"] = {
        "model": model, "batchSize": batch_size, "documents": len(docs), "queries": len(queries),
        "metrics": {name: {"calls": len(values), "p95Ms": _percentile(values), "elapsedMs": sum(values),
                           "tokens": tokens[name]} for name, values in sent.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "embed"))
    parser.add_argument("--output", required=True)
    parser.add_argument("--corpus")
    parser.add_argument("--queries")
    parser.add_argument("--root")
    parser.add_argument("--input")
    parser.add_argument("--url")
    parser.add_argument("--model")
    parser.add_argument("--space")
    parser.add_argument("--batch-size", type=int, default=8)
    args = parser.parse_args()
    if args.action == "prepare":
        fixture = build_input(args.corpus, args.queries, args.root)
    else:
        fixture = safe_json(args.input)
        embed(fixture, args.url, args.model, args.space, args.batch_size)
    write_json(args.output, fixture)
