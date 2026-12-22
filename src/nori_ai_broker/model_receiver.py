import argparse
import asyncio
import hmac
import logging
import math
import os
import re
import sqlite3
import ssl
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import Field, StringConstraints, field_validator, model_validator
from starlette.requests import ClientDisconnect

from .json_codec import decode_base64url, encode_base64url, read_json
from .model_contract import (
    RESPONSE_LIMIT, Bound, Configuration, Name, RuntimeConfig, canonical, fingerprint, https_base, proof_time, read_bearer,
)
from .model_gateway import http_client
from .model_receiver_state import ReceiverLedger

LOGGER = logging.getLogger(__name__)
REQUEST_LIMIT = 2 * 1024 * 1024
CONTROL_LIMIT = 4096
CONTROL_TIMEOUT = 3
UPLOAD_TIMEOUT = 5
DRAIN_TIMEOUT = 2
OPERATIONS = {"chat/completions", "embeddings"}
# 조회 방식별 (상류 경로, 상류 Bearer 사용, 실행·대기 지표 이름)입니다. llama-slots는 JSON 배열을 읽습니다.
DRAIN_PROBES = {
    "vllm-metrics": ("/metrics", False, ("vllm:num_requests_running", "vllm:num_requests_waiting")),
    "llama-slots": ("/slots", True, ()),
    "llama-metrics": ("/metrics", True, ("llamacpp:requests_processing", "llamacpp:requests_deferred")),
}
Counter = Annotated[int, Field(ge=1, le=2**63 - 1)]
CredentialFile = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Operation = Literal["chat/completions", "embeddings"]
DrainProbe = Literal["vllm-metrics", "llama-slots", "llama-metrics"]


class ReceiverGroup(Configuration):
    physical_identity: Name
    control_credential: Name
    limit: Bound


class ReceiverEndpoint(Configuration):
    group: Name
    server_identity: Name
    credential: Name
    upstream_url: str
    upstream_credential: CredentialFile
    operations: dict[Operation, Annotated[list[str], Field(min_length=1)]]
    timeout_seconds: Annotated[int, Field(ge=1, le=180)] = 180
    drain_probe: DrainProbe | None = None

    @field_validator("upstream_url")
    @classmethod
    def validate_upstream(cls, value):
        target = urlsplit(value)
        if (
            any(char.isspace() for char in value)
            or target.scheme not in {"http", "https"} or target.username is not None or target.password is not None
            or target.path != "/v1" or target.query or target.fragment or not target.port
        ):
            raise ValueError("상류 모델 주소에는 IP, 포트, /v1 경로가 필요합니다")
        ip_address(target.hostname)
        return value


class ReceiverConfig(Configuration):
    base_url: str
    groups: Annotated[dict[Name, ReceiverGroup], Field(min_length=1)]
    endpoints: Annotated[dict[Name, ReceiverEndpoint], Field(min_length=1)]
    sender_generations: Annotated[list[Counter], Field(min_length=1, max_length=128)]
    drain_interval_seconds: Annotated[int, Field(ge=1, le=60)] = 10

    @field_validator("base_url")
    @classmethod
    def validate_base(cls, value):
        if urlsplit(https_base(value)).path:
            raise ValueError("수신기 HTTPS 주소에는 경로를 지정할 수 없습니다")
        return value

    @model_validator(mode="after")
    def validate_bindings(self):
        if (
            {item.group for item in self.endpoints.values()} != set(self.groups)
            or len({item.credential for item in self.endpoints.values()}) != len(self.endpoints)
            or len({item.control_credential for item in self.groups.values()}) != len(self.groups)
            or len({item.physical_identity for item in self.groups.values()}) != len(self.groups)
            or len(set(self.sender_generations)) != len(self.sender_generations)
            or any(not item.operations for item in self.endpoints.values())
        ):
            raise ValueError("수신기 물리 그룹, 모델 endpoint 및 세대별 자격을 확인해 주세요")
        return self


