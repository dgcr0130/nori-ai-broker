"""SPEC 009 실모델 인수에서 사용하는 격리 Pod 연결과 서명 검증."""

import os
import re
import ssl
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Annotated
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from pydantic import ConfigDict, StringConstraints, ValidationError, model_validator

from nori_ai_broker.json_codec import decode_base64url, read_json
from nori_ai_broker.model_contract import Configuration, Name, RuntimeConfig, canonical, fingerprint, proof_time, read_bearer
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
            self.runtime = RuntimeConfig.model_validate(read_json(read_input(directory / target.runtime_file)))
        except (ValidationError, ValueError):
            pytest.fail("승인된 실모델 runtime 파일이 유효하지 않습니다", pytrace=False)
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
