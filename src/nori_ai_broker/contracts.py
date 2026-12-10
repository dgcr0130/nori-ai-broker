import re
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from typing import Mapping

from .registration import PERMISSION, SHA256, SystemRegistration, ToolContract

CONTRACT_KEYS = frozenset({"version", "systemId", "reviewPermission", "tools", "contractDigest"})
TOOL_KEYS = frozenset({"toolId", "inputSchema", "outputSchema", "requiredPermissions"})
TOOL_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
SCHEMA = re.compile(r"[A-Za-z0-9_:.,-]{1,4096}")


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
        if (not isinstance(tool_id, str) or not TOOL_ID.fullmatch(tool_id) or tools and tool_id <= list(tools)[-1]
                or any(not isinstance(schema, str) or not SCHEMA.fullmatch(schema) for schema in schemas)
                or not isinstance(required, list)
                or any(not isinstance(code, str) or not PERMISSION.fullmatch(code) for code in required)
                or required != sorted(set(required))
                or not required and (schemas[0] != "self.v1" or tool_id.startswith("document."))):
            raise ValueError("CONTRACT_INVALID")
        # 계약에 실린 도구만 사용 가능하므로 enabled는 항상 참이다.
        tools[tool_id] = ToolContract(*schemas, frozenset(required), True)
    if not isinstance(digest, str) or not SHA256.fullmatch(digest) or contract_digest(system.system_id, review, tools) != digest:
        raise ValueError("CONTRACT_INVALID")
    return HostContract(system.system_id, review, MappingProxyType(tools), digest)
