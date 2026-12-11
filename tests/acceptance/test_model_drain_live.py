"""승인된 후보 A와 독립 상류 계측기로 성공 헤더·관측 상실·대사 반환을 실측합니다.

NORI_BROKER_LIVE_DRAIN_CONFIG는 승인된 격리 클러스터의 수신기·브로커·제어·DB 및 계측기를 고정합니다.
두 실측은 수신기를 강제 종료하고 같은 digest·PVC를 쓰는 새 Pod를 확인합니다.
"""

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
    AcceptanceConfig, Call, DrainTimeline, ImageDigest, KubeName, LiveModels, Pod, Port, RecorderTarget, Target,
    Uid, approved, forward, kubectl, read_input, verify_pod,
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


def _continuous(samples, max_gap):
    assert all(load is not None for _, load in samples), "배출 조회 실패로 유효한 엔진 표본이 없습니다"
    assert all(0 < right[0] - left[0] <= max_gap for left, right in zip(samples, samples[1:])), (
        "엔진 표본 공백이 허용 간격을 넘었습니다"
    )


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


def _wait(observe, message, seconds=SETTLE_SECONDS, *, pause=0.05):
    until = monotonic() + seconds
    while monotonic() < until:
        if evidence := observe():
            return evidence
        sleep(pause)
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


def _idle(timeline, endpoint, since, expected, gap):
    samples = _sample_rows(timeline, endpoint, since, expected)
    if len(samples) < 2 or samples[-2][1] != 0 or samples[-1][1] != 0:
        return None
    assert timeline.now - samples[-1][0] <= gap, "최근 배출 표본이 유실되었습니다"
    assert 0 < samples[-1][0] - samples[-2][0] <= gap, "유휴 표본 사이의 간격이 허용 범위를 넘었습니다"
    return samples[-1][0]


def _call_trace(timeline, endpoint, call_id, since, *, single=True):
    events = [entry for entry in timeline.events if entry.at >= since]
    if single:
        assert all(entry.call_id == call_id and entry.endpoint == endpoint for entry in events), "격리 구간에 외부 송신이 있습니다"
    items = [entry for entry in events if entry.call_id == call_id]
    kinds = [entry.kind for entry in items]
    assert len(set(kinds)) == len(kinds) and "failed" not in kinds, "같은 바인딩의 중복 송신 또는 프록시 오류입니다"
    result = {entry.kind: entry.at for entry in items}
    result["header_status"] = next((entry.status for entry in items if entry.kind == "headers"), None)
    result["samples"] = _sample_rows(timeline, endpoint, since, {"vllm-metrics"})
    return result


def _launching_busy(snapshot, endpoint, call_id, since):
    trace = _call_trace(snapshot(), endpoint, call_id, since)
    sent = trace.get("sent")
    return sent is not None and any(at > sent and load is not None and load > 0 for at, load in trace["samples"])


def _disconnect_trace(snapshot, endpoint, call_id, since, gap):
    def observed():
        timeline = snapshot()
        trace = _call_trace(timeline, endpoint, call_id, since)
        disconnect = trace.get("disconnect")
        if disconnect is not None and len([at for at, _ in trace["samples"] if at >= disconnect]) >= 2:
            # 연속 유휴가 관측될 때까지 동일 프로세스의 표본을 사용합니다.
            if [load for _, load in trace["samples"][-2:]] == [0, 0]:
                return timeline, trace
        return None

    timeline, trace = _wait(observed, "연결 종료 후 같은 계측기의 연속 유휴 표본이 없습니다")
    return timeline, trace, _validate_disconnect(trace, gap)


def test_non_streaming_headers_follow_engine_completion(drain_run, record_property):
    case, directory = drain_run.case, drain_run.directory
    models = LiveModels(case, directory)
    profile, embedding = models.profile("classification"), models.profile("query_embedding")
    gap = case.recorder.max_poll_gap_seconds
    upper_bounds = []
    with _recorder(case) as (snapshot, interval), models.connect() as (client, _):
        for prompt in case.header_prompts:
            since = snapshot().now
            _wait(lambda: _idle(snapshot(), profile.endpoint, since, {"vllm-metrics"}, gap), "시작 전 유휴가 두 번 필요합니다")
            path, payload, _ = profile.prepare({"text": prompt})
            call = models.call(profile, path, payload)
            _, proof = models.infer(client, call, profile.timeout_seconds)
            assert proof["body"]["outcome"] == "completed" and proof["body"]["upstream_status"] == 200
            _wait(
                lambda: _call_trace(snapshot(), profile.endpoint, call.binding["call_id"], since).get("body_end"),
                "독립 계측기의 응답 본문 종료 시각이 없습니다",
            )
            timeline = snapshot()
            _wait(
                lambda: _idle(snapshot(), profile.endpoint, timeline.now, {"vllm-metrics"}, gap),
                "헤더·본문 종료 뒤 표본이 이어지지 않았습니다",
            )
            trace = _call_trace(snapshot(), profile.endpoint, call.binding["call_id"], since)
            first_busy, upper = _validate_headers(trace, gap)
            upper_bounds.append(upper)
            record_property("header_timing", {
                "call": call.binding["call_id"], "sent": trace["sent"], "headers": trace["headers"],
                "body_end": trace["body_end"], "first_busy_after_send": first_busy, "preprocessing_upper": upper,
            })
        assert interval >= max(upper_bounds), "배출 주기 D가 지표에 잡히지 않은 전처리 구간의 상한보다 짧습니다"
        record_property("preprocessing_upper_seconds", max(upper_bounds))
        record_property("drain_interval_seconds", interval)
        bge_since = snapshot().now
        _wait(lambda: _idle(snapshot(), embedding.endpoint, bge_since, {"llama-metrics", "llama-slots"}, gap),
              "BGE Bearer 배출 조회에서 유휴 지표·슬롯 표본을 확인하지 못했습니다")
        record_property("bge_probe", next(
            sample.probe for sample in snapshot().samples if sample.endpoint == embedding.endpoint and sample.at >= bge_since
        ))

        since = snapshot().now
        _wait(lambda: _idle(snapshot(), profile.endpoint, since, {"vllm-metrics"}, gap), "분리 시험 전 유휴가 필요합니다")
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
    profile = models.profile("classification")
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
            since = snapshot().now
            _wait(lambda: _idle(snapshot(), profile.endpoint, since, {"vllm-metrics"}, gap), "접수 전 엔진 유휴가 필요합니다")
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

            next_since = snapshot().now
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
            final_timeline = snapshot()
            next_trace = _call_trace(final_timeline, following["endpoint"], new_call, next_since, single=False)
            assert next_trace["header_status"] == 200 and "body_end" in next_trace
            following_ids = {str(row["call_id"]) for row in db.execute(
                "SELECT call_id FROM broker.model_call WHERE job_id = %s", (next_job,),
            ).fetchall()}
            assert all(event.call_id in following_ids for event in final_timeline.events if event.at >= next_since), (
                "별도 Job 확인 구간에 외부 송신이 있습니다"
            )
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
