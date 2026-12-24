import asyncio
import json
import os
import secrets
import socket
from concurrent.futures import wait
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest

from nori_ai_broker.answers import shown_time
from nori_ai_broker.authorization import ExecutionIdentity, utc_text
from nori_ai_broker.contracts import contract_digest
from nori_ai_broker.json_codec import canonical_json, encode_base64url
from nori_ai_broker.registration import RegistrationRevision, ToolContract
from nori_ai_broker.runtime import activate_runtime
from nori_ai_broker.db import open_pool
from nori_ai_broker.worker import claim_job

from classification_support import verdict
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
        self.unknown_fields = set()
        self.decisions = []
        self.error = None
        self.response_status = 200
        self.contract = None

    def publish_contract(self, system, tools, review="AI_REVIEW"):
        self.contract = {
            "version": "1", "systemId": system, "reviewPermission": review,
            "contractDigest": contract_digest(system, review, tools),
            "tools": [
                {"toolId": name, "inputSchema": tool.input_schema, "outputSchema": tool.output_schema,
                 "requiredPermissions": sorted(tool.required_permissions)}
                for name, tool in sorted(tools.items())
            ],
        }
        return self.contract["contractDigest"]

    def reply(self, path, body):
        if path.endswith("/access-decisions"):
            if body["purpose"] == "QUERY_SEND":
                self.approval_seen.set()
                assert self.allow.wait(5)
            self.decisions.append(body)
            current = {} if self.contract is None else {
                tool["toolId"]: ToolContract(tool["inputSchema"], tool["outputSchema"],
                                             frozenset(tool["requiredPermissions"])).digest(tool["toolId"])
                for tool in self.contract["tools"]
            }
            verdicts = []
            for scope in body["scopes"]:
                field = (scope["rowId"], scope["fieldId"])
                if self.contract is not None and current.get(scope["toolId"]) != scope["contractDigest"]:
                    verdicts.append("UNKNOWN")
                elif field in self.denied_fields:
                    verdicts.append("DENY")
                else:
                    verdicts.append("UNKNOWN" if field in self.unknown_fields else "ALLOW")
            echoed = {key: item for key, item in body.items() if key not in ("delegationId", "actorAssertion")}
            response = echoed | {"policyRevision": 1, "verdicts": verdicts, "decisionId": str(uuid4())}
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

        def do_GET(self):
            assert self.headers["Authorization"] == "Bearer " + host.token
            assert self.path == "/internal/ai/v1/contract"
            if host.contract is None:
                self.send_error(503)
                return
            self.send_json(200, host.contract)

        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer " + host.token
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body["jobId"] == self.headers["X-Request-Id"]
            assert body["subject"] == self.headers["X-Actor-Subject"]
            if body.get("delegationId") is not None:
                assert body["delegationId"] == self.headers["X-Delegation-Id"]
            code, data = host.reply(self.path, body)
            self.send_json(code, data)

        def send_json(self, code, data):
            content = canonical_json(data)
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


def register(registration_files, hosts, *, review="AI_REVIEW"):
    path, raw = registration_files
    for system, (host, output, slots) in hosts.items():
        url, token = host.url, host.token
        tools = {TOOL: ToolContract("resource:string", output, frozenset(PERMISSIONS))}
        digest = host.publish_contract(system, tools, review)
        token_path = path.parent / f"{system}-outbound"
        token_path.write_text(token, encoding="utf-8")
        raw["systems"][system]["host"] = {
            "queryUrl": url + "/internal/ai/v1/query",
            "accessDecisionUrl": url + "/internal/ai/v1/access-decisions",
            "contractUrl": url + "/internal/ai/v1/contract",
            "serviceTokenFile": token_path.name,
            "credentialRef": system + "-host",
            "maxConcurrent": slots,
            "contractDigest": digest,
        }
    path.write_text(json.dumps(raw), encoding="utf-8")
    return RegistrationRevision.from_file(path)


async def activate(hosted, receiver):
    config = receiver.config(hosted)
    async with (open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool,
                httpx.AsyncClient(trust_env=False) as http):
        return await activate_runtime(pool, http, config, receiver.evidence(config), hosted)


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


