import asyncio
import json
import os
import secrets
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from nori_ai_broker.authorization import ExecutionIdentity, utc_text
from nori_ai_broker.json_codec import encode_base64url
from nori_ai_broker.registration import RegistrationRevision
from nori_ai_broker.runtime import activate_runtime
from nori_ai_broker.db import open_pool
from nori_ai_broker.worker import claim_job

pytestmark = pytest.mark.postgres
TOOL = "example.read"
PERMISSIONS = ["EQP_READ", "MODEL_READ"]
PDG = sha256("\n".join(PERMISSIONS).encode()).hexdigest()


class Host:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.allow = Event()
        self.allow.set()
        self.complete = Event()
        self.complete.set()
        self.approval_seen = Event()
        self.received = Event()
        self.calls = []
        self.denied_fields = set()
        self.error = None
        self.response_status = 200

    def reply(self, path, body):
        if path.endswith("/access-decisions"):
            if body["purpose"] == "QUERY_SEND":
                self.approval_seen.set()
                assert self.allow.wait(5)
            protected = body["scopes"]
            allowed = all((scope["rowId"], scope["fieldId"]) not in self.denied_fields for scope in protected)
            echoed = {key: item for key, item in body.items() if key not in ("delegationId", "actorAssertion")}
            response = echoed | {"policyRevision": 1, "verdict": "ALLOW" if allowed else "DENY", "decisionId": str(uuid4())}
            return 200, response | (self.error or {})
        self.calls.append(body)
        self.received.set()
        assert self.complete.wait(5)
        status = self.response_status
        response = {key: body[key] for key in ("version", "systemId", "jobId", "toolId")}
        response |= {
            "observedAt": utc_text(datetime.now(UTC)),
            "status": "SUCCESS" if status == 200 else "SOURCE_UNAVAILABLE",
            "data": {"items": [{"ref": "row:1", "text": "fixture", "values": {"a": "first", "b": "second"}}]} if status == 200 else None,
            "errorCode": None if status == 200 else "SOURCE_BUSY",
            "missingFields": [], "warnings": [], "retentionMeta": {"missingRanges": [], "unverifiedRanges": []},
        }
        return status, response


@contextmanager
def run_host():
    host = Host()

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer " + host.token
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body["jobId"] == self.headers["X-Request-Id"]
            assert body["subject"] == self.headers["X-Actor-Subject"]
            if body.get("delegationId") is not None:
                assert body["delegationId"] == self.headers["X-Delegation-Id"]
            code, data = host.reply(self.path, body)
            content = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    host.url = "http://127.0.0.1:" + str(server.server_port)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield host
    finally:
        host.allow.set()
        host.complete.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def register(registration_files, hosts):
    path, raw = registration_files
    for system, (url, token, output, slots) in hosts.items():
        token_path = path.parent / f"{system}-outbound"
        token_path.write_text(token, encoding="utf-8")
        raw["systems"][system]["host"] = {
            "queryUrl": url + "/internal/ai/v1/query",
            "accessDecisionUrl": url + "/internal/ai/v1/access-decisions",
            "serviceTokenFile": token_path.name,
            "credentialRef": system + "-host",
            "maxConcurrent": slots,
            "tools": {TOOL: {"inputSchema": "resource:string", "outputSchema": output,
                             "requiredPermissions": PERMISSIONS, "enabled": True}},
        }
    if revision := os.environ.get("NORI_PAIRED_REGISTRATION_REVISION"):
        raw["revision"] = revision
    path.write_text(json.dumps(raw), encoding="utf-8")
    return RegistrationRevision.from_file(path)


async def activate(hosted, receiver):
    config = receiver.config(hosted)
    async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
        return await activate_runtime(pool, config, receiver.evidence(config), hosted)


def job_headers(signer, subject, delegation=None):
    claims = signer.claims(subject, delegation=True)
    # 루프백 정책 시험에만 Java 위임과 같은 시각 형식을 제공하고 실제 호스트 시험은 발급 원본을 전달합니다.
    claims["dlg"] = delegation or encode_base64url(b"\x01" + int(time()).to_bytes(8) + bytes(80))
    claims["perm"] = PERMISSIONS
    claims["pdg"] = PDG
    return signer.headers(claims=claims)


