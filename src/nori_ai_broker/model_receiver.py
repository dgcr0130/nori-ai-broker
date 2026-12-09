import argparse
import asyncio
import hmac
import logging
import os
import re
import sqlite3
import ssl
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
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
OPERATIONS = {"chat/completions", "embeddings"}
Counter = Annotated[int, Field(ge=1, le=2**63 - 1)]
CredentialFile = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Operation = Literal["chat/completions", "embeddings"]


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
        identity = fingerprint({
            "base_url": config.base_url, "controller_key": self.public_key,
            "groups": {name: group.model_dump(exclude={"limit"}) for name, group in config.groups.items()},
            "endpoints": {
                name: endpoint.model_dump(exclude={"timeout_seconds"}) for name, endpoint in config.endpoints.items()
            },
        })
        self.ledger = ReceiverLedger(state, identity)

    def sign(self, body):
        return {"body": body, "signature": encode_base64url(self._signer.sign(canonical(body)))}

    def registration(self, raw):
        runtime = RuntimeConfig.model_validate(raw)
        config = self.config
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
                    result = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=65536):
                        if len(result) + len(chunk) > RESPONSE_LIMIT:
                            raise ValueError("상류 모델 응답 크기 한도를 넘었습니다")
                        result.extend(chunk)
            completed_at = datetime.now(UTC).isoformat()
            phase = "response_contract"
            _verify_completion(operation, data, read_json(result))
        except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError) as failure:
            # 종료 증거가 없는 경우에도 어느 경계까지 도달했는지 자격과 본문을 제외하고 남깁니다.
            LOGGER.warning(
                "모델 서버 응답 미확인 call_id=%s attempt=%s endpoint=%s phase=%s upstream_status=%s error_type=%s",
                binding.call_id, binding.attempt, endpoint_id, phase, upstream_status, type(failure).__name__,
            )
            raise
        proof = await asyncio.to_thread(self.ledger.complete, binding, completed_at, sha256(result).hexdigest(), self.sign)
        return bytes(result), proof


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
            yield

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
        proof = await asyncio.to_thread(receiver.ledger.terminal, binding, receiver.sign)
        return _reply(proof) if proof is not None else Response(status_code=404)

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
        if not await asyncio.to_thread(receiver.ledger.accept, binding, deadline, limit, endpoint_id):
            return Response(status_code=409)
        try:
            result, proof = await receiver.observe(app.state.client, endpoint_id, operation, binding, raw, data)
        except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError):
            # 상류 응답을 확인하지 못한 호출은 살아 있는 예약으로 남겨 중복 전달을 막습니다.
            return Response(status_code=502)
        return Response(
            result, media_type="application/json", headers={"X-Nori-Terminal": encode_base64url(canonical(proof))},
        )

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
    args = parser.parse_args()
    try:
        receiver = from_environment()
        if args.initialize_state:
            receiver.ledger.initialize(receiver.config.groups)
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
