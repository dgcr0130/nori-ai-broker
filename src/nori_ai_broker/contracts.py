import asyncio
import logging
import re
from dataclasses import dataclass, replace
from hashlib import sha256
from types import MappingProxyType
from typing import Mapping

import httpx
import yaml

from .json_codec import canonical_json, read_json
from .knowledge.source import DocumentSource, parse_sources
from .registration import (
    PERMISSION, SHA256, HostRegistration, RegistrationRevision, SystemRegistration, ToolContract,
    WorkflowRegistration, _workflow,
)
from .wire import ApiProblem

CONTRACT_KEYS = frozenset({"version", "systemId", "reviewPermission", "tools", "contractDigest"})
TOOL_KEYS = frozenset({"toolId", "inputSchema", "outputSchema", "requiredPermissions"})
TOOL_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
SCHEMA = re.compile(r"[A-Za-z0-9_:.,-]{1,4096}")
MAX_CONTRACT_BYTES = 256 * 1024
CONTRACT_REFRESH_SECONDS = 30
LOGGER = logging.getLogger(__name__)


def configure_contract_logging():
    logging.basicConfig(format="%(levelname)s %(message)s")
    LOGGER.setLevel(logging.INFO)


@dataclass(frozen=True)
class HostContract:
    system_id: str
    review_permission: str
    tools: Mapping[str, ToolContract]
    digest: str


def contract_digest(system_id: str, review_permission: str, tools: Mapping[str, ToolContract]) -> str:
    lines = ["nori-ai-contract/1", f"system:{system_id}", f"review:{review_permission}"]
    lines += [f"tool:{tools[tool_id].digest(tool_id)}" for tool_id in sorted(tools)]
    return sha256("".join(f"{line}\n" for line in lines).encode("utf-8")).hexdigest()


def validate_contract(system: SystemRegistration, payload: object) -> HostContract:
    if (not isinstance(payload, dict) or payload.keys() != CONTRACT_KEYS or payload["version"] != "1"
            or payload["systemId"] != system.system_id):
        raise ValueError("CONTRACT_INVALID")
    review, raw_tools, digest = payload["reviewPermission"], payload["tools"], payload["contractDigest"]
    if (not isinstance(review, str) or not PERMISSION.fullmatch(review)
            or not isinstance(raw_tools, list) or not 1 <= len(raw_tools) <= 128):
        raise ValueError("CONTRACT_INVALID")
    tools = {}
    for raw in raw_tools:
        if not isinstance(raw, dict) or raw.keys() != TOOL_KEYS:
            raise ValueError("CONTRACT_INVALID")
        tool_id, required = raw["toolId"], raw["requiredPermissions"]
        schemas = (raw["inputSchema"], raw["outputSchema"])
        if (not isinstance(tool_id, str) or not TOOL_ID.fullmatch(tool_id) or tools and tool_id <= next(reversed(tools))
                or any(not isinstance(schema, str) or not SCHEMA.fullmatch(schema) for schema in schemas)
                or not isinstance(required, list)
                or any(not isinstance(code, str) or not PERMISSION.fullmatch(code) for code in required)
                or required != sorted(set(required))
                or not required and (schemas[0] != "self.v1" or tool_id.startswith("document."))):
            raise ValueError("CONTRACT_INVALID")
        tools[tool_id] = ToolContract(*schemas, frozenset(required))
    if not isinstance(digest, str) or not SHA256.fullmatch(digest) or contract_digest(system.system_id, review, tools) != digest:
        raise ValueError("CONTRACT_INVALID")
    return HostContract(system.system_id, review, MappingProxyType(tools), digest)


async def fetch_contract(http: httpx.AsyncClient, system: SystemRegistration) -> HostContract:
    host = system.host
    if host is None:
        raise ValueError("CONTRACT_UNAVAILABLE")
    try:
        async with asyncio.timeout(3), http.stream(
            "GET", host.contract_url, follow_redirects=False, timeout=3,
            headers={"Authorization": f"Bearer {host.token}", "Accept-Encoding": "identity"},
        ) as response:
            if response.status_code != 200:
                raise ValueError("CONTRACT_UNAVAILABLE")
            if (response.headers.get("content-type", "").partition(";")[0].lower() != "application/json"
                    or response.headers.get("content-encoding", "identity").lower() != "identity"):
                raise ValueError("CONTRACT_INVALID")
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > MAX_CONTRACT_BYTES:
                    raise ValueError("CONTRACT_INVALID")
                body.extend(chunk)
    except (httpx.HTTPError, TimeoutError):
        raise ValueError("CONTRACT_UNAVAILABLE") from None
    try:
        payload = read_json(body)
        if canonical_json(payload) != body:
            raise ValueError
        contract = validate_contract(system, payload)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError("CONTRACT_INVALID") from None
    if contract.digest != host.contract_digest:
        raise ValueError(f"CONTRACT_MISMATCH observed={contract.digest}")
    return contract


@dataclass(frozen=True)
class OpenSystem:
    host: HostRegistration | None
    review_permission: str | None
    workflow: WorkflowRegistration | None
    sources: tuple[DocumentSource, ...]


class ContractRegistry:
    def __init__(self, registration: RegistrationRevision):
        self.registration = registration
        self._open: dict[str, OpenSystem] = {}
        self._reported: set[str] = set()
        self._lock = asyncio.Lock()

    def get(self, system_id: str) -> OpenSystem | None:
        return self._open.get(system_id)

    def checked(self, system_id: str) -> bool:
        return system_id in self._open or system_id in self._reported

    async def refresh_periodically(self, http: httpx.AsyncClient, *, first_started: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        started = first_started
        while True:
            if started is not None:
                await asyncio.sleep(max(0, started + CONTRACT_REFRESH_SECONDS - loop.time()))
            started = loop.time()
            await self.refresh(http)

    async def refresh(self, http: httpx.AsyncClient) -> None:
        async with self._lock:
            await asyncio.gather(*(self._refresh(http, system) for system in self.registration.systems.values()
                                   if system.system_id not in self._open))

    async def _refresh(self, http, system):
        system_id = system.system_id
        host = system.host
        review = None
        reason = "WORKFLOW_INVALID"
        try:
            if host is not None:
                reason = "CONTRACT_INVALID"
                contract = await fetch_contract(http, system)
                host, review = replace(host, tools=contract.tools), contract.review_permission
            reason = "WORKFLOW_INVALID"
            workflow = _workflow(system.workflow_bytes, host, owner_system=system_id)[0] if system.workflow_bytes is not None else None
            reason = "SOURCES_INVALID"
            sources = parse_sources(system_id, system.document_entries, host)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError, re.error,
                yaml.YAMLError, ApiProblem) as failure:
            if reason == "CONTRACT_INVALID" and isinstance(failure, ValueError):
                reason = str(failure)
            if system_id not in self._reported:
                LOGGER.info("system=%s state=CLOSED reason=%s", system_id, reason)
                self._reported.add(system_id)
        else:
            self._open[system_id] = OpenSystem(host, review, workflow, sources)
            LOGGER.info("system=%s state=OPEN reason=VERIFIED", system_id)
