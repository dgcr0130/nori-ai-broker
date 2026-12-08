from uuid import uuid4

import psycopg
import pytest

pytestmark = pytest.mark.postgres

QUESTION = "설비 상태를 보여 주세요"
CONTEXT = {
    "timezone": "+09:00", "referenceTime": "2026-12-08T12:30:01.000000001+09:00",
    "timeWindow": {
        "from": "2026-12-08T12:30:01.000000001+09:00",
        "to": "2026-12-08T12:30:01.000000002+09:00",
    },
}


def test_three_admission_routes_and_conversation_envelopes(broker, signers, database):
    signer, other = signers
    client = broker.client
    created = client.post("/v1/conversations", headers=signer.headers())
    assert created.status_code == 201
    conversation = created.json()
    assert set(conversation) == {"id", "ownerSystem", "ownerActorRef", "createdAt", "updatedAt", "status"}
    assert conversation["ownerSystem"] == signer.system
    assert conversation["ownerActorRef"] == "actor"
    assert conversation["status"] == "ACTIVE"
    cid = conversation["id"]
    paths = ["/v1/query", "/v1/analyses", f"/v1/conversations/{cid}/messages"]
    for i, path in enumerate(paths):
        headers = signer.headers(job=True, key=f"admit-{i}")
        if i == 0:
            assertion = headers.pop("X-Actor-Assertion")
        result = client.post(path, headers=headers, json={
            "query": QUESTION if i else f"{QUESTION} 이름: 합성사용자",
            "conversationId": cid,
            "options": {"allowTools": None, "unrecognized": "제외"},
            "context": {**CONTEXT, "unrecognized": "제외"},
            "resourceRefs": [{"type": "equipment", "ref": f"system://{signer.system}/equipment/E-1", "extra": "제외"}],
            "authorizedSystems": [signer.system],
            **({"contextRef": assertion} if i == 0 else {}),
        })
        assert result.status_code == 202
        assert set(result.json()) == {"jobId", "conversationId", "messageId", "queuePosition"}
        assert result.json()["conversationId"] == cid
        assert result.json()["queuePosition"] == i + 1

    _, db = database
    stored = db.execute("SELECT path, request_fields FROM broker.job ORDER BY created_at").fetchall()
    assert [entry["path"] for entry in stored] == paths
    expected = {
        "options": {"allowTools": None}, "context": CONTEXT,
        "resourceRefs": [{"type": "equipment", "ref": f"system://{signer.system}/equipment/E-1"}],
    }
    assert all(entry["request_fields"] == expected for entry in stored)
    view = client.get(f"/v1/conversations/{cid}", headers=signer.headers()).json()
    assert set(view) == {"conversation", "messages"}
    assert len(view["messages"]) == 3
    assert view["messages"][0]["content"] == QUESTION + " [마스킹]"
    assert {m["role"] for m in view["messages"]} == {"user"}

    listed = client.get("/v1/conversations", headers=signer.headers()).json()
    assert listed["nextAfter"] is None
    assert listed["items"][0]["title"] == view["messages"][0]["content"]
    for outsider in (signer.headers(subject="other"), other.headers()):
        response = client.get(f"/v1/conversations/{cid}", headers=outsider)
        assert response.status_code == 404 and response.content == b""
        assert client.get("/v1/conversations", headers=outsider).json()["items"] == []

    new = client.post(
        "/v1/query", headers=signer.headers(job=True),
        params={"conversation_id": cid}, json={"query": QUESTION},
    )
    assert new.status_code == 202 and new.json()["conversationId"] != cid


def test_pagination_and_cursor_owner_across_replica(broker, launch, signers):
    signer, other = signers
    for _ in range(3):
        assert broker.client.post("/v1/conversations", headers=signer.headers()).status_code == 201
    first = broker.client.get("/v1/conversations?limit=1", headers=signer.headers()).json()
    assert first["items"][0]["title"] is None and first["nextAfter"]
    after = first["nextAfter"]
    with launch() as second:
        page = second.client.get("/v1/conversations", headers=signer.headers(), params={"after": after}).json()
        assert page["nextAfter"] is None
        assert len(page["items"]) == 2
        assert first["items"][0]["id"] not in {i["id"] for i in page["items"]}
    for headers in (other.headers(), signer.headers(subject="other")):
        assert broker.client.get("/v1/conversations", headers=headers, params={"after": after}).status_code == 400
    for values in ({"after": "tampered"}, {"limit": 0}, {"limit": 101}, {"limit": "1.5"}):
        assert broker.client.get("/v1/conversations", headers=signer.headers(), params=values).status_code == 400


