from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest

from nori_ai_broker import authorization
from nori_ai_broker.json_codec import read_json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "protocol-v2"
DIGESTS = {
    "contract-s1.json": "d2f2edf9af0d55750785782bc42064a06b902c6dbf02ac8d3233064c06d076b0",
    "contract-header.json": "c4b1f501f57f5ffc9cec9be14a7996e5e369645fccdae32d69e8834046563a8e",
    "contract-tc.json": "f74e4968207a57dcbce0b1f2f8ae54e68bfa372c20e19e5b1833e808ae6341ea",
    "decision-request.json": "de37706bf401a22c8e7287dd73ad7728b6c533d2af21ce1ffdc30973eefde0cb",
    "decision-response-allow.json": "2b741a7490ca62d5b93a6da0965134e18858c64cc4162de86382281226044618",
    "decision-response-mixed.json": "f81ba3ef6f69d7d5fec4cbbca821b711d1afa362c546ff5401a68a8d6caa8938",
    "decision-response-unavailable.json": "3d7470af2613a15adfb2e1478f15ca91a40721f1307e2d1b765ec9eb877ef634",
}


def test_fixture_digests():
    assert sorted(path.name for path in FIXTURES.iterdir()) == sorted(DIGESTS)
    assert {name: sha256((FIXTURES / name).read_bytes()).hexdigest() for name in DIGESTS} == DIGESTS


def _decision_request():
    return read_json((FIXTURES / "decision-request.json").read_bytes())


def test_decision_body_matches_golden_bytes():
    request = _decision_request()
    scopes = [authorization.Scope.load(scope | {"requiredPermissions": []}) for scope in request["scopes"]]
    actual = authorization.decision_body(
        system_id=request["systemId"], subject=request["subject"], job_id=UUID(request["jobId"]),
        purpose=authorization.Purpose(request["purpose"]), boundary=UUID(request["boundaryId"]), attempt=request["attempt"],
        expires=datetime.fromisoformat(request["expiresAt"]), scopes=scopes, input_digest=request["inputDigest"],
        pdg=request["permissionDigest"], delegation=request["delegationId"], assertion=request["actorAssertion"],
    )
    assert actual == (FIXTURES / "decision-request.json").read_bytes()


@pytest.mark.parametrize("suffix, verdicts, verdict, revision", [
    ("allow", ("ALLOW", "ALLOW", "ALLOW"), "ALLOW", 7),
    ("mixed", ("ALLOW", "DENY", "UNKNOWN"), "DENY", 7),
    ("unavailable", ("UNKNOWN", "UNKNOWN", "UNKNOWN"), "UNKNOWN", 0),
])
def test_parse_decision_fixtures(suffix, verdicts, verdict, revision):
    request = _decision_request()
    payload = read_json((FIXTURES / f"decision-response-{suffix}.json").read_bytes())
    bound = {key: value for key, value in request.items() if key not in {"delegationId", "actorAssertion"}}
    expires = datetime.fromisoformat(request["expiresAt"])
    decision = authorization.parse_decision(bound, 200, payload, expires, now=expires - timedelta(seconds=1))
    assert (decision.verdicts, decision.verdict, decision.policy_revision) == (verdicts, verdict, revision)
    assert decision.decision_id == (UUID(payload["decisionId"]) if revision else None)
    assert authorization.parse_decision(bound, 200, payload, expires, now=expires).verdicts == ("UNKNOWN",) * 3


def test_zero_revision_allows_deny_but_not_allow():
    bound = {key: value for key, value in _decision_request().items() if key not in {"delegationId", "actorAssertion"}}
    expires = datetime.fromisoformat(bound["expiresAt"])
    payload = bound | {"decisionId": None, "policyRevision": 0, "verdicts": ["DENY", "UNKNOWN", "UNKNOWN"]}
    read = lambda response: authorization.parse_decision(bound, 200, response, expires, now=expires - timedelta(seconds=1))
    assert read(payload).verdicts == ("DENY", "UNKNOWN", "UNKNOWN")
    assert read(payload | {"verdicts": ["ALLOW", "DENY", "UNKNOWN"]}).verdicts == ("UNKNOWN",) * 3
