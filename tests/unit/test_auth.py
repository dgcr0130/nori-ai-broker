import json

import pytest

from nori_ai_broker.auth import AuthRejected, assertion_from, is_job_path, verify_actor, verify_service
from nori_ai_broker.registration import RegistrationRevision

NOW = 1_766_000_000_000_000_001


def test_es256_service_binding_multiple_public_keys_and_exact_time(signers, registration):
    primary, other = signers
    system = verify_service([f"Bearer {primary.service}"], registration)
    claims = primary.claims(delegation=True, now_ns=NOW)
    claims["aud"] = ["ai-gateway"]
    actor = verify_actor(primary.sign(claims), system, job=True, clock=lambda: NOW)
    assert actor.subject == "actor"
    assert actor.system_id == primary.system
    assert actor.delegation == claims["dlg"]
    assert actor.permission_digest == claims["pdg"]
    assert actor.permissions == {"AI_READ"}
    assert actor.expires_ns == NOW + 60_000_000_000
    with pytest.raises(AuthRejected, match="거절") as rejected:
        verify_actor(other.sign(other.claims(now_ns=NOW)), system, job=False, clock=lambda: NOW)
    assert rejected.value.reason == "SIGNATURE_INVALID"
    with pytest.raises(AuthRejected) as rejected:
        verify_actor(primary.sign(claims, header={"alg": "RS256", "kid": "alternate"}), system,
                     job=True, clock=lambda: NOW)
    assert rejected.value.reason == "ALGORITHM_NOT_ALLOWED"


@pytest.mark.parametrize(("delay", "lifetime", "reason"), [
    (1, 60_000_000_000, "ASSERTION_TIME_INVALID"),
    (-60_000_000_000, 60_000_000_000, "ASSERTION_EXPIRED"),
    (0, 60_000_000_001, "ASSERTION_LIFETIME_INVALID"),
    (0, 0, "ASSERTION_LIFETIME_INVALID"),
])
def test_numeric_dates_are_nanosecond_exact(signers, registration, delay, lifetime, reason):
    signer = signers[0]
    claims = signer.claims(now_ns=NOW + delay, duration_ns=lifetime)
    with pytest.raises(AuthRejected) as rejected:
        verify_actor(signer.sign(claims), registration.systems[signer.system], job=False, clock=lambda: NOW)
    assert rejected.value.reason == reason


@pytest.mark.parametrize(("change", "reason"), [
    ({"iss": "다른 발급자"}, "ISSUER_INVALID"),
    ({"aud": ["ai-gateway", "other"]}, "AUDIENCE_INVALID"),
    ({"sub": "사용자"}, "SUBJECT_INVALID"),
    ({"scope": ["READ"]}, "READ_SCOPE_INVALID"),
    ({"perm": [None]}, "PERMISSIONS_INVALID"),
    ({"pdg": "A" * 64}, "PDG_INVALID"),
    ({"sys": "system-b"}, "SYSTEM_SCOPE_MISMATCH"),
    ({"dlg": None}, "DELEGATION_FORBIDDEN"),
    ({"iat": '"1766000000"'}, "ASSERTION_TIME_INVALID"),
    ({"iat": "1766000000.0000000001"}, "ASSERTION_TIME_INVALID"),
])
def test_claim_validation(signers, registration, change, reason):
    signer = signers[0]
    token = signer.sign(signer.claims(now_ns=NOW) | change)
    with pytest.raises(AuthRejected) as rejected:
        verify_actor(token, registration.systems[signer.system], job=False, clock=lambda: NOW)
    assert rejected.value.reason == reason
    assert rejected.value.status == (403 if reason == "SYSTEM_SCOPE_MISMATCH" else 401)


@pytest.mark.parametrize("parameter", ["jku", "jwk", "x5u"])
def test_untrusted_key_reference_is_refused_even_when_null(signers, registration, parameter):
    signer = signers[0]
    token = signer.sign(header={parameter: None})
    with pytest.raises(AuthRejected) as rejected:
        verify_actor(token, registration.systems[signer.system], job=False)
    assert rejected.value.reason == "UNTRUSTED_KEY_REFERENCE"


@pytest.mark.parametrize("payload", [
    '{"iat":1,"iat":1,"exp":2}',
    b'{"iat":1,"exp":2,"sub":"\xff"}',
    '{"iat":1,"exp":2} {}',
])
def test_strict_original_signed_payload(payload, signers, registration):
    signer = signers[0]
    with pytest.raises(AuthRejected) as rejected:
        verify_actor(signer.sign(payload=payload), registration.systems[signer.system], job=False)
    assert rejected.value.reason == "ASSERTION_TIME_INVALID"


def test_assertion_transport_and_job_route():
    assert assertion_from([], {"contextRef": "assertion"}) == "assertion"
    assert assertion_from(["assertion"], {}) == "assertion"
    with pytest.raises(AuthRejected):
        assertion_from(["assertion"], {"contextRef": None})
    with pytest.raises(AuthRejected):
        assertion_from(["assertion", "assertion"], {})
    assert is_job_path("POST", "/v1/query")
    assert is_job_path("POST", "/v1/analyses")
    assert is_job_path("POST", "/v1/conversations/test/messages")
    assert not is_job_path("POST", "/v1/conversations")
    assert not is_job_path("GET", "/v1/analyses")
    assert not is_job_path("POST", "/v1/analyses/test/cancel")


@pytest.mark.parametrize("modification", ["duplicate-jwk", "nested-private", "bad-algorithm", "duplicate-service",
                                          "duplicate-service-invalid-entry", "unknown-field"])
def test_registration_fails_closed(registration_files, signers, modification):
    path, config = registration_files
    primary, other = signers
    jwks_path = path.parent / f"{primary.system}.jwks"
    jwks = json.loads(jwks_path.read_bytes())
    if modification == "duplicate-jwk":
        jwks["keys"].append(jwks["keys"][0])
    elif modification == "nested-private":
        jwks["extra"] = [{"d": None}]
    elif modification == "bad-algorithm":
        jwks["keys"][0]["alg"] = "ES384"
    elif modification.startswith("duplicate-service"):
        config["systems"][primary.system]["serviceTokenSha256File"] = f"{other.system}.hash"
        if modification == "duplicate-service-invalid-entry":
            config["systems"][primary.system].pop("actorJwksFile")
    elif modification == "unknown-field":
        config["systems"][primary.system]["unexpected"] = True
    path.write_text(json.dumps(config), "utf-8")
    jwks_path.write_text(json.dumps(jwks), "utf-8")
    if modification.startswith("duplicate-service"):
        with pytest.raises(ValueError, match="자격 파일") as error:
            RegistrationRevision.from_file(path)
        assert error.value.__cause__ is None
    else:
        registered = RegistrationRevision.from_file(path)
        assert registered.invalid == {primary.system}
        assert set(registered.systems) == {other.system}