def run_query(api, job, attempt=None, *, timeout=10):
    return asyncio.run_coroutine_threadsafe(
        api.app.state.jobs.hosts.query(ExecutionIdentity.from_job(job), TOOL, {"resource": "EQP"},
                                       [{"type": "EQP", "ref": "EQP"}], attempt or uuid4(), timeout=timeout),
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
            a.system: (first, "a:string,b:string", 1),
            b.system: (second, "a:string,b:string", 1),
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


def test_protocol1_queries_beyond_the_host_limit_wait_for_a_place(launch, registration_files, receiver, signers):
    a, _ = signers
    with run_host() as host:
        registration = register(registration_files, {a.system: (host, "a:string,b:string", 1)})
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate(registration, receiver))
            job = submit(api, a, "three-reads")
            host.complete.clear()
            queries = [run_query(api, job)]
            assert host.received.wait(4)
            queries += [run_query(api, job), run_query(api, job)]
            # 기한 안에 자리가 나지 않은 조회는 보내지 않고 끝냅니다.
            assert run_query(api, job, timeout=0.5).result(4).status == "SOURCE_UNAVAILABLE"
            assert not wait(queries, timeout=0).done and len(host.calls) == 1
            host.complete.set()
            assert [query.result(5).status for query in queries] == ["SUCCESS"] * 3
            assert len(host.calls) == 3


