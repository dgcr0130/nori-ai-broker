"""격리 .77 구성에서 성공 헤더 전제(D19)와 관측 상실 호출의 격리·배출 복구(D21)를 실측합니다.

NORI_BROKER_LIVE_DRAIN_CONFIG는 운영 승인을 받은 격리 클러스터의 수신기 Pod·릴리스,
runtime·CA·송신 자격과 수신 제어 토큰 파일을 지정합니다. 두 시험은 수신기 Pod를 강제 종료해
상류 관측을 끊고 같은 이미지의 새 Pod로 재기동합니다. 운영 클러스터에서는 실행되지 않습니다.
"""

import os
import subprocess
from time import monotonic, sleep

import httpx
import pytest

from nori_ai_broker.json_codec import read_json
from nori_ai_broker.model_contract import proof_time, verify_proof

from _live_models import KubeName, LiveModels, Pod, Target, approved, kubectl, verify_pod

PROMPT = "안녕하세요. 시험 연결에서 한국어로 짧게 인사해 주세요."
SAMPLE_INTERVAL = 0.05
SETTLE_SECONDS = 180
# 수신기 Pod 안에서 수신기 자신의 배출 조회 코드로 엔진 실행+대기 수를 표본 추출합니다. 자격과 본문은 출력하지 않습니다.
LOAD_SAMPLER = """
import asyncio, json, os, sys, time
from pathlib import Path

import httpx

from nori_ai_broker.json_codec import read_json
from nori_ai_broker.model_contract import read_bearer
from nori_ai_broker.model_gateway import http_client
from nori_ai_broker.model_receiver import ReceiverConfig, drain_load

endpoint_id, seconds, interval = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
config = ReceiverConfig.model_validate(read_json(Path(os.environ["NORI_MODEL_RECEIVER_CONFIG"]).read_bytes()))
endpoint = config.endpoints[endpoint_id]
token = read_bearer(Path(os.environ["NORI_MODEL_RECEIVER_UPSTREAM_DIR"]) / endpoint.upstream_credential)


async def main():
    async with http_client(True) as client:
        until = time.monotonic() + seconds
        while True:
            sample = {"at": time.time(), "probe": endpoint.drain_probe}
            try:
                sample["load"] = await drain_load(client, endpoint, token)
            except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError) as failure:
                sample["error"] = type(failure).__name__
            print(json.dumps(sample), flush=True)
            if time.monotonic() >= until:
                return
            await asyncio.sleep(interval)


asyncio.run(main())
"""
LEDGER_QUERY = """
import json, os, sqlite3, sys
from pathlib import Path

group, call_id = sys.argv[1:]
uri = Path(os.environ["NORI_MODEL_RECEIVER_STATE"]).as_uri() + "?mode=ro"
with sqlite3.connect(uri, uri=True, timeout=2) as db:
    rows = db.execute(
        "SELECT attempt, terminal IS NOT NULL FROM receiver_call WHERE group_id = ? AND call_id = ?", (group, call_id),
    ).fetchall()
    pending = db.execute(
        "SELECT count(*) FROM receiver_call WHERE group_id = ? AND terminal IS NULL", (group,),
    ).fetchone()[0]
print(json.dumps({"calls": [[attempt, bool(ended)] for attempt, ended in rows], "pending": pending}))
"""


class DrainCase(Target):
    receiver_release: KubeName
    control_token_file: str


def _exec(case, *command):
    pod = case.receiver
    verify_pod(case, pod)
    return ["kubectl", "--context", case.context, "--request-timeout=10s", "-n", pod.namespace,
            "exec", pod.name, "-c", pod.container, "--", *command]


