"""SPEC 009 실모델 인수에서 사용하는 격리 Pod 연결과 서명 검증."""

import argparse
import asyncio
import math
import os
import re
import socket
import ssl
import subprocess
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from pydantic import ConfigDict, Field, StringConstraints, ValidationError, model_validator

from nori_ai_broker.json_codec import decode_base64url, read_json
from nori_ai_broker.model_contract import (
    RESPONSE_LIMIT, Configuration, Name, RuntimeConfig, canonical, fingerprint, proof_time, read_bearer,
)
from nori_ai_broker.model_contract import verify_proof

KubeName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]$")]
Uid = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
ImageDigest = Annotated[str, StringConstraints(pattern=r"^sha256:[a-f0-9]{64}$")]


class AcceptanceConfig(Configuration):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class Pod(AcceptanceConfig):
    namespace: KubeName
    name: KubeName
    uid: Uid
    container: KubeName
    image_digest: ImageDigest


class IsolatedCluster(AcceptanceConfig):
    context: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9:./@_-]{0,255}$")]
    cluster_uid: Uid
    production_cluster_uid: Uid

    @model_validator(mode="after")
    def isolated(self):
        if self.cluster_uid == self.production_cluster_uid:
            raise ValueError("운영 클러스터 UID에서는 격리 인수 시험을 실행할 수 없습니다")
        return self


class Target(IsolatedCluster):
    receiver: Pod
    runtime_file: str
    ca_file: str
    sender_dir: str
    group: Name
    system: Name


def approved(variable, config_type, missing):
    path = os.getenv(variable)
    if not path:
        pytest.skip(f"{variable} 미지정 · {missing}")
    source = Path(path)
    try:
        raw = read_json(source.read_bytes())
        return config_type.model_validate(raw), source.resolve().parent
    except (OSError, ValueError, RecursionError):
        pytest.fail(f"{variable}의 승인된 인수 설정 파일 또는 계약을 확인해 주세요", pytrace=False)


def read_input(path):
    try:
        return path.read_bytes()
    except OSError:
        pytest.fail("승인한 인수 입력 파일을 읽을 수 없습니다", pytrace=False)


def _kubectl_args(target):
    return ["kubectl", "--context", target.context, "--request-timeout=10s"]