@pytest.mark.parametrize("mode", ["delayed", "refused"])
def test_host_delay_and_refusal_keep_other_system_running(
    mode, launch, registration_files, receiver, signers, database, egress, monkeypatch,
):
    from concurrent.futures import wait
    from time import perf_counter

    from nori_ai_broker.host import Protocol1Client
    from nori_ai_broker.model_gateway import EgressClient, http_client
    from nori_ai_broker.worker import resume_job
    from nori_ai_broker.workflow import build_graph
    from test_model_routing import run_job
    from test_workflow import EMPTY_META, activate_workflow, hosted, result_item, runtime, submit as submit_query, typed_host

    a, b = signers
    question = "ETC_001 연결 상태를 알려 주세요"
    receiver.structured = lambda payload: verdict(payload, connection=('connectionState',))
    exchange = Protocol1Client._exchange
    connecting = Event()
    a_prepared = Event()
    delayed_query_seen = Event()
    exchanges = {a.system: [], b.system: []}
    b_query_receipts = []
    connect_budgets = []
    a_received_at = a_deadline_at = None

    async def measure_exchange(self, identity, *args):
        started = perf_counter()
        if identity.system_id == a.system:
            connecting.set()
        status = None
        try:
            response = await exchange(self, identity, *args)
            status = response[0]
            return response
        finally:
            exchanges[identity.system_id].append((started, perf_counter(), status))

    def healthy_response(args):
        b_query_receipts.append(perf_counter())
        return "SUCCESS", [result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}})], [], EMPTY_META

    monkeypatch.setattr(Protocol1Client, "_exchange", measure_exchange)
    with run_host() as first, run_host() as second, socket.socket() as closed_port:
        typed_host(second, {"tc.eqp.getConnectionState": healthy_response})
        hosted(registration_files, a, first, "tc")
        registration = hosted(registration_files, b, second, "tc")
        if mode == "refused":
            # 소켓은 포트만 선점합니다. 연결 시도는 실제 루프백에서 거절됩니다.
            closed_port.bind(("127.0.0.1", 0))
            path, raw = registration_files
            refused_url = f"http://127.0.0.1:{closed_port.getsockname()[1]}/internal/ai/v1/query"
            raw["systems"][a.system]["host"]["queryUrl"] = refused_url
            path.write_text(json.dumps(raw), encoding="utf-8")
            registration = RegistrationRevision.from_file(path)
            stream = httpx.AsyncClient.stream

            def observe_connect_timeout(self, method, url, **kwargs):
                if url == refused_url:
                    connect_budgets.append(kwargs["timeout"].connect)
                return stream(self, method, url, **kwargs)

            monkeypatch.setattr(httpx.AsyncClient, "stream", observe_connect_timeout)
        else:
            first.response_status = 503
            first.complete.clear()
            reply = first.reply

            def delay_query_response(path, body):
                nonlocal a_received_at, a_deadline_at
                if path == "/internal/ai/v1/query":
                    a_received_at = perf_counter()
                    remaining = (datetime.fromisoformat(body["deadline"]) - datetime.now(UTC)).total_seconds()
                    a_deadline_at = a_received_at + remaining
                    delayed_query_seen.set()
                    # 모의 호스트가 제품 조회 기한보다 먼저 연결을 끊지 않도록 정리용 상한을 따로 둡니다.
                    assert first.complete.wait(15), "A 호스트의 응답 해제 신호가 도착하지 않았습니다"
                return reply(path, body)

            first.reply = delay_query_response

        with launch(revision=registration, phase_one_admission=False) as api:
            config = runtime(receiver, registration)
            config["systems"][b.system]["reserved_running"] = 1
            assert api.run(activate_workflow(receiver, registration, config=config))
            store = api.app.state.jobs
            permissions = ["EQP_READ"]
            if mode == "delayed":
                query_host = Protocol1Client.query

                async def observe_a_preparation(self, identity, *args, **kwargs):
                    if identity.system_id == a.system:
                        a_prepared.set()
                    return await query_host(self, identity, *args, **kwargs)

                monkeypatch.setattr(Protocol1Client, "query", observe_a_preparation)

            async def run_b(job_id):
                async with http_client() as client:
                    graph = build_graph(store, EgressClient(egress.url, egress.credential, client))
                    claimed = await claim_job(store, uuid4())
                    claimed_at = perf_counter()
                    assert claimed is not None and str(claimed["id"]) == job_id
                    await resume_job(store, graph, claimed)
                    return claimed_at, perf_counter()

            a_job = submit_query(api, a, {"query": question}, permissions)["jobId"]
            processing_a = asyncio.run_coroutine_threadsafe(run_job(store, egress), api.loop)
            processing_b = None
            try:
                if mode == "delayed":
                    assert a_prepared.wait(4), "A 작업이 조회 준비를 마치지 못했습니다"
                    assert delayed_query_seen.wait(4), "A 호스트가 실제 조회 요청을 받지 못했습니다"
                    assert 0 < a_deadline_at - a_received_at <= 10
                else:
                    assert connecting.wait(4)
                b_submit_started_at = perf_counter()
                b_job = submit_query(api, b, {"query": question}, permissions)["jobId"]
                b_admitted_at = perf_counter()
                processing_b = asyncio.run_coroutine_threadsafe(run_b(b_job), api.loop)
                b_wait = max(0, a_deadline_at - perf_counter()) if mode == "delayed" else 8
                b_claimed_at, b_completed_at = processing_b.result(timeout=b_wait)
                if mode == "delayed":
                    assert not processing_a.done() and not exchanges[a.system]
            finally:
                a_released_at = perf_counter()
                first.complete.set()
                _, pending = wait([future for future in (processing_a, processing_b) if future is not None], timeout=8)
                for future in pending:
                    future.cancel()
                assert not pending, "조회 해제 후 작업을 회수하지 못했습니다"
            assert str(processing_a.result()["id"]) == a_job
            assert database.admin.execute(
                "SELECT status FROM broker.job WHERE id = %s", (b_job,),
            ).fetchone() == {"status": "SUCCEEDED"}
            assert len(second.calls) == 1 and second.calls[0]["jobId"] == b_job
            a_view = api.client.get(
                f"/v1/analyses/{a_job}", headers=current_headers(a, "reader", permissions),
            ).json()
            assert a_view["result"]["status"] == "SOURCE_UNAVAILABLE"
            [(a_exchange_started, a_exchange_ended, a_http_status)] = exchanges[a.system]
            if mode == "refused":
                assert len(connect_budgets) == 1 and 0 < connect_budgets[0] <= 2
                assert a_exchange_ended - a_exchange_started <= 2.2
                assert not first.calls
                assert [row["purpose"] for row in first.decisions] == ["QUERY_SEND"]
            else:
                [b_received_at] = b_query_receipts
                [(b_exchange_started, b_exchange_ended, b_http_status)] = exchanges[b.system]
                assert a_exchange_started <= a_received_at < b_submit_started_at <= b_admitted_at <= b_claimed_at
                assert b_claimed_at <= b_exchange_started <= b_received_at < b_exchange_ended
                assert b_exchange_ended <= b_completed_at <= a_released_at < a_exchange_ended < a_deadline_at
                assert (a_http_status, b_http_status) == (503, 200)
                assert len(first.calls) == 1 and first.calls[0]["jobId"] == a_job
                a_query = database.admin.execute(
                    "SELECT state, result->>'status' AS status FROM broker.host_query WHERE job_id = %s", (a_job,),
                ).fetchone()
                assert a_query == {"state": "COMPLETED", "status": "SOURCE_UNAVAILABLE"}