class CallBinding(Configuration):
    group: Name
    generation: Counter
    call_id: str
    attempt: Counter
    ownership: Counter
    digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    deadline: Annotated[str, StringConstraints(min_length=20, max_length=40)]

    @field_validator("call_id")
    @classmethod
    def validate_call(cls, value):
        if value != str(UUID(value)):
            raise ValueError("모델 호출 ID가 잘못되었습니다")
        return value

    @field_validator("deadline")
    @classmethod
    def validate_deadline(cls, value):
        proof_time(value)
        return value

    @property
    def sender(self):
        return f"{self.group}:{self.generation}"

    def wire(self):
        return {**self.model_dump(), "sender": self.sender}

    @classmethod
    def from_request(cls, request):
        def number(header):
            value = _header(request, header)
            if not re.fullmatch(r"[1-9][0-9]{0,18}", value):
                raise ValueError("양의 정수인 모델 호출 식별자가 필요합니다")
            return int(value)

        return cls(
            group=_header(request, "X-Nori-Group"), generation=number("X-Nori-Generation"),
            call_id=_header(request, "X-Nori-Call"), attempt=number("X-Nori-Attempt"),
            ownership=number("X-Nori-Ownership"), digest=_header(request, "X-Nori-Digest"),
            deadline=_header(request, "X-Nori-Deadline"),
        )


class FenceRequest(Configuration):
    generation: Counter


