from pathlib import Path

import pytest

from nori_ai_broker.contracts import contract_digest, validate_contract
from nori_ai_broker.json_codec import read_json
from nori_ai_broker.registration import SystemRegistration, ToolContract

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "protocol-v2"
S1_TOOL_DIGESTS = {
    "a.read": "42c6c7ec2aa598162b2f284baae512250b7fbd2cf9362c6e826a267a49856869",
    "document.x": "f06d3ce045bac4a5cf7d558c89e5fef9edd30bc83f0cd5dc598b5312cfdbaa99",
}


def fixture(name):
    return read_json((FIXTURES / name).read_bytes())


def system(system_id):
    return SystemRegistration(system_id, "issuer", b"", {}, 1, True, "fixture", "0" * 64)


@pytest.mark.parametrize("name, system_id, review, digest", [
    ("contract-s1.json", "S1", "R_REVIEW", "7f616a31bcc78d680f33296112d08d5a9217ce3c186448d5d2d1767390937798"),
    ("contract-header.json", "HeaderExample", "DEMO_REVIEW",
     "5050a9e29525329227457a15ba0503b9750a456b555bd4eb0842a5726fa03027"),
    ("contract-tc.json", "TC", "AI_REVIEW", "419760aaee69a547c48ff9d445e25ba28022509009857dd7a3799552c91b28d5"),
])
def test_contract_digest_goldens(name, system_id, review, digest):
    payload = fixture(name)
    tools = {
        item["toolId"]: ToolContract(item["inputSchema"], item["outputSchema"], frozenset(item["requiredPermissions"]))
        for item in payload["tools"]
    }
    assert contract_digest(system_id, review, tools) == digest
    contract = validate_contract(system(system_id), payload)
    assert (contract.system_id, contract.review_permission, contract.digest) == (system_id, review, digest)
    assert dict(contract.tools) == tools
    if system_id == "S1":
        assert {tool_id: tool.digest(tool_id) for tool_id, tool in contract.tools.items()} == S1_TOOL_DIGESTS


def _tools(payload, change):
    return payload | {"tools": change(payload["tools"])}


@pytest.mark.parametrize("change", [
    lambda payload: payload | {"extra": 1},
    lambda payload: payload | {"version": "2"},
    lambda payload: payload | {"version": 1},
    lambda payload: payload | {"reviewPermission": "r_review"},
    lambda payload: payload | {"contractDigest": payload["contractDigest"].upper()},
    lambda payload: payload | {"contractDigest": "0" * 64},
    lambda payload: _tools(payload, lambda tools: []),
    lambda payload: _tools(payload, lambda tools: tools[::-1]),
    lambda payload: _tools(payload, lambda tools: [tools[0], *tools]),
    lambda payload: _tools(payload, lambda tools: [tools[0] | {"enabled": True}, *tools[1:]]),
    lambda payload: _tools(payload, lambda tools: [tools[0] | {"requiredPermissions": "R_READ"}, *tools[1:]]),
])
def test_validate_contract_rejects_invalid_payloads(change):
    with pytest.raises(ValueError, match="^CONTRACT_INVALID$"):
        validate_contract(system("S1"), change(fixture("contract-s1.json")))


def test_validate_contract_rejects_other_system():
    with pytest.raises(ValueError, match="^CONTRACT_INVALID$"):
        validate_contract(system("HeaderExample"), fixture("contract-s1.json"))


def test_tc_registration_digest_matches_contract_fixture():
    path = FIXTURES.parents[2] / "deploy/helm/nori-ai-broker/files/registration.tc.json"
    registered = read_json(path.read_bytes())["systems"]["TC"]["host"]
    assert registered["contractDigest"] == fixture("contract-tc.json")["contractDigest"]