def test_protocol1_validates_busy_response_and_projects_only_current_siblings(launch, registration_files, receiver, signers):
    a, _ = signers
    with run_host() as host:
        registration = register(registration_files, {a.system: (host, "a:string,b:string", 8)})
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
            assert run_query(api, job).result(5).status == "PERMISSION_UNAVAILABLE"
            assert len(host.calls) == count


def test_host_reply_closes_only_stale_tool_scopes():
    from nori_ai_broker.authorization import Scope

    host = Host()
    original = ToolContract("resource:string", "value:string", frozenset(PERMISSIONS))
    independent = "example.independent"
    host.publish_contract("system-a", {
        TOOL: ToolContract("resource:string", "value:string,detail:string", frozenset(PERMISSIONS)),
        independent: original,
    })
    scopes = [Scope.for_resource(name, "EQP", original).wire()
              for name in (TOOL, independent, "example.removed")]
    status, response = host.reply("/access-decisions", {"purpose": "RESULT_READ", "scopes": scopes})
    assert status == 200
    assert response["verdicts"] == ["UNKNOWN", "ALLOW", "UNKNOWN"]


@pytest.mark.skipif(not os.environ.get("NORI_PAIRED_HOST_URL"), reason="실제 Java protocol1 호스트를 붙이는 시험입니다")
def test_java_protocol1_against_broker(launch, registration_files, receiver, signers, database, eventually):
    a, _ = signers
    key = Path(os.environ["NORI_PAIRED_CREDENTIAL"]).read_text(encoding="utf-8").strip()
    fixtures = json.loads(Path(os.environ["NORI_PAIRED_DELEGATIONS"]).read_text(encoding="utf-8"))
    paired = Host()
    paired.url, paired.token = os.environ["NORI_PAIRED_HOST_URL"], key
    registration = register(registration_files, {a.system: (paired, "value:string", 8)}, review="EQP_READ")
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