def current_headers(signer, subject, permissions=PERMISSIONS):
    claims = signer.claims(subject)
    claims["perm"] = permissions
    claims["pdg"] = sha256("\n".join(sorted(permissions)).encode()).hexdigest()
    return signer.headers(claims=claims)


def submit(api, signer, subject, delegation=None):
    response = api.client.post("/v1/query", headers=job_headers(signer, subject, delegation), json={"query": "상태 조회"})
    assert response.status_code == 202
    job_id = UUID(response.json()["jobId"])
    job = api.run(claim_job(api.app.state.jobs, uuid4()))
    assert job["id"] == job_id
    return job


def run_query(api, job, attempt=None):
    return asyncio.run_coroutine_threadsafe(
        api.app.state.jobs.hosts.query(ExecutionIdentity.from_job(job), TOOL, {"resource": "EQP"},
                                       [{"type": "EQP", "ref": "EQP"}], attempt or uuid4()),
        api.loop,
    )


def cancel(api, signer, job):
    reply = api.client.post(f"/v1/analyses/{job['id']}/cancel", headers=current_headers(signer, job["owner_subject"]))
    assert reply.status_code == 204


def test_protocol1_cancellation_releases_only_local_place_and_other_host_stays_ready(launch, registration_files, receiver,
                                                                                signers, database):
    a, b = signers
    with run_host() as first, run_host() as second:
        registration = register(registration_files, {
            a.system: (first.url, first.token, "a:string,b:string", 1),
            b.system: (second.url, second.token, "a:string,b:string", 1),
        })
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate(registration, receiver))
            before = submit(api, a, "before")
            first.allow.clear()
            before_result = run_query(api, before)
            assert first.approval_seen.wait(4)
            cancel(api, a, before)
            first.allow.set()
            stopped = before_result.result(5)
            assert not stopped.remote_unknown and not first.calls

            active = submit(api, a, "active")
            first.complete.clear()
            active_result = run_query(api, active)
            assert first.received.wait(4)
            other = submit(api, b, "healthy")
            assert run_query(api, other).result(5).status == "SUCCESS"
            cancel(api, a, active)
            stopped = active_result.result(5)
            assert stopped.remote_unknown and not stopped.items
            assert database.admin.execute("SELECT state FROM broker.host_query WHERE job_id=%s", (active["id"],)).fetchone() == {
                "state": "REMOTE_UNKNOWN"
            }
            assert database.admin.execute("SELECT count(*) AS n FROM broker.host_query WHERE job_id=%s", (before["id"],)).fetchone()["n"] == 0
            first.complete.set()
            recovered = submit(api, a, "recovered")
            assert run_query(api, recovered).result(5).status == "SUCCESS"
            assert len(first.calls) == 2


def test_protocol1_validates_busy_response_and_projects_only_current_siblings(launch, registration_files, receiver, signers):
    a, _ = signers
    with run_host() as host:
        registration = register(registration_files, {a.system: (host.url, host.token, "a:string,b:string", 8)})
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate(registration, receiver))
            job = submit(api, a, "fixture")
            host.response_status = 429
            assert run_query(api, job).result(4).status == "SOURCE_UNAVAILABLE"
            host.response_status = 200
            host.denied_fields.add(("row:1", "a"))
            filtered = run_query(api, job).result(5)
            assert filtered.status == "PARTIAL"
            assert filtered.items == ({"ref": "row:1", "values": {"b": "second"}},)
            assert tuple(scope.field_id for scope in filtered.dependencies) == ("b",)
            count = len(host.calls)
            host.error = {"attempt": True}
            assert run_query(api, job).result(5).status == "SOURCE_UNAVAILABLE"
            assert len(host.calls) == count