class ModelReceiver:
    def __init__(self, config, state, sender_dir, control_dir, upstream_dir, signing_key, verify=True):
        self.config = config
        self.verify = verify
        self._signer = signing_key
        self.public_key = encode_base64url(signing_key.public_key().public_bytes_raw())
        self._senders = {
            (endpoint_id, generation): read_bearer(sender_dir / f"{endpoint.credential}.{generation}")
            for endpoint_id, endpoint in config.endpoints.items() for generation in config.sender_generations
        }
        self._controllers = {
            group_id: read_bearer(control_dir / group.control_credential)
            for group_id, group in config.groups.items()
        }
        upstream = {
            filename: read_bearer(upstream_dir / filename)
            for filename in {endpoint.upstream_credential for endpoint in config.endpoints.values()}
        }
        upstream_tokens = set(upstream.values())
        inbound = [*self._senders.values(), *self._controllers.values()]
        if len(set(inbound)) != len(inbound) or upstream_tokens.intersection(inbound):
            raise ValueError("세대별 송신, 수신 제어, 상류 모델 자격은 각각 분리해야 합니다")
        self._upstream = {
            endpoint_id: upstream[endpoint.upstream_credential] for endpoint_id, endpoint in config.endpoints.items()
        }
        self._principals = {
            sha256(token.encode("ascii")).hexdigest(): principal
            for token, principal in [
                *((token, f"sender:{name}:{generation}") for (name, generation), token in self._senders.items()),
                *((token, f"controller:{name}") for name, token in self._controllers.items()),
                *((token, "upstream") for token in upstream_tokens),
            ]
        }
        self.ledger = ReceiverLedger(state, self._identity(config))
        # 프로세스 메모리의 관측 상태입니다. 재기동하면 원장의 미종결 호출은 모두 분리 상태가 됩니다.
        self.active = {}
        self.detached = {}
        self.admission_locks = {group: asyncio.Lock() for group in config.groups}
        self.observation_lock = Lock()
        self.loss_epochs = dict.fromkeys(config.groups, 0)

    def _identity(self, config):
        return fingerprint({
            "base_url": config.base_url, "controller_key": self.public_key,
            "groups": {name: group.model_dump(exclude={"limit"}) for name, group in config.groups.items()},
            "endpoints": {
                name: endpoint.model_dump(exclude={"timeout_seconds", "drain_probe"})
                for name, endpoint in config.endpoints.items()
            },
        })

    def replace_models(self, raw):
        """같은 물리 경계에서 허용 모델만 바꾼 구성으로 기존 원장을 잇습니다. 새 구성으로 재기동할 때까지 수신은 닫힙니다."""
        config = ReceiverConfig.model_validate(raw)
        current, following = self.config.model_dump(), config.model_dump()
        for name in current["endpoints"].keys() & following["endpoints"].keys():
            for item in (current, following):
                item["endpoints"][name]["operations"] = sorted(item["endpoints"][name]["operations"])
        if current != following:
            raise ValueError("허용 모델 외의 구성이 다르면 기존 원장을 이을 수 없습니다")
        self.ledger.replace_identity(self._identity(config))

    def sign(self, body):
        return {"body": body, "signature": encode_base64url(self._signer.sign(canonical(body)))}

    def registration(self, raw):
        runtime = RuntimeConfig.model_validate(raw)
        config = self.config
        # 관측을 잃은 호출의 격리·배출 복구(D21)를 입증할 수 있는 구성만 운영 등록에 서명합니다.
        if any(endpoint.drain_probe is None for endpoint in config.endpoints.values()):
            raise ValueError("모든 endpoint의 배출 조회가 필요합니다")
        if set(runtime.groups) != set(config.groups) or set(runtime.endpoints) != set(config.endpoints):
            raise ValueError("등록할 물리 그룹 및 endpoint가 수신기 구성과 다릅니다")
        for name, group in runtime.groups.items():
            receiver_group = config.groups[name]
            if (
                group.physical_identity != receiver_group.physical_identity or group.control_url != config.base_url
                or group.controller_key != self.public_key or group.control_credential != receiver_group.control_credential
                or group.limit > receiver_group.limit
            ):
                raise ValueError("등록할 물리 그룹과 수신 제어 권한이 수신기 구성과 다릅니다")
        for name, endpoint in runtime.endpoints.items():
            server = config.endpoints[name]
            pool = runtime.pools[endpoint.pool]
            if (
                endpoint.url != f"{config.base_url}/{name}/v1" or endpoint.credential != server.credential
                or pool.group != server.group or pool.server_identity != server.server_identity
            ):
                raise ValueError("등록할 모델 송신 경계가 수신기 구성과 다릅니다")
        for profile in runtime.profiles.values():
            server = config.endpoints[profile.endpoint]
            path = "embeddings" if profile.embedding else "chat/completions"
            if profile.model not in server.operations.get(path, []) or profile.timeout_seconds > server.timeout_seconds:
                raise ValueError("등록할 모델·역할·제한 시간이 상류 모델 구성과 다릅니다")
        return {
            group: self.sign({
                "kind": "registration", "group": group, "fingerprint": fingerprint(raw),
                "one_shot": True, "generation_fence": True, "per_call_termination": True,
                "input_token_bound": "utf8_bytes_plus_registered_overhead",
            })
            for group in config.groups
        }

    def bind_credentials(self):
        self.ledger.bind_credentials(self._principals)

    def sender_allowed(self, request, endpoint, generation):
        return _authorized(request, self._senders.get((endpoint, generation)))

    def controller_allowed(self, request, group):
        return _authorized(request, self._controllers.get(group))

    async def observe(self, client, endpoint_id, operation, binding, raw, data):
        endpoint = self.config.endpoints[endpoint_id]
        total = endpoint.timeout_seconds
        headers = {
            "Authorization": f"Bearer {self._upstream[endpoint_id]}", "Content-Type": "application/json",
            "Accept-Encoding": "identity", "X-Request-Id": binding.call_id, "Connection": "close",
        }
        upstream_status = None
        phase = "await_headers"
        result = bytearray()
        try:
            # 발신자 연결이 종료돼도 제한 시간 내에 같은 상류 응답의 끝을 관찰합니다.
            async with asyncio.timeout(total):
                async with client.stream(
                    "POST", f"{endpoint.upstream_url}/{operation}", headers=headers, content=raw,
                    timeout=httpx.Timeout(total, connect=min(total, 2.0)),
                ) as response:
                    upstream_status = response.status_code
                    phase = "response_headers"
                    if (
                        upstream_status != 200
                        or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                        or response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json"
                        or ("Content-Length" not in response.headers
                            and response.headers.get("Transfer-Encoding", "").lower() != "chunked")
                    ):
                        raise ValueError("상류 모델의 완전한 비스트리밍 응답이 필요합니다")
                    phase = "response_body"
                    async for chunk in response.aiter_raw(chunk_size=65536):
                        if len(result) + len(chunk) > RESPONSE_LIMIT:
                            raise ValueError("상류 모델 응답 크기 한도를 넘었습니다")
                        result.extend(chunk)
            completed_at = datetime.now(UTC).isoformat()
            phase = "response_contract"
            _verify_completion(operation, data, read_json(result))
        except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError) as failure:
            outcome = _failure_outcome(phase, failure)
            # 종료 증거가 없는 경우에도 어느 경계까지 도달했는지 자격과 본문을 제외하고 남깁니다.
            LOGGER.warning(
                "모델 서버 응답 미확인 call_id=%s attempt=%s endpoint=%s phase=%s upstream_status=%s error_type=%s%s",
                binding.call_id, binding.attempt, endpoint_id, phase, upstream_status, type(failure).__name__,
                f" outcome={outcome}" if outcome else "",
            )
            if outcome is None:
                raise
            proof = await asyncio.to_thread(
                self.ledger.complete, binding, datetime.now(UTC).isoformat(), self.sign, outcome=outcome,
                upstream_status=upstream_status,
                response_digest=None if outcome == "upstream_unreachable" else sha256(result).hexdigest(),
            )
            return None, proof
        proof = await asyncio.to_thread(
            self.ledger.complete, binding, completed_at, self.sign, outcome="completed", upstream_status=200,
            response_digest=sha256(result).hexdigest(),
        )
        return bytes(result), proof

    async def drain(self, client):
        """관측을 잃은 호출을 그룹 격리와 엔진 실행·대기 0의 연속 두 관측 뒤 `pool_drained`로 종결합니다."""
        started = datetime.now(UTC)
        interval = timedelta(seconds=self.config.drain_interval_seconds)
        first_idle = {}
        while True:
            await asyncio.sleep(self.config.drain_interval_seconds)
            detached = self.detached.copy()
            try:
                pending = await asyncio.to_thread(self.ledger.unterminated)
            except sqlite3.Error as error:
                LOGGER.warning("drain_ledger_failed error_type=%s", type(error).__name__)
                first_idle.clear()
                continue
            for key, since in detached.items():
                if key not in pending and self.detached.get(key) == since:
                    del self.detached[key]
            targets = {
                endpoint_id for key, endpoint_id in pending.items()
                if key not in self.active and self.config.endpoints[endpoint_id].drain_probe is not None
            }
            first_idle = {endpoint_id: sample for endpoint_id, sample in first_idle.items() if endpoint_id in targets}
            for endpoint_id in targets:
                group = self.config.endpoints[endpoint_id].group
                previous = first_idle.pop(endpoint_id, None)
                lock = self.admission_locks[group]
                try:
                    async with lock:
                        if self._group_active(group):
                            continue
                        epoch, group_pending = await asyncio.to_thread(self.ledger.drain_snapshot, group)
                        calls = [key for key, name in group_pending.items() if name == endpoint_id]
                        if not calls:
                            continue
                        since = max(self.detached.get(key, started) for key in group_pending)
                        if epoch.last_accept_at is not None:
                            since = max(since, proof_time(epoch.last_accept_at))
                        probe_started = datetime.now(UTC)
                    load = await drain_load(client, self.config.endpoints[endpoint_id], self._upstream[endpoint_id])
                    now = datetime.now(UTC)
                    async with lock:
                        if load != 0 or self._group_active(group):
                            continue
                        current, _ = await asyncio.to_thread(self.ledger.drain_snapshot, group)
                        if current != epoch:
                            continue
                        if previous is None or previous[0] != epoch or previous[1] < since + interval:
                            if probe_started >= since + interval:
                                first_idle[endpoint_id] = epoch, now
                            continue
                        if probe_started < previous[1] + interval:
                            first_idle[endpoint_id] = previous
                            continue
                        # 수락과 경쟁할 수 없는 구간에서 원장 세대·수락 이력을 다시 검사해 종료를 기록합니다.
                        count = await asyncio.to_thread(
                            self.ledger.settle_drained, group, calls, epoch, now.isoformat(), self.sign,
                        )
                    LOGGER.info("drain_settled endpoint=%s calls=%s", endpoint_id, count)
                except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError) as failure:
                    LOGGER.warning("drain_probe_failed endpoint=%s error_type=%s", endpoint_id, type(failure).__name__)
                except sqlite3.Error as error:
                    LOGGER.warning("drain_ledger_failed error_type=%s", type(error).__name__)

    def _group_active(self, group):
        return any(self.config.endpoints[endpoint_id].group == group for endpoint_id in self.active.values())

    def observes(self, pending):
        # SQLite 작업 스레드는 관측 상실 처리와 같은 잠금 안에서 현재 상태를 판단합니다.
        with self.observation_lock:
            return pending.issubset(self.active)