def kubectl(target, *args):
    try:
        return subprocess.run(
            [*_kubectl_args(target), *args], capture_output=True, check=True, timeout=20,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.fail("승인된 격리 클러스터의 읽기 경로를 확인할 수 없습니다", pytrace=False)


def verify_pod(target, pod):
    cluster = read_json(kubectl(target, "get", "namespace", "kube-system", "-o", "json"))
    actual_uid = cluster["metadata"]["uid"]
    assert actual_uid == target.cluster_uid and actual_uid != target.production_cluster_uid, "격리 클러스터 UID가 다릅니다"
    document = read_json(kubectl(target, "-n", pod.namespace, "get", "pod", pod.name, "-o", "json"))
    assert document["metadata"]["uid"] == pod.uid and not document["metadata"].get("deletionTimestamp")
    containers = document["status"].get("containerStatuses", [])
    selected = next((item for item in containers if item["name"] == pod.container), None)
    assert selected and selected["ready"] and selected["imageID"].split("@")[-1].split("://")[-1] == pod.image_digest, (
        "시험 Pod의 컨테이너 준비 상태 또는 이미지 digest가 다릅니다"
    )
    return document


@contextmanager
def forward(target, pod, port):
    verify_pod(target, pod)
    args = ["kubectl", "--context", target.context, "-n", pod.namespace, "port-forward",
            f"pod/{pod.name}", "--address", "127.0.0.1", f":{port}"]
    with TemporaryDirectory() as temporary:
        log_path = Path(temporary) / "forward.log"
        try:
            with log_path.open("wb") as log:
                process = subprocess.Popen(
                    args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
        except OSError:
            pytest.fail("격리 Pod에 연결할 kubectl을 실행할 수 없습니다", pytrace=False)
        try:
            until = monotonic() + 15
            while process.poll() is None and monotonic() < until:
                mapping = re.search(rb"Forwarding from 127\.0\.0\.1:([0-9]+) ->", log_path.read_bytes())
                if mapping:
                    verify_pod(target, pod)
                    yield int(mapping[1])
                    return
                sleep(0.05)
            pytest.fail("격리 Pod의 포트 전달이 준비되지 않았습니다", pytrace=False)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@dataclass(frozen=True)
class Call:
    path: str
    binding: dict
    content: bytes
    credential: str

    def headers(self, directory):
        values = self.binding
        token = read_bearer(directory / f"{self.credential}.{values['generation']}")
        return {
            "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept-Encoding": "identity",
            "X-Nori-Group": values["group"], "X-Nori-Generation": str(values["generation"]),
            "X-Nori-Call": values["call_id"], "X-Nori-Attempt": str(values["attempt"]),
            "X-Nori-Ownership": str(values["ownership"]), "X-Nori-Digest": values["digest"],
            "X-Nori-Deadline": values["deadline"],
        }


class LiveModels:
    def __init__(self, target, directory):
        self.target = target
        self.directory = directory
        try:
            raw = read_json(read_input(directory / target.runtime_file))
            self.runtime = RuntimeConfig.model_validate(raw)
        except (ValidationError, ValueError):
            pytest.fail("승인된 실모델 runtime 파일이 유효하지 않습니다", pytrace=False)
        self.runtime_fingerprint = fingerprint(raw)
        self.group = self.runtime.groups[target.group]
        assert self.group.limit == 1 and not urlsplit(self.group.control_url).path, "인수 대상은 공유 물리 C=1입니다"
        url = urlsplit(self.group.control_url)
        self.hostname = url.hostname
        self.port = url.port
        self.ca = ssl.create_default_context(cafile=str(directory / target.ca_file))

    def profile(self, role):
        candidates = self.runtime.systems[self.target.system].routes[role]
        assert len(candidates) == 1, "실모델 인수 역할은 승인된 실제 프로필 하나에 결속되어야 합니다"
        profile = self.runtime.profiles[candidates[0]]
        endpoint = self.runtime.endpoints[profile.endpoint]
        pool = self.runtime.pools[endpoint.pool]
        assert pool.group == self.target.group and endpoint.url == f"{self.group.control_url}/{profile.endpoint}/v1"
        return profile

    @contextmanager
    def connect(self):
        with forward(self.target, self.target.receiver, self.port) as local_port, httpx.Client(
            base_url=f"https://127.0.0.1:{local_port}", verify=self.ca, trust_env=False,
            transport=httpx.HTTPTransport(verify=self.ca, trust_env=False, retries=0),
            follow_redirects=False, timeout=httpx.Timeout(180, connect=3),
        ) as client:
            yield client, local_port

    @property
    def tls(self):
        return {"sni_hostname": self.hostname}

    def call(self, profile, path, body, generation=1):
        binding = {
            "group": self.target.group, "generation": generation, "sender": f"{self.target.group}:{generation}",
            "call_id": str(uuid4()), "attempt": 1, "ownership": 1, "digest": fingerprint({"path": path, "body": body}),
            "deadline": (datetime.now(UTC) + timedelta(seconds=profile.timeout_seconds)).isoformat(),
        }
        return Call(
            f"/{profile.endpoint}/v1{path}", binding, canonical(body),
            self.runtime.endpoints[profile.endpoint].credential,
        )

    def stream(self, client, call, timeout):
        return client.stream(
            "POST", call.path, headers=call.headers(self.directory / self.target.sender_dir),
            content=call.content, timeout=httpx.Timeout(timeout, connect=min(3, timeout)), extensions=self.tls,
        )

    def terminal(self, response, call):
        assert response.status_code == 200, f"실모델 응답 상태가 {response.status_code}입니다"
        proof = read_json(decode_base64url(response.headers["X-Nori-Terminal"]))
        body = verify_proof(self.group.controller_key, proof, {
            **call.binding, "kind": "terminal", "sealed": True, "state": "ended",
        })
        assert proof_time(body["received_at"]) <= proof_time(body["ended_at"]) <= proof_time(body["observed_at"])
        return proof

    def infer(self, client, call, timeout):
        with self.stream(client, call, timeout) as response:
            proof = self.terminal(response, call)
            body = response.read()
        assert proof["body"]["response_sha256"] == sha256(body).hexdigest(), "실모델 응답과 서명 해시가 다릅니다"
        return body, proof

    def control(self, client, token_file, operation, body):
        token = read_bearer(self.directory / token_file)
        return client.post(
            f"/nori-control/v1/groups/{self.target.group}/{operation}", json=body,
            headers={"Authorization": f"Bearer {token}"}, timeout=5, extensions=self.tls,
        )


Port = Annotated[int, Field(ge=1, le=65535)]
Stamp = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Probe = Literal["vllm-metrics", "llama-metrics", "llama-slots"]
FinishReason = Literal["stop", "length"]
Count = Annotated[int, Field(ge=0)]
VLLM_FINISH_REASONS = {"stop", "length", "abort", "error", "repetition"}
VLLM_FINISH_METRIC = "vllm:request_success_total"
VLLM_PROMPT_METRIC = "vllm:prompt_tokens_total"
VLLM_PROCESS_METRIC = "process_start_time_seconds"
VLLM_CACHE_METRIC = "vllm:cache_config_info"
VLLM_COUNTER_LIMIT = 2**53
QWEN_CHAT_PATH = "/v1/chat/completions"
QWEN_TOKENIZE_TIMEOUT = 10
QWEN_TOKENIZE_FIELDS = {
    "model", "messages", "chat_template", "chat_template_kwargs", "add_generation_prompt",
    "continue_final_message", "add_special_tokens", "tools", "media_io_kwargs", "mm_processor_kwargs",
}
BGE_DECODE_METRIC = b"llamacpp:n_decode_total"
BGE_DECODE_LIMIT = 1_000_000
METRIC_LABEL = r'([a-zA-Z_][a-zA-Z_0-9]*)="((?:[^"\\]|\\["\\n])*)"'
METRIC_LABELS = re.compile(rf"{METRIC_LABEL}(?:,{METRIC_LABEL})*")
METRIC_LABEL_PAIR = re.compile(METRIC_LABEL)
METRIC_SAMPLE = re.compile(r"[^\s{]+\{(.*)\}\s+(\S+)(?:\s+[0-9]+)?")


def _vllm_metric_samples(body, metric):
    samples = []
    for line in body.decode("utf-8").splitlines():
        line = line.strip()
        if not line.startswith(metric + "{") and line.split(maxsplit=1)[:1] != [metric]:
            continue
        sample = METRIC_SAMPLE.fullmatch(line)
        if sample is None or METRIC_LABELS.fullmatch(sample[1]) is None:
            return None
        pairs = METRIC_LABEL_PAIR.findall(sample[1])
        labels = dict(pairs)
        if len(pairs) != len(labels):
            return None
        samples.append((labels, Decimal(sample[2])))
    return samples


def _vllm_counts(body, metric, group_label=None):
    samples = _vllm_metric_samples(body, metric)
    if samples is None:
        return None
    counts = {}
    expected_labels = {"engine", "model_name"}
    if group_label is not None:
        expected_labels.add(group_label)
    for labels, value in samples:
        if labels.keys() != expected_labels or not labels["model_name"]:
            return None
        group = labels.pop(group_label) if group_label else None
        series = ",".join(f'{key}="{value}"' for key, value in sorted(labels.items()))
        # Prometheus 표본에서 1건 증가를 구분할 수 있는 정수만 비교합니다.
        if (not value.is_finite() or not 0 <= value < VLLM_COUNTER_LIMIT
                or value != value.to_integral_value() or series in counts.get(group, {})):
            return None
        counts.setdefault(group, {})[series] = int(value)
    return counts


def _finish_counts(body):
    counts = _vllm_counts(body, VLLM_FINISH_METRIC, "finished_reason")
    if not counts or counts.keys() != VLLM_FINISH_REASONS:
        return None
    series_set = {series for values in counts.values() for series in values}
    if any(values.keys() != series_set for values in counts.values()):
        return None
    return counts


def _vllm_prompt_evidence(body):
    counts = (_vllm_counts(body, VLLM_PROMPT_METRIC) or {}).get(None)
    for metric in ("vllm:num_requests_running", "vllm:num_requests_waiting"):
        load_counts = (_vllm_counts(body, metric) or {}).get(None)
        if not counts or not load_counts or load_counts.keys() != counts.keys():
            counts = None
            break
    starts = [line.split() for line in body.decode("utf-8").splitlines()
              if line.split(maxsplit=1)[:1] == [VLLM_PROCESS_METRIC]]
    process = None
    if len(starts) == 1 and len(starts[0]) == 2:
        value = Decimal(starts[0][1])
        if value.is_finite() and value > 0:
            process = starts[0][1]
    cache_config = None
    caches = _vllm_metric_samples(body, VLLM_CACHE_METRIC)
    if caches and len(caches) == 1:
        labels, value = caches[0]
        if value.is_finite() and value == 1 and labels.get("engine") == "0" and re.fullmatch(
            r"[1-9][0-9]*", labels.get("num_gpu_blocks", ""),
        ):
            cache_config = labels
    return {"prompt_tokens": counts, "process_start": process, "cache_config": cache_config}


def _bge_decode_total(body):
    samples = [
        fields for line in body.splitlines() if (fields := line.split())
        and (fields[0] == BGE_DECODE_METRIC or fields[0].startswith(BGE_DECODE_METRIC + b"{"))
    ]
    # 기본 출력 정밀도에서는 지수 표기가 시작되면 1회 증가를 구분할 수 없습니다.
    if len(samples) == 1:
        name, *values = samples[0]
        if name == BGE_DECODE_METRIC and len(values) == 1 and re.fullmatch(rb"[0-9]{1,6}", values[0]):
            return int(values[0])
    return None


async def _bge_metrics(client, endpoint, token):
    from nori_ai_broker.model_receiver import DRAIN_TIMEOUT

    try:
        async with asyncio.timeout(DRAIN_TIMEOUT):
            async with client.stream(
                "GET", endpoint.upstream_url.removesuffix("/v1") + "/metrics",
                headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity", "Connection": "close"},
                timeout=DRAIN_TIMEOUT,
            ) as response:
                if response.status_code != 200:
                    return {}
                starts = response.headers.get_list("Process-Start-Time-Unix")
                if len(starts) != 1 or re.fullmatch(r"[0-9]{1,20}", starts[0]) is None:
                    return {}
                async for _ in response.aiter_raw(chunk_size=65536):
                    pass
                total = _bge_decode_total(client.body)
                return {"process_start": starts[0], "decode_total": total}
    except (httpx.HTTPError, OSError, TimeoutError, ValueError):
        return {}


def _embedding_input_count(body):
    try:
        inputs = read_json(body)["input"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
    # 브로커 임베딩 경로는 모델 계약에서 정한 문자열 배치를 실제 상류 본문으로 보냅니다.
    if isinstance(inputs, list) and inputs and all(isinstance(item, str) and item.strip() for item in inputs):
        return len(inputs)
    return None


def _valid_qwen_token_count(count):
    return type(count) is int and 0 < count < VLLM_COUNTER_LIMIT


def _qwen_tokenize_payload(body):
    # 두 API에서 같은 렌더 경로를 쓰는 비스트리밍 Qwen 텍스트 입력으로 제한합니다.
    if (not isinstance(body, dict) or body.get("stream", False) is not False
            or type(body.get("n", 1)) is not int or body.get("n", 1) != 1
            or body.get("truncate_prompt_tokens") is not None
            or (body.get("tools") is not None and body.get("tool_choice") == "none")):
        return None
    model, messages = body.get("model"), body.get("messages")
    if (not isinstance(model, str) or not model or not isinstance(messages, list) or not messages
            or any(not isinstance(message, dict) or not isinstance(message.get("content"), str)
                   for message in messages)):
        return None
    payload = {key: body[key] for key in QWEN_TOKENIZE_FIELDS if key in body}
    # chat completion에서만 템플릿 인자로 승격하는 값을 같은 우선순위로 전달합니다.
    template_kwargs = {key: body[key] for key in ("documents", "reasoning_effort") if body.get(key) is not None}
    if template_kwargs:
        kwargs = body.get("chat_template_kwargs")
        if kwargs is not None and not isinstance(kwargs, dict):
            return None
        payload["chat_template_kwargs"] = (kwargs or {}) | template_kwargs
    return payload


async def _qwen_tokenize(client, endpoint, token, body):
    from nori_ai_broker.model_receiver import DRAIN_PROBES

    payload = _qwen_tokenize_payload(body)
    if payload is None:
        return None
    timeout = min(endpoint.timeout_seconds, QWEN_TOKENIZE_TIMEOUT)
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity", "Connection": "close"}
    _, use_bearer, _ = DRAIN_PROBES[endpoint.drain_probe]
    if use_bearer:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with asyncio.timeout(timeout):
            async with client.stream(
                "POST", endpoint.upstream_url.removesuffix("/v1") + "/tokenize", headers=headers,
                content=canonical(payload), timeout=httpx.Timeout(timeout, connect=min(timeout, 2)),
            ) as reply:
                if reply.status_code != 200 or reply.headers.get("Content-Encoding", "identity").lower() != "identity":
                    return None
                raw = bytearray()
                async for chunk in reply.aiter_raw(chunk_size=65536):
                    if len(raw) + len(chunk) > RESPONSE_LIMIT:
                        return None
                    raw.extend(chunk)
                data = read_json(raw)
    except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError):
        return None
    if isinstance(data, dict):
        count, maximum, tokens = data.get("count"), data.get("max_model_len"), data.get("tokens")
        if (_valid_qwen_token_count(count) and type(maximum) is int and count <= maximum
                and isinstance(tokens, list) and len(tokens) == count
                and all(type(token_id) is int and token_id >= 0 for token_id in tokens)):
            return count
    return None


def _qwen_response_evidence(body):
    try:
        response = read_json(body)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(response, dict):
        return {}
    evidence = {}
    choices = response.get("choices")
    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
        reason = choices[0].get("finish_reason")
        if reason in ("stop", "length"):
            evidence["finish_reason"] = reason
    usage = response.get("usage")
    if isinstance(usage, dict) and _valid_qwen_token_count(usage.get("prompt_tokens")):
        evidence["prompt_tokens"] = usage["prompt_tokens"]
    return evidence


class _ProbeStream(httpx.AsyncByteStream):
    def __init__(self, stream, body):
        self.stream = stream
        self.body = body

    async def __aiter__(self):
        async for chunk in self.stream:
            if len(self.body) + len(chunk) > RESPONSE_LIMIT:
                raise ValueError("배출 조회 응답 크기 한도를 넘었습니다")
            self.body.extend(chunk)
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


class _ProbeClient(httpx.AsyncClient):
    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        self.body = bytearray()
        async with super().stream(*args, **kwargs) as response:
            # 같은 응답에서 실행·대기 수와 누적 증거를 읽어 두 조회 사이의 작업을 피합니다.
            response.stream = _ProbeStream(response.stream, self.body)
            yield response


class DrainSample(AcceptanceConfig):
    at: Stamp
    endpoint: Name
    probe: Probe
    load: Stamp | None
    finish_counts: dict[str, dict[str, Count]] | None = None
    prompt_tokens: dict[str, Count] | None = None
    decode_total: Count | None = None
    process_start: str | None = None
    cache_config: dict[str, str] | None = None


class DrainEvent(AcceptanceConfig):
    at: Stamp
    endpoint: Name
    call_id: Uid
    kind: Literal["tokenized", "sent", "headers", "body_end", "disconnect", "failed"]
    status: int | None = None
    finish_reason: FinishReason | None = None
    input_count: Count | None = None
    prompt_tokens: Count | None = None


class DrainTimeline(AcceptanceConfig):
    run_id: Uid
    now: Stamp
    wall_offset: float
    interval: Annotated[float, Field(gt=0, le=1)]
    proxy_ports: dict[Name, Port]
    samples: list[DrainSample]
    events: list[DrainEvent]
    complete: Literal[True]

    @model_validator(mode="after")
    def ordered(self):
        if not math.isfinite(self.wall_offset) or self.wall_offset <= 0:
            raise ValueError("계측의 단조 시간과 UTC 기준을 연결할 수 없습니다")
        for stream in (self.samples, self.events):
            if any(left.at > right.at for left, right in zip(stream, stream[1:])) or (
                stream and stream[-1].at > self.now
            ):
                raise ValueError("계측 기록의 단조 시각이 유효하지 않습니다")
        return self


class RecorderTarget(AcceptanceConfig):
    pod: Pod
    observation_port: Port
    run_id: Uid
    max_poll_gap_seconds: Annotated[float, Field(gt=0, le=5)]


class RecorderEndpoint(AcceptanceConfig):
    port: Port
    engine: dict
    probe_token_file: str


class RecorderSettings(AcceptanceConfig):
    run_id: Uid
    observation_port: Port
    sample_interval_seconds: Annotated[float, Field(gt=0, le=1)]
    endpoints: Annotated[dict[Name, RecorderEndpoint], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_ports(self):
        ports = [self.observation_port, *(endpoint.port for endpoint in self.endpoints.values())]
        if len(set(ports)) != len(ports):
            raise ValueError("계측 포트와 각 프록시 포트는 서로 달라야 합니다")
        return self


class DrainRecorder:
    # 동일 프로세스의 계측이 잘리면 누락된 기록을 버리는 대신 전체 타임라인을 무효화합니다.
    record_limit = 50_000

    def __init__(self, settings, directory):
        from nori_ai_broker.model_receiver import ReceiverEndpoint

        self.settings = settings
        self.backends = {
            target.port: (name, ReceiverEndpoint.model_validate(target.engine),
                          read_bearer(directory / target.probe_token_file))
            for name, target in settings.endpoints.items()
        }
        if any(endpoint.drain_probe is None for _, endpoint, _ in self.backends.values()):
            raise ValueError("모든 상류 모델에 계측할 배출 조회 방식이 필요합니다")
        self.qwen_backends = {name: (endpoint, token) for name, endpoint, token in self.backends.values()
                              if endpoint.drain_probe == "vllm-metrics"}
        self.tokenize_next = set()
        self.samples, self.events = [], []
        self.complete = True
        self.wall_offset = time() - monotonic()

    def append(self, stream, **entry):
        at = monotonic()
        if (len(self.samples) + len(self.events) >= self.record_limit
                or abs(time() - at - self.wall_offset) > self.settings.sample_interval_seconds):
            self.complete = False
        else:
            stream.append(dict(at=at, **entry))

    async def sample(self, name, endpoint, token):
        from nori_ai_broker.model_receiver import drain_load

        async with _ProbeClient(trust_env=False) as client:
            while True:
                try:
                    load = await drain_load(client, endpoint, token)
                    if endpoint.drain_probe == "llama-slots" and len(read_json(client.body)) != 1:
                        load = None
                except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError):
                    load = None
                evidence = {}
                try:
                    if load is not None and endpoint.drain_probe == "vllm-metrics":
                        evidence["finish_counts"] = _finish_counts(client.body)
                        evidence.update(_vllm_prompt_evidence(client.body))
                except (ValueError, ArithmeticError, RecursionError):
                    # 실행·대기 표본이 유효해도 누적 증거를 읽지 못한 경계는 판정할 수 없습니다.
                    evidence.clear()
                if endpoint.drain_probe == "llama-slots":
                    # 지표를 나중에 읽어 decode 증가를 처음 관측한 시각을 늦게 잡습니다.
                    evidence = await _bge_metrics(client, endpoint, token)
                self.append(self.samples, endpoint=name, probe=endpoint.drain_probe, load=load, **evidence)
                await asyncio.sleep(self.settings.sample_interval_seconds)

    @asynccontextmanager
    async def lifespan(self, _):
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            self.client = client
            tasks = [asyncio.create_task(self.sample(*backend)) for backend in self.backends.values()]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    def app(self):
        from nori_ai_broker.model_receiver import REQUEST_LIMIT
        from starlette.applications import Starlette
        from starlette.requests import ClientDisconnect, Request
        from starlette.responses import JSONResponse, Response

        lifecycle = Starlette(lifespan=self.lifespan)
        hop_headers = {b"connection", b"keep-alive", b"transfer-encoding", b"te", b"trailer", b"upgrade"}
        observation_path = f"/_nori_drain/{self.settings.run_id}"

        async def request_body(request):
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > REQUEST_LIMIT:
                    raise ValueError("계측 요청 본문 크기 한도를 넘었습니다")
                body.extend(chunk)
            return bytes(body)

        async def tokenize_body(request, endpoint, token):
            try:
                body = await request_body(request)
                count = await _qwen_tokenize(self.client, endpoint, token, read_json(body))
                return body, count
            except (ClientDisconnect, ValueError, RecursionError):
                return b"", None

        async def observe(path, method, scope, receive, send):
            if path == observation_path and method == "GET":
                reply = JSONResponse({
                    "run_id": self.settings.run_id, "now": monotonic(), "samples": self.samples,
                    "events": self.events, "complete": self.complete, "interval": self.settings.sample_interval_seconds,
                    "wall_offset": self.wall_offset,
                    "proxy_ports": {name: target.port for name, target in self.settings.endpoints.items()},
                })
            else:
                operation, _, name = path.removeprefix(observation_path + "/").partition("/")
                backend = self.qwen_backends.get(name)
                if backend is None or scope["query_string"] or not path.startswith(observation_path + "/"):
                    reply = Response(status_code=404)
                elif operation == "tokenize" and method == "POST":
                    _, count = await tokenize_body(Request(scope, receive=receive), *backend)
                    reply = JSONResponse({"count": count}) if count is not None else Response(status_code=502)
                elif operation == "tokenize-next" and method == "POST" and name not in self.tokenize_next:
                    self.tokenize_next.add(name)
                    reply = Response(status_code=204)
                elif operation == "tokenize-next" and method == "DELETE":
                    self.tokenize_next.discard(name)
                    reply = Response(status_code=204)
                else:
                    reply = Response(status_code=409)
            await reply(scope, receive, send)

        async def serve(scope, receive, send):
            if scope["type"] != "http":
                await lifecycle(scope, receive, send)
                return
            _, port = scope["server"]
            path, method = scope["path"], scope["method"]
            if port == self.settings.observation_port:
                await observe(path, method, scope, receive, send)
                return
            backend = self.backends.get(port)
            inference = method == "POST" and path in {QWEN_CHAT_PATH, "/v1/embeddings"}
            if backend is None or scope["query_string"] or not (inference or (
                method == "GET" and path in {"/metrics", "/slots"}
            )):
                await Response(status_code=404)(scope, receive, send)
                return
            name, endpoint, token = backend
            request = Request(scope, receive=receive)
            call_id = request.headers.get("X-Request-Id") if inference else None
            if inference and (call_id is None or not re.fullmatch(
                r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", call_id,
            )):
                await Response(status_code=400)(scope, receive, send)
                return
            header_pairs = [(key, value) for key, value in scope["headers"] if key not in hop_headers | {b"host"}]

            def mark(kind, **data):
                if call_id is not None:
                    self.append(self.events, endpoint=name, call_id=call_id, kind=kind, **data)

            if inference and "content-length" not in request.headers:
                await Response(status_code=411)(scope, receive, send)
                return

            buffered = None
            if inference and path == QWEN_CHAT_PATH and name in self.tokenize_next:
                # AC2 단절 본문은 브로커가 준비하므로 프록시가 받은 원본으로 송신 전에 잽니다.
                self.tokenize_next.remove(name)
                buffered, count = await tokenize_body(request, endpoint, token)
                mark("tokenized", prompt_tokens=count)
                if count is None:
                    await Response(status_code=502)(scope, receive, send)
                    return

            uploaded = asyncio.Event()

            async def contents():
                # 다음 청크를 요청하는 시점에는 직전 청크를 상류 연결에 기록했습니다.
                body = bytearray() if path == "/v1/embeddings" and endpoint.drain_probe == "llama-slots" else None
                if buffered is not None:
                    yield buffered
                else:
                    async for chunk in request.stream():
                        if chunk:
                            if body is not None:
                                if len(body) + len(chunk) <= REQUEST_LIMIT:
                                    body.extend(chunk)
                                else:
                                    body = None
                            yield chunk
                inputs = _embedding_input_count(body) if body is not None else None
                mark("sent", **({"input_count": inputs} if inputs is not None else {}))
                uploaded.set()

            async def relay():
                started = False
                try:
                    async with self.client.stream(
                        method, endpoint.upstream_url.removesuffix("/v1") + path,
                        headers=header_pairs, content=contents() if inference else None,
                        timeout=httpx.Timeout(endpoint.timeout_seconds, connect=2),
                    ) as response:
                        mark("headers", status=response.status_code)
                        await send({"type": "http.response.start", "status": response.status_code, "headers": [
                            (key.lower(), value) for key, value in response.headers.raw if key.lower() not in hop_headers
                        ]})
                        started = True
                        body = bytearray() if inference and endpoint.drain_probe == "vllm-metrics" and (
                            response.status_code == 200
                        ) else None
                        async for chunk in response.aiter_raw():
                            if body is not None:
                                if len(body) + len(chunk) <= RESPONSE_LIMIT:
                                    body.extend(chunk)
                                else:
                                    body = None
                            await send({"type": "http.response.body", "body": chunk, "more_body": True})
                        mark("body_end", **(_qwen_response_evidence(body) if body is not None else {}))
                        await send({"type": "http.response.body", "body": b""})
                except (httpx.HTTPError, OSError, ClientDisconnect, TimeoutError):
                    mark("failed")
                    if not started:
                        await Response(status_code=502)(scope, receive, send)
                    else:
                        # 끝나지 않은 상류 본문을 완결된 응답으로 바꾸지 않습니다.
                        raise RuntimeError("격리 프록시가 상류 응답 끝을 관측하지 못했습니다") from None

            async def disconnected():
                await uploaded.wait()
                assert (await receive())["type"] == "http.disconnect"
                mark("disconnect")

            relay_task = asyncio.create_task(relay())
            watch = asyncio.create_task(disconnected()) if inference else None
            try:
                if watch is None:
                    await relay_task
                else:
                    await asyncio.wait((relay_task, watch), return_when=asyncio.FIRST_COMPLETED)
                    if relay_task.done():
                        await relay_task
            finally:
                # 수신기의 소켓이 끊기면 대기 중인 상류 요청과 그 연결도 즉시 취소합니다.
                for task in (relay_task, watch):
                    if task is not None and not task.done():
                        task.cancel()
                await asyncio.gather(*(task for task in (relay_task, watch) if task is not None), return_exceptions=True)

        return serve


def _serve_drain_recorder(settings_file):
    import uvicorn

    try:
        settings = RecorderSettings.model_validate(read_json(settings_file.read_bytes()))
        recorder = DrainRecorder(settings, settings_file.resolve().parent)
    except (OSError, ValueError, RecursionError):
        raise SystemExit("격리 배출 계측 설정을 확인해 주세요") from None
    with ExitStack() as stack:
        listeners = []
        for port in (settings.observation_port, *recorder.backends):
            listener = stack.enter_context(socket.socket())
            listener.bind(("0.0.0.0", port))
            listener.listen()
            listeners.append(listener)
        uvicorn.Server(uvicorn.Config(recorder.app(), lifespan="on", access_log=False)).run(sockets=listeners)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="격리 상류 모델 배출 계측기")
    parser.add_argument("--drain-recorder", required=True, type=Path)
    _serve_drain_recorder(parser.parse_args().drain_recorder)