@pytest.mark.skipif(not os.environ.get("NORI_PAIRED_HOST_URL"), reason="실제 Java protocol1 호스트를 붙이는 시험입니다")
def test_java_protocol1_against_broker(launch, registration_files, receiver, signers, database, eventually):
    a, _ = signers
    key = Path(os.environ["NORI_PAIRED_CREDENTIAL"]).read_text(encoding="utf-8").strip()
    fixtures = json.loads(Path(os.environ["NORI_PAIRED_DELEGATIONS"]).read_text(encoding="utf-8"))
    registration = register(registration_files, {
        a.system: (os.environ["NORI_PAIRED_HOST_URL"], key, "value:string", 8)
    })
    with launch(revision=registration, phase_one_admission=False) as api:
        assert api.run(activate(registration, receiver))
        first = submit(api, a, "before", fixtures["before"])
        cancel(api, a, first)
        assert not run_query(api, first).result(4).items
        markers = Path(os.environ["NORI_PAIRED_MARKERS"])
        after = submit(api, a, "after", fixtures["after"])
        active = run_query(api, after)
        try:
            eventually((markers / "remote-received").exists, seconds=6)
            cancel(api, a, after)
            result = active.result(6)
            assert result.remote_unknown and not result.items
            record = database.admin.execute("SELECT state FROM broker.host_query WHERE job_id=%s", (after["id"],)).fetchone()
            assert record == {"state": "REMOTE_UNKNOWN"}
            usable = submit(api, a, "healthy", fixtures["healthy"])
            assert run_query(api, usable).result(8).items == ({"ref": "row:1", "values": {"value": "actual-java"}},)
        finally:
            (markers / "remote-release").touch()


@pytest.mark.skipif(not os.environ.get("NORI_LEGACY_JAVA_ARGS"), reason="공식 1.0.6 스타터 별도 프로세스 시험입니다")
def test_legacy_protocol1_and_public_v1_against_broker(launch, registration_files, receiver, signers, tmp_path, eventually):
    import socket
    import subprocess

    import httpx

    signer, _ = signers
    with socket.socket() as binding:
        binding.bind(("127.0.0.1", 0))
        port = binding.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    token_path = Path(os.environ["NORI_PAIRED_CREDENTIAL"])
    actor_path = Path(os.environ["NORI_LEGACY_ACTOR_JWK"])
    path, raw = registration_files
    current = raw["systems"][signer.system]
    actor = json.loads(actor_path.read_text(encoding="utf-8"))
    (path.parent / current["actorJwksFile"]).write_text(
        json.dumps({"keys": [{key: value for key, value in actor.items() if key != "d"}]}), encoding="utf-8",
    )
    raw["revision"] = os.environ["NORI_PAIRED_REGISTRATION_REVISION"]
    current["host"] = {
        "queryUrl": url + "/internal/ai/v1/query",
        "accessDecisionUrl": os.environ["NORI_PAIRED_HOST_URL"] + "/internal/ai/v1/access-decisions",
        "serviceTokenFile": str(token_path), "credentialRef": "legacy-fixture", "maxConcurrent": 8,
        "tools": {TOOL: {"inputSchema": "resource:string", "outputSchema": "value:string",
                         "requiredPermissions": PERMISSIONS, "enabled": True}},
    }
    path.write_text(json.dumps(raw), encoding="utf-8")
    registration = RegistrationRevision.from_file(path)
    service = tmp_path / "service"
    service.write_text(signer.service, encoding="utf-8")
    login = secrets.token_urlsafe(32)
    with launch(revision=registration, phase_one_admission=False) as api, httpx.Client(trust_env=False, timeout=10) as client:
        assert api.run(activate(registration, receiver))
        settings = {
            "server.address": "127.0.0.1", "server.port": port, "spring.main.banner-mode": "off",
            "logging.level.root": "WARN", "nori.ai.integration.enabled": "true", "nori.ai.integration.browser-credential": "HEADER",
            "nori.ai.integration.system-id": signer.system, "nori.ai.integration.issuer": signer.issuer,
            "nori.ai.integration.gateway-base-url": str(api.client.base_url).rstrip("/"),
            "nori.ai.integration.service-token-file": service, "nori.ai.integration.actor-private-jwk-file": actor_path,
            "nori.ai.integration.gateway-token-file": token_path,
            "nori.ai.integration.delegation-key-file": os.environ["NORI_LEGACY_DELEGATION_KEY"],
            "nori.ai.integration.permission-codes": ",".join(PERMISSIONS), "nori.ai.integration.review-permission": "EQP_READ",
            "nori.ai.integration.tools[0].id": TOOL, "nori.ai.integration.tools[0].required-permissions": ",".join(PERMISSIONS),
        }
        command = ["java", "@" + os.environ["NORI_LEGACY_JAVA_ARGS"]] + [f"--{name}={value}" for name, value in settings.items()]
        auth = {"Authorization": "Bearer " + login}

        def session_ready():
            try:
                return client.get(url + "/api/ai/session", headers=auth).status_code == 200
            except httpx.HTTPError:
                return False

        with (tmp_path / "legacy-runtime.log").open("w", encoding="utf-8") as log:
            child = subprocess.Popen(command, env=os.environ | {"FIXTURE_LOGIN_TOKEN": login}, stdout=log, stderr=subprocess.STDOUT)
            try:
                eventually(session_ready, seconds=45)
                assert client.get(url + "/api/ai/session", headers=auth).json()["integrationVersion"] == "1.0.6"
                question = url + "/api/ai/v1/query"
                headers = auth | {"Idempotency-Key": str(uuid4())}
                accepted = client.post(question, headers=headers, json={"query": "구판 접수 확인"})
                assert accepted.status_code == 202
                assert client.post(question, headers=headers, json={"query": "구판 접수 확인"}).json() == accepted.json()
                job = api.run(claim_job(api.app.state.jobs, uuid4()))
                job_id = str(job["id"])
                assert job_id == accepted.json()["jobId"]
                assert run_query(api, job).result(8).items == ({"ref": "row:1", "values": {"value": "actual-1.0.6"}},)
                visible = url + f"/api/ai/v1/analyses/{job_id}"
                assert client.get(visible, headers=auth).json()["jobStatus"] == "RUNNING"
                assert client.post(visible + "/cancel", headers=auth).status_code == 204
                assert client.get(visible, headers=auth).json()["jobStatus"] == "CANCELLED"
                terminal_events = client.get(visible + "/events", headers=auth)
                assert terminal_events.status_code == 200
                assert "job.cancelled" in [line.partition(":")[2].strip() for line in terminal_events.text.splitlines()
                                           if line.startswith("event:")]
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=8)