@pytest.mark.skipif(not os.environ.get("NORI_PAIRED_CHANGED_HOST_URL"), reason="도구 변경이 있는 실제 Java 호스트가 필요합니다")
def test_java_protocol1_changed_tool_closes_only_dependent_scope(launch, registration_files, receiver, signers):
    from urllib.parse import urlsplit

    from cryptography.hazmat.primitives.asymmetric import ec

    from conftest import Signer
    from nori_ai_broker.authorization import Purpose, Scope
    from nori_ai_broker.json_codec import decode_base64url
    from nori_ai_broker.jobs import Outcome
    from nori_ai_broker.runtime import lock_gate
    from nori_ai_broker.scheduler import current_time

    registered, other = signers
    signer = Signer(registered.system)
    signer.service = registered.service
    # 실제 스타터는 열람 assertion을 짝 fixture의 서명 키와 정수 epoch로 검증합니다.
    actor_path = Path(os.environ["NORI_PAIRED_MARKERS"]) / "keys" / "actor"
    actor = json.loads(actor_path.read_text(encoding="utf-8"))
    signer.private = ec.derive_private_key(int.from_bytes(decode_base64url(actor["d"]), "big"), ec.SECP256R1())
    signer.kid = actor["kid"]
    url = os.environ["NORI_PAIRED_CHANGED_HOST_URL"]
    endpoint = urlsplit(url)
    assert endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1" and endpoint.port and not endpoint.path
    paired = Host()
    paired.url = url
    paired.token = Path(os.environ["NORI_PAIRED_CREDENTIAL"]).read_text(encoding="utf-8").strip()
    fixtures = json.loads(Path(os.environ["NORI_PAIRED_DELEGATIONS"]).read_text(encoding="utf-8"))
    independent = "example.independent"
    original = ToolContract("resource:string", "value:string", frozenset(PERMISSIONS))
    changed = ToolContract("resource:string", "value:string,detail:string", frozenset(PERMISSIONS))
    stale_scope, independent_scope = [Scope.for_resource(tool, "EQP", original, "row:1", "value")
                                      for tool in (TOOL, independent)]
    assert stale_scope.contract_digest == "db96809cdd01c150b0d63f6fc41e99ec5111ddac65d39f55971cd3df36fac620"
    assert independent_scope.contract_digest == "2b3a6b737eee4ee04d7c699ecfbef36c407bcad74c2fa6a8bbd756c9c7e62c92"
    assert changed.digest(TOOL) == "c14a6750e8542710126c24d28f18705bea0bfc1f4d645f9d0022f77642ea06f4"
    assert contract_digest(signer.system, "EQP_READ", {TOOL: original, independent: original}) == (
        "a6d05599794e2150edddc90eadd7570a0fc3b20f552d3fd9dc604de426f71e83"
    )
    with run_host() as unrelated:
        register(registration_files, {
            signer.system: (paired, changed.output_schema, 8), other.system: (unrelated, "a:string,b:string", 8),
        }, review="EQP_READ")
        path, raw = registration_files
        digest = contract_digest(signer.system, "EQP_READ", {TOOL: changed, independent: original})
        assert digest == "6688226490f03abae183eeb2719f3a46841485e03be830af2de540b50a3a8173"
        raw["systems"][signer.system]["host"]["contractDigest"] = digest
        actor_file = path.parent / raw["systems"][signer.system]["actorJwksFile"]
        actor_file.write_text(json.dumps({"keys": [{key: value for key, value in actor.items() if key != "d"}]}),
                              encoding="utf-8")
        path.write_text(json.dumps(raw), encoding="utf-8")
        registration = RegistrationRevision.from_file(path)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate(registration, receiver))
            store = api.app.state.jobs
            assert store.access.host(signer.system).tools == {TOOL: changed, independent: original}
            job = submit(api, signer, "healthy", fixtures["healthy"])
            def read_headers():
                claims = signer.claims("healthy")
                issued = int(time())
                claims.update(iat=issued - 1, exp=issued + 59, perm=PERMISSIONS, pdg=PDG)
                return signer.headers(claims=claims)

            async def decide(*scopes):
                return await store.access.decide(
                    system_id=signer.system, subject="healthy", job_id=job["id"], purpose=Purpose.RESULT_READ,
                    boundary=uuid4(), attempt=job["attempt"], expires=datetime.now(UTC) + timedelta(seconds=8),
                    pdg=PDG, permissions=frozenset(PERMISSIONS), scopes=scopes,
                    assertion=read_headers()["X-Actor-Assertion"],
                )

            assert api.run(decide(stale_scope, independent_scope)).verdicts == ("UNKNOWN", "ALLOW")
            assert api.run(decide(stale_scope)).verdicts == ("UNKNOWN",)
            assert api.run(decide(independent_scope)).verdicts == ("ALLOW",)

            async def seed_history(row, scope, text):
                # 이전 계약으로 이미 저장되어 있던 결과를 현재 열람 판정에 공급합니다.
                outcome = Outcome("SUCCEEDED", "SUCCESS", payload={"answer": {"text": text}},
                                  source_dependencies={"hostScopes": [scope.stored()]})
                async with store.pool.connection() as db, db.transaction():
                    await lock_gate(db)
                    await store._finish(db, row, await current_time(db), outcome)

            old_text = "이전 도구의 저장 답변"
            api.run(seed_history(job, stale_scope, old_text))
            saved = submit(api, signer, "healthy", fixtures["healthy"])
            api.run(seed_history(saved, independent_scope, "독립 도구의 저장 답변"))
            denied = api.client.get(f"/v1/analyses/{job['id']}", headers=read_headers())
            assert denied.status_code == 200 and old_text not in denied.text
            assert denied.json().keys() == {"jobId", "jobStatus", "createdAt", "terminalAt", "resultAccess"}
            assert denied.json()["resultAccess"] == "DENIED"
            read = api.client.get(f"/v1/analyses/{saved['id']}", headers=read_headers())
            assert read.status_code == 200 and read.json()["result"]["payload"]["answer"]["text"] == "독립 도구의 저장 답변"

            fresh = submit(api, signer, "healthy", fixtures["healthy"])
            result = api.run(store.hosts.query(ExecutionIdentity.from_job(fresh), independent, {"resource": "EQP"},
                                               [{"type": "EQP", "ref": "EQP"}], uuid4()))
            assert result.items == ({"ref": "row:1", "values": {"value": "actual-java-independent"}},)
            assert run_query(api, submit(api, other, "unrelated")).result(8).status == "SUCCESS"