def test_unknown_foreign_and_cancelled_job_wire(broker, signers):
    first, second = signers
    client = broker.client
    admitted = client.post("/v1/query", headers=first.headers(job=True), json={"query": QUESTION}).json()
    job, conversation = admitted["jobId"], admitted["conversationId"]
    path = f"/v1/analyses/{job}"
    response = client.get(path, headers=first.headers())
    assert response.status_code == 200
    assert response.json() == {
        "jobId": job, "jobStatus": "QUEUED", "createdAt": response.json()["createdAt"],
        "terminalAt": None, "result": None,
    }
    for candidate in (str(uuid4()), "old-job-id"):
        response = client.get(f"/v1/analyses/{candidate}", headers=first.headers())
        assert response.status_code == 404 and response.content == b""
    for headers in (second.headers(), first.headers(subject="other")):
        for method, route in (("GET", path), ("POST", path + "/cancel"), ("GET", path + "/events")):
            response = client.request(method, route, headers=headers)
            assert response.status_code == 404 and response.content == b""
    active = client.delete(f"/v1/conversations/{conversation}", headers=first.headers())
    assert active.status_code == 409 and active.json() == {"errorCode": "CONVERSATION_ACTIVE"}
    cancelled = client.post(path + "/cancel", headers=first.headers())
    assert cancelled.status_code == 204 and cancelled.content == b""
    response = client.get(path, headers=first.headers()).json()
    assert response["jobStatus"] == "CANCELLED" and response["result"] is None and response["terminalAt"]
    repeated = client.post(path + "/cancel", headers=first.headers())
    assert repeated.status_code == 404 and repeated.content == b""
    assert client.delete(f"/v1/conversations/{conversation}", headers=first.headers()).status_code == 204
    for target in (path, path + "/events", f"/v1/conversations/{conversation}"):
        response = client.get(target, headers=first.headers())
        assert response.status_code == 404 and response.content == b""


@pytest.mark.parametrize("patch", [
    {"query": None}, {"query": " \t"}, {"query": "\x00"},
    {"options": {"allowTools": 0}}, {"resourceRefs": {}},
    {"resourceRefs": [{"type": "equipment", "ref": "system://system-b/dev"}]},
    {"resourceRefs": [{"type": "equipment", "ref": "system://system-a/dev?secret=x"}]},
    {"resourceRefs": [{"type": "password=test", "ref": "dev"}]},
    {"context": {"timezone": "America/New_York", "referenceTime": "2026-03-08T02:30"}},
    {"context": {"timezone": "America/New_York", "referenceTime": "2026-11-01T01:30"}},
    {"context": {"timezone": "Asia/Seoul", "referenceTime": "2026-12-08T25:00:00"}},
    {"context": {"timezone": "+19:00", "referenceTime": "2026-12-08T15:00:00"}},
    {"context": {**CONTEXT, "timeWindow": {"from": "2026-12-08T00:00:00.000000002Z",
                                          "to": "2026-12-08T00:00:00.000000001Z"}}},
])
def test_bad_input_has_no_job(broker, signers, database, patch):
    signer = signers[0]
    response = broker.client.post("/v1/query", headers=signer.headers(job=True), json={"query": QUESTION, **patch})
    assert response.status_code == 400 and response.json() == {"message": "요청 입력을 확인해 주세요"}
    assert database[1].execute("SELECT count(*) AS n FROM broker.job").fetchone()["n"] == 0


def test_app_role_cannot_migrate_or_open_other_database(database):
    app, owner = database
    with psycopg.connect(app, autocommit=True) as db:
        assert db.execute("SELECT current_user, current_database()").fetchone() == ("nori_broker_app", "nori_ai_broker")
        for statement in (
            "CREATE TABLE broker.no_access(id int)",
            "CREATE TABLE public.no_access(id int)",
            "CREATE TEMP TABLE no_access(id int)",
            "CREATE DATABASE no_access",
            "SET ROLE nori_broker_migrator",
            "SELECT * FROM broker.audit_event",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute(statement)
        assert db.execute("SELECT has_database_privilege(current_user, 'postgres', 'CONNECT')").fetchone() == (False,)
    assert owner.execute(
        "SELECT has_schema_privilege('nori_broker_migrator', 'broker', 'CREATE') AS allowed"
    ).fetchone()["allowed"]