async def drain_load(client, endpoint, token):
    """상류 엔진의 실행+대기 수를 돌려줍니다. 0이면 유휴입니다. 조회 실패·형식 오류는 예외입니다."""
    path, bearer, names = DRAIN_PROBES[endpoint.drain_probe]
    headers = {"Accept-Encoding": "identity", "Connection": "close"}
    if bearer:
        headers["Authorization"] = f"Bearer {token}"
    body = bytearray()
    async with asyncio.timeout(DRAIN_TIMEOUT):
        async with client.stream(
            "GET", endpoint.upstream_url.removesuffix("/v1") + path, headers=headers, timeout=DRAIN_TIMEOUT,
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_raw(chunk_size=65536):
                if len(body) + len(chunk) > RESPONSE_LIMIT:
                    raise ValueError("배출 조회 응답 크기 한도를 넘었습니다")
                body.extend(chunk)
    if not names:
        slots = read_json(body)
        if not isinstance(slots, list) or not slots or any(
            not isinstance(slot, dict) or type(slot.get("is_processing")) is not bool for slot in slots
        ):
            raise ValueError("배출 조회 슬롯 형식이 잘못되었습니다")
        return sum(slot["is_processing"] for slot in slots)
    samples = {name: [] for name in names}
    for line in body.decode("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "{" in line:
            name, fields = line[:line.index("{")], line[line.rindex("}") + 1:].split()
        else:
            name, *fields = line.split()
        if name in samples:
            if not fields:
                raise ValueError("배출 지표 값이 없습니다")
            value = float(fields[0])
            if not math.isfinite(value) or value < 0:
                raise ValueError("배출 지표 값이 잘못되었습니다")
            samples[name].append(value)
    if any(not values for values in samples.values()):
        raise ValueError("배출 지표 표본이 없습니다")
    return sum(sum(values) for values in samples.values())


def _failure_outcome(phase, failure):
    # 성공 헤더 뒤의 실패와 요청을 보내지 못한 연결 실패만 종료로 기록합니다(D19). 나머지는 분리 상태로 둡니다.
    if phase == "response_body":
        return "truncated"
    if phase == "response_contract":
        return "contract_invalid"
    if phase == "await_headers" and isinstance(failure, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "upstream_unreachable"
    return None


def _header(request, name):
    values = request.headers.getlist(name)
    if len(values) != 1:
        raise ValueError("모델 호출의 결속 헤더가 필요합니다")
    return values[0]


def _authorized(request, token):
    values = request.headers.getlist("Authorization")
    return token is not None and len(values) == 1 and hmac.compare_digest(
        values[0].encode("utf-8"), f"Bearer {token}".encode("utf-8"),
    )


def _verify_completion(operation, request, response):
    if not isinstance(response, dict) or response.get("model") != request["model"]:
        raise ValueError("상류 모델 응답의 모델 결속이 다릅니다")
    if operation == "chat/completions":
        choices = response.get("choices")
        complete = isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict) and (
            isinstance(choices[0].get("finish_reason"), str) and bool(choices[0]["finish_reason"])
        )
    else:
        items = response.get("data")
        complete = (
            isinstance(items, list) and len(items) == len(request["input"])
            and all(isinstance(item, dict) and type(item.get("index")) is int
                    and isinstance(item.get("embedding"), list) and item["embedding"] for item in items)
            and {item["index"] for item in items} == set(range(len(items)))
        )
    if not complete:
        raise ValueError("상류 모델의 종료 응답을 확인할 수 없습니다")


async def _read_request(request, maximum, timeout):
    media = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if media != "application/json" or request.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise HTTPException(415, "지원하지 않는 모델 수신 형식입니다")
    raw = bytearray()
    try:
        async with asyncio.timeout(timeout):
            async for chunk in request.stream():
                if len(raw) + len(chunk) > maximum:
                    raise HTTPException(413, "모델 수신 크기 한도를 넘었습니다")
                raw.extend(chunk)
        data = read_json(raw)
        if not isinstance(data, dict):
            raise ValueError
        return bytes(raw), data
    except (ValueError, RecursionError, ClientDisconnect):
        raise HTTPException(400, "모델 수신 본문이 잘못되었습니다") from None
    except TimeoutError:
        raise HTTPException(408, "모델 수신 대기 시간이 만료되었습니다") from None


def _reply(data):
    return Response(canonical(data), media_type="application/json")


def create_app(receiver):
    @asynccontextmanager
    async def lifespan(app):
        if not await asyncio.to_thread(receiver.ledger.ready):
            raise RuntimeError("수신 원장의 초기화와 물리 경계를 확인해 주세요")
        await asyncio.to_thread(receiver.bind_credentials)
        async with http_client(receiver.verify) as client:
            app.state.client = client
            if not any(endpoint.drain_probe for endpoint in receiver.config.endpoints.values()):
                yield
                return
            drain = asyncio.create_task(receiver.drain(client))
            try:
                yield
            finally:
                drain.cancel()
                with suppress(asyncio.CancelledError):
                    await drain

    app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    @app.exception_handler(sqlite3.Error)
    async def ledger_error(_, error):
        return Response(status_code=503)

    @app.get("/health/ready")
    async def ready():
        return Response(status_code=204 if await asyncio.to_thread(receiver.ledger.ready) else 503)

    @app.post("/nori-control/v1/groups/{group}/fence")
    async def fence(group: str, request: Request):
        if not receiver.controller_allowed(request, group):
            return Response(status_code=403)
        _, body = await _read_request(request, CONTROL_LIMIT, CONTROL_TIMEOUT)
        try:
            params = FenceRequest.model_validate(body)
        except ValueError:
            return Response(status_code=400)
        proof = await asyncio.to_thread(receiver.ledger.fence, group, params.generation, receiver.sign)
        return _reply(proof) if proof is not None else Response(status_code=409)

    @app.post("/nori-control/v1/groups/{group}/calls/{call_id}/{attempt}")
    async def terminal(group: str, call_id: str, attempt: str, request: Request):
        if not receiver.controller_allowed(request, group):
            return Response(status_code=403)
        _, body = await _read_request(request, CONTROL_LIMIT, CONTROL_TIMEOUT)
        try:
            binding = CallBinding.model_validate({key: value for key, value in body.items() if key != "sender"})
            if (
                body.get("sender") != binding.sender or group != binding.group or call_id != binding.call_id
                or attempt != str(binding.attempt)
            ):
                raise ValueError
        except (ValueError, OverflowError):
            return Response(status_code=400)
        state, proof = await asyncio.to_thread(receiver.ledger.terminal, binding, receiver.sign)
        if state == "proof":
            return _reply(proof)
        return Response(status_code=409 if state == "pending" else 404)

    @app.post("/{endpoint_id}/v1/{operation:path}")
    async def infer(endpoint_id: str, operation: str, request: Request):
        endpoint = receiver.config.endpoints.get(endpoint_id)
        if endpoint is None or operation not in OPERATIONS or operation not in endpoint.operations:
            return Response(status_code=404)
        if request.scope.get("raw_path") != f"/{endpoint_id}/v1/{operation}".encode("ascii") or request.scope.get("query_string"):
            return Response(status_code=400)
        try:
            binding = CallBinding.from_request(request)
            deadline = proof_time(binding.deadline).isoformat()
        except (ValueError, OverflowError):
            return Response(status_code=400)
        if binding.group != endpoint.group or not receiver.sender_allowed(request, endpoint_id, binding.generation):
            return Response(status_code=403)
        raw, data = await _read_request(request, REQUEST_LIMIT, UPLOAD_TIMEOUT)
        try:
            if (
                data.get("model") not in endpoint.operations[operation] or data.get("stream", False) is not False
                or (operation == "chat/completions" and (type(data.get("n", 1)) is not int or data.get("n", 1) != 1))
                or (operation == "embeddings" and (not isinstance(data.get("input"), list) or not data["input"]))
                or fingerprint({"path": f"/{operation}", "body": data}) != binding.digest or raw != canonical(data)
            ):
                raise ValueError
        except (ValueError, RecursionError):
            return Response(status_code=400)
        limit = receiver.config.groups[binding.group].limit
        key = (binding.call_id, binding.attempt)
        tracked = observed = False
        accepted = None
        try:
            async with receiver.admission_locks[binding.group]:
                if key in receiver.active:
                    return Response(status_code=409)
                loss_epoch = receiver.loss_epochs[binding.group]
                tracked = True
                accepted = await asyncio.to_thread(
                    receiver.ledger.accept, binding, deadline, limit, endpoint_id, receiver.observes,
                )
                if not accepted:
                    return Response(status_code=409)
                # 원장 수락이 끝난 호출만 관측 중으로 표시해 대기·중복 시도가 격리를 풀지 않게 합니다.
                with receiver.observation_lock:
                    receiver.active[key] = endpoint_id
            # 수락이 먼저 확정되었어도 상류 송신 전에 그룹 관측을 잃었다면 배출 확인까지 보류합니다.
            if receiver.loss_epochs[binding.group] != loss_epoch:
                return Response(status_code=409)
            try:
                result, proof = await receiver.observe(app.state.client, endpoint_id, operation, binding, raw, data)
            except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError):
                # 상류 응답을 확인하지 못한 호출은 살아 있는 예약으로 남겨 중복 전달을 막습니다.
                return Response(status_code=502)
            observed = True
        finally:
            if tracked:
                with receiver.observation_lock:
                    if accepted:
                        del receiver.active[key]
                    # 수락 트랜잭션을 기다리다 취소되어도 늦은 커밋은 분리 호출로 처리합니다.
                    if accepted is not False and not observed:
                        receiver.detached[key] = datetime.now(UTC)
                        receiver.loss_epochs[binding.group] += 1
        terminal = {"X-Nori-Terminal": encode_base64url(canonical(proof))}
        if result is None:
            return Response(status_code=502, headers=terminal)
        return Response(result, media_type="application/json", headers=terminal)

    return app


def from_environment():
    config = ReceiverConfig.model_validate(read_json(Path(os.environ["NORI_MODEL_RECEIVER_CONFIG"]).read_bytes()))
    key = Path(os.environ["NORI_MODEL_RECEIVER_SIGNING_KEY"]).read_text("ascii").strip()
    ca_file = os.getenv("NORI_MODEL_RECEIVER_UPSTREAM_CA")
    return ModelReceiver(
        config, Path(os.environ["NORI_MODEL_RECEIVER_STATE"]), Path(os.environ["NORI_MODEL_RECEIVER_SENDER_DIR"]),
        Path(os.environ["NORI_MODEL_RECEIVER_CONTROL_DIR"]), Path(os.environ["NORI_MODEL_RECEIVER_UPSTREAM_DIR"]),
        Ed25519PrivateKey.from_private_bytes(decode_base64url(key)),
        verify=ssl.create_default_context(cafile=ca_file) if ca_file else True,
    )


def main():
    parser = argparse.ArgumentParser(description="독립 모델 수신 및 세대 차단 서비스")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--initialize-state", action="store_true", help="신규 물리 경계의 영속 원장을 초기화합니다")
    operation.add_argument("--registration", type=Path, help="수신기와 대조할 후보 runtime JSON")
    operation.add_argument("--replace-models", type=Path, help="기존 원장을 이을, 허용 모델만 바꾼 수신기 구성 JSON")
    args = parser.parse_args()
    try:
        receiver = from_environment()
        if args.initialize_state:
            receiver.ledger.initialize(receiver.config.groups)
            return
        if args.replace_models:
            receiver.replace_models(read_json(args.replace_models.read_bytes()))
            return
        if args.registration:
            if not receiver.ledger.ready():
                raise ValueError
            receiver.bind_credentials()
            print(canonical(receiver.registration(read_json(args.registration.read_bytes()))).decode("utf-8"))
            return
        config = uvicorn.Config(
            create_app(receiver), host="0.0.0.0", port=8443, ssl_certfile=os.environ["NORI_MODEL_RECEIVER_TLS_CERT"],
            ssl_keyfile=os.environ["NORI_MODEL_RECEIVER_TLS_KEY"], access_log=False, proxy_headers=False,
            limit_concurrency=128, timeout_keep_alive=5, timeout_graceful_shutdown=20,
        )
        asyncio.run(uvicorn.Server(config).serve(), loop_factory=asyncio.SelectorEventLoop)
    except (KeyError, OSError, ValueError, sqlite3.Error, RecursionError):
        raise SystemExit("모델 수신기의 구성·자격·영속 원장 또는 TLS를 확인해 주세요") from None


if __name__ == "__main__":
    main()