@pytest.mark.skipif(not os.environ.get("NORI_LEGACY_JAVA_ARGS"), reason="공식 1.0.6 스타터 별도 프로세스 시험입니다")
def test_legacy_protocol1_is_closed_without_contract_endpoint(launch, registration_files, receiver, signers, tmp_path, eventually):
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
    current["host"] = {
        "queryUrl": url + "/internal/ai/v1/query",
        "accessDecisionUrl": url + "/internal/ai/v1/access-decisions",
        "serviceTokenFile": str(token_path), "credentialRef": "legacy-fixture", "maxConcurrent": 8,
        "contractUrl": url + "/internal/ai/v1/contract",
        "contractDigest": contract_digest(signer.system, "EQP_READ", {
            TOOL: ToolContract("resource:string", "value:string", frozenset(PERMISSIONS)),
        }),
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
                assert accepted.status_code == 503
                assert api.app.state.jobs.access.host(signer.system) is None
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

    from nori_ai_broker.jobs import CommitResult, Outcome
    from conftest import CONFIG_ROOT
    from test_dependencies_retention import INITIAL_END, LATEST, START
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
    from conftest import HEADER_TOOLS

    raw["systems"][signer.system]["host"] = {
        "queryUrl": backend + "/internal/ai/v1/query",
        "accessDecisionUrl": backend + "/internal/ai/v1/access-decisions",
        "serviceTokenFile": str(inbound), "credentialRef": "header-fixture", "maxConcurrent": 8,
        "contractUrl": backend + "/internal/ai/v1/contract",
        "contractDigest": contract_digest(signer.system, "DEMO_REVIEW", HEADER_TOOLS),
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
            "NORI_HEADER_TEST_URL": frontend, "NORI_BROKER_TEST_URL": broker_url,
        }
        command = ["java", "-jar", str(jar), "--spring.profiles.active=retention", f"--server.port={backend_port}",
                   f"--nori.ai.integration.system-id={signer.system}", f"--nori.ai.integration.issuer={signer.issuer}"]
        with process(command, env, integration), process(
            [local_node, "examples/header-app/proxy.mjs"], env, integration,
        ), httpx.Client(trust_env=False, timeout=12) as client:
            eventually(lambda: up(client, frontend), seconds=50)
            eventually(lambda: api.app.state.jobs.access.host(signer.system) is not None, seconds=35)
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
                                               worker_id=row["worker_id"], ownership=row["ownership"])) is CommitResult.COMMITTED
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
                end, output = ("2026-12-01T10:00:00Z", "DLQ 항목을") if dlq else (INITIAL_END, "통신 로그를")
                # TC-0764와 같이 선행 조회를 명시하고 그 시각을 다음 요청에서 사용합니다.
                question = (f"LINE_1의 {initial_period} 마지막 통신 시각을 알려 주세요. "
                            f"그때부터 {end}까지 LINE_1 {output} 보여 주세요")

                requested = {"communications": ("occurredAt", "communications")}
                if dlq:
                    requested = {"communications": ("occurredAt",), "dlq": ("entries",)}
                receiver.structured = lambda payload: verdict(payload, **requested)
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
                assert any("마지막" in sentence["text"] and shown_time(LATEST) in sentence["text"] for sentence in answer["sentences"])
                assert not any("18:15:00" in sentence["text"] for sentence in answer["sentences"])
                approved = header_db.execute("""
                    SELECT a.scopes FROM header_ai_approval a JOIN header_ai_consumption c USING (decision_id)
                    WHERE job_id = %s AND purpose = 'QUERY_SEND'
                      AND a.scopes->0->>'toolId' = %s AND jsonb_array_length(a.scopes) > 1
                    """, (str(job_id), tool)).fetchall()
                assert len(approved) == 1 and approved[0][0][0]["rowId"] is None
                assert any(scope["rowId"] == "comm:2" and scope["fieldId"] == "observedAt" for scope in approved[0][0][1:])