def _start_sampler(case, endpoint_id, seconds):
    try:
        return subprocess.Popen(
            _exec(case, "python", "-c", LOAD_SAMPLER, endpoint_id, str(seconds), str(SAMPLE_INTERVAL)),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError:
        pytest.fail("격리 수신기 Pod의 배출 표본 추출을 시작할 수 없습니다", pytrace=False)


def _samples(process, seconds):
    try:
        output, _ = process.communicate(timeout=seconds + 30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        pytest.fail("격리 수신기 Pod의 배출 표본 추출이 끝나지 않았습니다", pytrace=False)
    assert process.returncode == 0, "격리 수신기 Pod의 배출 표본 추출이 실패했습니다"
    return [read_json(line) for line in output.splitlines() if line.strip()]


def _load_once(case, endpoint_id):
    samples = _samples(_start_sampler(case, endpoint_id, 0), 0)
    assert len(samples) == 1
    return samples[0]


def _ledger(case, call_id):
    return read_json(kubectl(
        case, "-n", case.receiver.namespace, "exec", case.receiver.name, "-c", case.receiver.container,
        "--", "python", "-c", LEDGER_QUERY, case.group, call_id,
    ))


def _restart(case):
    """수신기 Pod를 강제 종료해 진행 중인 상류 관측을 끊고, 같은 이미지로 준비된 새 Pod의 대상을 돌려줍니다."""
    old = case.receiver
    verify_pod(case, old)
    kubectl(case, "-n", old.namespace, "delete", "pod", old.name, "--grace-period=0", "--force", "--wait=false")
    selector = f"app.kubernetes.io/name=nori-ai-model-receiver,app.kubernetes.io/instance={case.receiver_release}"
    until = monotonic() + 180
    while monotonic() < until:
        pods = read_json(kubectl(case, "-n", old.namespace, "get", "pods", "-l", selector, "-o", "json"))["items"]
        ready = [
            pod for pod in pods
            if pod["metadata"]["uid"] != old.uid and not pod["metadata"].get("deletionTimestamp")
            and any(item["name"] == old.container and item["ready"] for item in pod["status"].get("containerStatuses", []))
        ]
        if len(ready) == 1:
            pod = Pod(
                namespace=old.namespace, name=ready[0]["metadata"]["name"], uid=ready[0]["metadata"]["uid"],
                container=old.container, image_digest=old.image_digest,
            )
            verify_pod(case, pod)
            return case.model_copy(update={"receiver": pod})
        sleep(2)
    pytest.fail("강제 종료 뒤 같은 이미지의 수신기 Pod가 준비되지 않았습니다", pytrace=False)


def _terminal(models, client, call, token_file):
    operation = f"calls/{call.binding['call_id']}/{call.binding['attempt']}"
    return models.control(client, token_file, operation, call.binding)


def _await_terminal(models, client, call, token_file):
    until = monotonic() + SETTLE_SECONDS
    while (result := _terminal(models, client, call, token_file)).status_code == 409 and monotonic() < until:
        sleep(1)
    assert result.status_code == 200, f"보류 호출의 종료 증거 조회 상태가 {result.status_code}입니다"
    return verify_proof(models.group.controller_key, result.json(), {
        **call.binding, "kind": "terminal", "sealed": True, "state": "ended",
    })


def _approved_case():
    return approved(
        "NORI_BROKER_LIVE_DRAIN_CONFIG", DrainCase,
        "운영 승인을 받은 격리 .77 배출 확인 구성(클러스터·수신기 Pod·릴리스·runtime·자격)이 필요합니다",
    )


def test_non_streaming_headers_follow_engine_completion(record_property):
    case, directory = _approved_case()
    models = LiveModels(case, directory)
    profile = models.profile("classification")
    embedding = models.profile("query_embedding")
    path, payload, _ = profile.prepare({"text": PROMPT})
    window = profile.timeout_seconds + 5

    # 1. 송신 직후의 전처리 관측과 성공 헤더 시점의 엔진 유휴(D19 전제)
    with models.connect() as (client, _):
        before = _load_once(case, profile.endpoint)
        assert before.get("probe") == "vllm-metrics" and before.get("load") == 0, "시험 전 Qwen 엔진이 유휴여야 합니다"
        sampler = _start_sampler(case, profile.endpoint, window)
        call = models.call(profile, path, payload)
        _, proof = models.infer(client, call, profile.timeout_seconds)
        samples = _samples(sampler, window)
    terminal = proof["body"]
    assert terminal.get("outcome") == "completed" and terminal.get("upstream_status") == 200
    received, ended = (proof_time(terminal[name]).timestamp() for name in ("received_at", "ended_at"))
    after = [sample for sample in samples if sample["at"] >= ended]
    assert after and all(sample.get("load") == 0 for sample in after), "성공 응답 헤더 뒤에도 엔진 실행·대기가 남았습니다"
    busy = [sample["at"] - received for sample in samples if received <= sample["at"] < ended and sample.get("load", 0) > 0]
    record_property("generation_seconds", ended - received)
    record_property("preprocessing_visible", bool(busy))
    record_property("first_busy_after_receipt_seconds", min(busy) if busy else None)

    # 2. BGE 배출 조회가 상류 Bearer로 동작하고 13.3.2의 응답 키·지표 이름과 맞는지 확인합니다.
    bge = _load_once(case, embedding.endpoint)
    assert bge.get("probe") in {"llama-slots", "llama-metrics"}, "BGE endpoint의 배출 조회 방식이 필요합니다"
    assert bge.get("load") == 0, f"BGE 배출 조회가 유휴를 확인하지 못했습니다: {bge.get('error')}"
    record_property("bge_probe", bge["probe"])

    # 3. 수신기와 상류의 연결이 끊긴 뒤 엔진이 요청을 중단하는지, 남은 실행 시간이 얼마인지 실측합니다.
    long = models.call(profile, path, payload)
    with models.connect() as (client, _):
        with pytest.raises(httpx.ReadTimeout):
            with models.stream(client, long, 0.5) as response:
                response.read()
    restarted = _restart(case)
    samples = _samples(_start_sampler(restarted, profile.endpoint, 60), 60)
    idle = [sample["at"] for sample in samples if sample.get("load") == 0]
    assert idle, "재기동 뒤 60초 안에 엔진 유휴를 관측하지 못했습니다"
    record_property("engine_busy_after_restart", samples[0].get("load", 0) > 0)
    record_property("residual_seconds_after_restart", idle[0] - samples[0]["at"])
    restarted_models = LiveModels(restarted, directory)
    with restarted_models.connect() as (client, _):
        settled = _await_terminal(restarted_models, client, long, restarted.control_token_file)
    record_property("restart_call_outcome", settled.get("outcome"))
    record_property("receiver_pod_uid", restarted.receiver.uid)


def test_disconnect_and_receiver_restart_release_once_and_next_question_succeeds(record_property):
    case, directory = _approved_case()
    models = LiveModels(case, directory)
    profile = models.profile("classification")
    path, payload, _ = profile.prepare({"text": PROMPT})
    assert _ledger(case, "00000000-0000-0000-0000-000000000000")["pending"] == 0, "보류가 없는 수신기에서 시작해야 합니다"

    # 응답을 유실시키고 상류 처리 중 수신기를 강제 종료합니다.
    lost = models.call(profile, path, payload)
    with models.connect() as (client, _):
        with pytest.raises(httpx.ReadTimeout):
            with models.stream(client, lost, 0.5) as response:
                response.read()
    restarted = _restart(case)
    models = LiveModels(restarted, directory)
    token_file = restarted.control_token_file
    with models.connect() as (client, _):
        first = _terminal(models, client, lost, token_file)
        if first.status_code == 409:
            # 종료 증거가 없는 동안 같은 물리 그룹의 새 송신은 0회입니다(C=1).
            blocked = models.call(profile, path, payload)
            with models.stream(client, blocked, 5) as response:
                assert response.status_code == 409
            assert _ledger(restarted, blocked.binding["call_id"])["calls"] == []
        released = _await_terminal(models, client, lost, token_file)
        assert released.get("outcome") in {"completed", "pool_drained"}
        assert _terminal(models, client, lost, token_file).json()["body"] == released
        with models.stream(client, lost, 5) as response:
            assert response.status_code == 409
        assert _ledger(restarted, lost.binding["call_id"]) == {"calls": [[1, True]], "pending": 0}

        # 정원이 한 번 반환된 뒤 별도의 새 질문이 성공합니다.
        following = models.call(profile, path, payload)
        _, proof = models.infer(client, following, profile.timeout_seconds)
        assert proof["body"].get("outcome") == "completed"
    record_property("lost_call", lost.binding["call_id"])
    record_property("lost_call_outcome", released.get("outcome"))
    record_property("pending_after_restart", first.status_code == 409)
    record_property("next_call", following.binding["call_id"])
    record_property("receiver_pod_uid", restarted.receiver.uid)