@pytest.mark.skipif(not os.environ.get("NORI_HEADER_TEST_JAR"), reason="별도 PostgreSQL 헤더 Boot JAR 시험입니다")
def test_header_postgres_proxy_browser_and_current_permissions(
    launch, registration_files, receiver, signers, tmp_path, eventually, egress, database,
):
    import socket
    import subprocess

    import httpx
    import psycopg

    from nori_ai_broker.jobs import Outcome
    from conftest import CONFIG_ROOT, classification, explicit, need, span
    from test_dependencies_retention import INITIAL_END, LATEST, START, offset_inputs
    from test_model_routing import run_job
    from test_workflow import activate_workflow, stage

    integration = Path(__file__).resolve().parents[3] / "nori-ai-integration"
    jar = Path(os.environ["NORI_HEADER_TEST_JAR"])
    assert jar.is_file()
    header_db = psycopg.connect(os.environ["NORI_HEADER_TEST_DSN"], autocommit=True)
    assert header_db.info.dbname == "nori_header_phase3_test"
    signer, _ = signers

    def local_port():
        with socket.socket() as binding:
            binding.bind(("127.0.0.1", 0))
            return binding.getsockname()[1]

    backend_port, frontend_port = local_port(), local_port()
    backend, frontend = f"http://127.0.0.1:{backend_port}", f"http://127.0.0.1:{frontend_port}"
    login = secrets.token_urlsafe(32)
    service = tmp_path / "header-service"
    actor = tmp_path / "header-actor.json"
    delegation = tmp_path / "header-delegation"
    inbound = tmp_path / "header-inbound"
    service.write_text(signer.service, encoding="utf-8")
    private = signer.private.private_numbers().private_value
    actor.write_text(json.dumps(signer.jwks()["keys"][0] | {"d": encode_base64url(private.to_bytes(32))}), encoding="utf-8")
    delegation.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    outbound = secrets.token_urlsafe(32)
    inbound.write_text(outbound, encoding="utf-8")

    path, raw = registration_files
    raw["systems"][signer.system]["workflowFile"] = str(CONFIG_ROOT / "header.yaml")
    metadata = {
        "tool": {"inputSchema": "resource:string,from:instant,to:instant",
                 "outputSchema": "observedAt:instant,summary:string", "enabled": True},
        "permissions": {"demo.comm.events": "DEMO_READ", "demo.dlq.entries": "DEMO_INCIDENT_READ"},
    }
    raw["systems"][signer.system]["host"] = {
        "queryUrl": backend + "/internal/ai/v1/query",
        "accessDecisionUrl": backend + "/internal/ai/v1/access-decisions",
        "serviceTokenFile": str(inbound), "credentialRef": "header-fixture", "maxConcurrent": 8,
        "tools": {tool: metadata["tool"] | {"requiredPermissions": [code]}
                  for tool, code in metadata["permissions"].items()},
    }
    path.write_text(json.dumps(raw), encoding="utf-8")
    registration = RegistrationRevision.from_file(path)
    local_node = "node"
    process_logs = []

    @contextmanager
    def process(command, values, working_directory):
        with (tmp_path / f"process-{len(process_logs)}.log").open("w", encoding="utf-8") as output:
            process_logs.append(output.name)
            child = subprocess.Popen(command, cwd=working_directory, env=os.environ | values,
                                     stdout=output, stderr=subprocess.STDOUT)
            try:
                yield child
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=8)

    def up(client, destination):
        try:
            return client.get(destination).status_code == 200
        except httpx.HTTPError:
            return False

    with header_db, launch(revision=registration, phase_one_admission=False) as api:
        assert api.run(activate_workflow(receiver, registration), timeout=30)
        broker_url = str(api.client.base_url).rstrip("/")
        env = {
            "EXAMPLE_GATEWAY_URL": broker_url, "EXAMPLE_BACKEND_URL": backend,
            "EXAMPLE_FRONT_PORT": str(frontend_port), "EXAMPLE_LOGIN_TOKEN": login,
            "EXAMPLE_SERVICE_TOKEN_FILE": str(service), "EXAMPLE_ACTOR_JWK_FILE": str(actor),
            "EXAMPLE_GATEWAY_TOKEN_FILE": str(inbound), "EXAMPLE_DELEGATION_KEY_FILE": str(delegation),
            "EXAMPLE_HOST_REGISTRATION_REVISION": registration.revision,
            "NORI_HEADER_TEST_URL": frontend, "NORI_BROKER_TEST_URL": broker_url,
        }
        command = ["java", "-jar", str(jar), "--spring.profiles.active=retention", f"--server.port={backend_port}",
                   f"--nori.ai.integration.system-id={signer.system}", f"--nori.ai.integration.issuer={signer.issuer}"]
        with process(command, env, integration), process(
            [local_node, "examples/header-app/proxy.mjs"], env, integration,
        ), httpx.Client(trust_env=False, timeout=12) as client:
            eventually(lambda: up(client, frontend), seconds=50)
            browser_events = subprocess.run(
                [local_node, "node_modules/@playwright/test/cli.js", "test", "tests/e2e/header-broker.spec.ts", "--workers=1"],
                cwd=integration / "front", env=os.environ | env, capture_output=True, timeout=70, check=False,
            )
            (tmp_path / "browser.log").write_bytes(browser_events.stdout + browser_events.stderr)
            assert browser_events.returncode == 0
            auth = {"Authorization": "Bearer " + login}
            query_args = {"resource": "LINE_1", "from": "2026-12-01T09:00:00Z", "to": "2026-12-01T10:00:00Z"}
            store = api.app.state.jobs

            def claim():
                ask = client.post(frontend + "/prefix/api/ai/v1/query",
                                  headers=auth | {"Idempotency-Key": str(uuid4())}, json={"query": "권한 및 보존 확인"})
                assert ask.status_code == 202
                row = api.run(claim_job(store, uuid4()))
                assert str(row["id"]) == ask.json()["jobId"]
                return row

            def query(row, tool, args=query_args):
                return api.run(store.hosts.query(ExecutionIdentity.from_job(row), tool, args, [], uuid4()))

            row = claim()
            result = query(row, "demo.comm.events")
            assert result.status == "SUCCESS" and [item["ref"] for item in result.items] == ["comm:1", "comm:2"]
            incomplete = query(row, "demo.comm.events", query_args | {"to": "2026-12-01T11:00:00Z"})
            assert incomplete.status == "PARTIAL" and not incomplete.items and incomplete.retention["unverifiedRanges"]
            outcome = Outcome("SUCCEEDED", "SUCCESS", payload={"items": list(result.items)},
                              source_dependencies={"hostScopes": [scope.stored() for scope in result.dependencies]})
            assert api.run(store.commit_outcome(row["id"], row["attempt"], outcome,
                                               worker_id=row["worker_id"], ownership=row["ownership"]))
            value_url = frontend + f"/prefix/api/ai/v1/analyses/{row['id']}"
            assert client.get(value_url, headers=auth).json()["result"]["payload"]["items"]
            header_db.execute("DELETE FROM header_ai_permission WHERE subject='reader_1' AND permission='DEMO_READ'")
            try:
                assert client.get(value_url, headers=auth).json()["resultAccess"] == "DENIED"
                further = claim()
                assert query(further, "demo.comm.events").status == "DENIED"
                dead_letter = query(further, "demo.dlq.entries")
                assert dead_letter.status == "SUCCESS" and len(dead_letter.items) == 1
            finally:
                header_db.execute("INSERT INTO header_ai_permission VALUES ('reader_1','DEMO_READ') ON CONFLICT DO NOTHING")
            assert client.get(value_url, headers=auth).json()["result"]["payload"]["items"]
            cancelled = client.post(frontend + f"/prefix/api/ai/v1/analyses/{further['id']}/cancel", headers=auth)
            assert cancelled.status_code == 204

            initial_period = START + "부터 " + INITIAL_END + "까지"
            for dlq in (False, True):
                suffix = "2026-12-01T10:00:00Z까지 DLQ 보여 줘" if dlq else "10분간 다시 조회해 줘"
                question = f"LINE_1 {initial_period} 마지막 통신부터 {suffix}"

                def response(payload):
                    masked = json.loads(payload["messages"][1]["content"])["question"]
                    target = explicit(masked, "LINE_1")
                    return classification(
                        need(masked, "communications", ["occurredAt"], text=f"LINE_1 {initial_period} 마지막 통신",
                             target=target, period=initial_period),
                        need(masked, "dlq" if dlq else "communications", ["entries"] if dlq else ["communications"],
                             text=suffix, target=target, ref=offset_inputs(masked, not dlq), dependencies=[0]),
                    )

                receiver.structured = response
                before = len(receiver.accepted)
                sent = client.post(frontend + "/prefix/api/ai/v1/query", headers=auth | {"Idempotency-Key": str(uuid4())},
                                   json={"query": question})
                assert sent.status_code == 202
                job_id = UUID(sent.json()["jobId"])
                assert api.run(run_job(store, egress), timeout=30)["id"] == job_id
                submitted = receiver.accepted[before:]
                assert [entry["data"]["response_format"]["json_schema"]["name"] for entry in submitted] == ["classification", "writing"]
                found = stage(database, job_id, "workflow.gather")["result"]
                source, dependent = found["requirements"]
                assert source["facts"]["occurredAt"]["complete"]
                assert dependent["inputs"][0]["bindings"]["from"]["row"] == "comm:2"
                tool = "demo.dlq.entries" if dlq else "demo.comm.events"
                expected_bounds = {"resource": "LINE_1", "from": LATEST,
                                   "to": "2026-12-01T10:00:00Z" if dlq else INITIAL_END}
                following = stage(database, job_id, "workflow.read/1/0")
                assert following["input"]["tool"] == tool
                assert following["input"]["arguments"] == expected_bounds
                assert following["result"]["items"][0]["ref"] == ("dlq:1" if dlq else "comm:2")
                public = client.get(frontend + f"/prefix/api/ai/v1/analyses/{job_id}", headers=auth).json()["result"]
                answer = public["payload"]["answer"]
                assert public["status"] == "SUCCESS" and answer["citations"]
                assert any("마지막" in sentence["text"] and LATEST in sentence["text"] for sentence in answer["sentences"])
                assert not any("09:15:00Z" in sentence["text"] for sentence in answer["sentences"])
                approved = header_db.execute("""
                    SELECT a.scopes FROM header_ai_approval a JOIN header_ai_consumption c USING (decision_id)
                    WHERE job_id = %s AND purpose = 'QUERY_SEND'
                      AND a.scopes->0->>'toolId' = %s AND jsonb_array_length(a.scopes) > 1
                    """, (str(job_id), tool)).fetchall()
                assert len(approved) == 1 and approved[0][0][0]["rowId"] is None
                assert any(scope["rowId"] == "comm:2" and scope["fieldId"] == "observedAt" for scope in approved[0][0][1:])
