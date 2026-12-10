"""격리 TC의 브라우저, 브로커, 정책 DB를 함께 검증하는 V-17 인수 시험.

NORI_BROKER_LIVE_TC_AUTH_CONFIG는 조정자가 승인한 JSON 파일을 가리킨다.
후보 브로커의 TC 아웃바운드 URL은 이 모듈의 루프백 proxy_port에 연결한다.
TC DB에는 V12와 ai-browser-smoke-fixture.sql, 브로커에는 TC 워크플로와
시험용 모델/문서 원천을 준비한다. 별도 관측 역할은 모델 입력을 읽을 수 있어야 한다.
"""

import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import psycopg
import pytest
from pydantic import Field, StringConstraints, model_validator

from _live_models import AcceptanceConfig, approved, read_input
from nori_ai_broker.json_codec import read_json


Port = Annotated[int, Field(ge=1024, le=65535)]
Sha = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{40}$")]
TOOL = "tc.model.flows"
GROUP = 99000903
CONTROL_GROUP = 99000902
FLOW_ROWS = {f"P3_TEST_EQP:model:99000901:flow:{flow}" for flow in (99000901, 99000902)}
VALUES = {
    "identity.messageName": ("VD_T_FLOW_A_MESSAGE", "VD_T_FLOW_B_MESSAGE"),
    "identity.workflowName": ("VD_T_FLOW_A_WORKFLOW", "VD_T_FLOW_B_WORKFLOW"),
}
FLOW_QUESTION = {
    "identity.messageName": "P3_TEST_EQP 설비의 모델 Flow별 메시지 이름을 모두 알려 주세요.",
    "identity.workflowName": "P3_TEST_EQP 설비의 모델 Flow별 워크플로 이름을 모두 알려 주세요.",
}
BOTH_QUESTION = "P3_TEST_EQP 설비의 모델 Flow별 메시지 이름과 워크플로 이름을 모두 알려 주세요."
DENIED_KEYS = {"jobId", "jobStatus", "createdAt", "terminalAt", "resultAccess"}


class Database(AcceptanceConfig):
    port: Port
    database: Literal["nori_tc_ai_browser_smoke_test", "nori_ai_broker"]
    user: Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]{0,62}$")]
    password_file: str


class Login(AcceptanceConfig):
    reader: Annotated[str, Field(min_length=1, repr=False)]
    limited: Annotated[str, Field(min_length=1, repr=False)]


class Target(AcceptanceConfig):
    browser_url: str
    tc_url: str
    proxy_port: Port
    tc_database: Database
    broker_database: Database
    login_file: str
    tc_candidate_sha: Sha
    broker_candidate_sha: Sha
    widget_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    integration_version: Literal["1.0.8-phase7.2"] = "1.0.8-phase7.2"
    document_question: Annotated[str, Field(min_length=1)]
    document_marker: Annotated[str, Field(min_length=1)]

    @model_validator(mode="after")
    def isolated(self):
        for raw in (self.browser_url, self.tc_url):
            url = urlsplit(raw)
            if (url.scheme not in {"http", "https"} or url.hostname != "127.0.0.1"
                    or not url.port or url.netloc != f"127.0.0.1:{url.port}" or url.query or url.fragment):
                raise ValueError("승인한 루프백 TC와 브라우저 URL이 필요합니다")
        if urlsplit(self.tc_url).path not in {"", "/"}:
            raise ValueError("TC 내부 HTTP 대상은 루프백 origin이어야 합니다")
        ports = {self.proxy_port, self.tc_database.port, self.broker_database.port}
        if (len(ports) != 3 or 5432 in ports or ports.intersection(
                urlsplit(url).port for url in (self.browser_url, self.tc_url))
                or self.tc_database.database != "nori_tc_ai_browser_smoke_test"
                or self.broker_database.database != "nori_ai_broker"):
            raise ValueError("별도 시험 DB와 전용 루프백 포트가 필요합니다")
        return self


@contextmanager
def _database(configuration, directory, *, writable=False):
    password = read_input(directory / configuration.password_file).decode("utf-8").rstrip("\r\n")
    options = "-c statement_timeout=5000 -c lock_timeout=3000"
    if not writable:
        options += " -c default_transaction_read_only=on"
    try:
        connection = psycopg.connect(host="127.0.0.1", hostaddr="127.0.0.1", port=configuration.port,
                                     dbname=configuration.database, user=configuration.user, password=password,
                                     autocommit=True, options=options, connect_timeout=4)
    except psycopg.Error:
        pytest.fail("승인한 격리 시험 DB에 연결할 수 없습니다", pytrace=False)
    with connection:
        assert connection.execute("SELECT current_database(), current_user").fetchone() == (
            configuration.database, configuration.user,
        )
        yield connection


@dataclass
class CommitBarrier:
    entered: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)
    job_id: str | None = None


class DecisionTrace:
    def __init__(self):
        self.lock = Lock()
        self.barrier = None
        self.records = []

    def before_commit(self, request):
        with self.lock:
            barrier = self.barrier
            if barrier is not None and barrier.job_id is None:
                barrier.job_id = request["jobId"]
                barrier.entered.set()
            else:
                barrier = None
        return barrier is None or barrier.release.wait(8)

    @contextmanager
    def hold_commit(self):
        barrier = CommitBarrier()
        with self.lock:
            self.barrier = barrier
        try:
            yield barrier
        finally:
            barrier.release.set()
            with self.lock:
                self.barrier = None

    def observed(self, request, response):
        scopes = tuple((scope["rowId"], scope["fieldId"], verdict)
                       for scope, verdict in zip(request["scopes"], response["verdicts"], strict=True)
                       if scope["toolId"] == TOOL)
        with self.lock:
            self.records.append((request["jobId"], request["purpose"], response["policyRevision"], scopes))

    def decisions(self, job_id, purpose):
        with self.lock:
            return [(revision, scopes) for job, kind, revision, scopes in self.records
                    if job == job_id and kind == purpose]


@contextmanager
def _tc_proxy(target):
    trace = DecisionTrace()
    paths = {"/internal/ai/v1/contract", "/internal/ai/v1/access-decisions", "/internal/ai/v1/query"}

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def relay(self):
            if self.path not in paths:
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 512 * 1024:
                    self.send_error(413)
                    return
                body = self.rfile.read(length)
                decision = read_json(body) if self.path.endswith("/access-decisions") else None
                if (decision and decision["purpose"] == "RESULT_COMMIT"
                        and any(scope["toolId"] == TOOL for scope in decision["scopes"])
                        and not trace.before_commit(decision)):
                    self.send_error(504)
                    return
                headers = {key: value for key, value in self.headers.items()
                           if key.lower() in {"authorization", "content-type", "x-request-id",
                                              "x-actor-subject", "x-delegation-id"}}
                headers["Accept-Encoding"] = "identity"
                upstream = client.request(self.command, self.path, content=body, headers=headers)
                if decision and upstream.status_code == 200:
                    trace.observed(decision, upstream.json())
                self.send_response(upstream.status_code)
                if "Content-Type" in upstream.headers:
                    self.send_header("Content-Type", upstream.headers["Content-Type"])
                self.send_header("Content-Length", str(len(upstream.content)))
                self.end_headers()
                self.wfile.write(upstream.content)
            except (httpx.HTTPError, ValueError, KeyError):
                self.send_error(502)
            except (BrokenPipeError, ConnectionResetError):
                return

        do_GET = do_POST = relay

    with httpx.Client(base_url=target.tc_url, trust_env=False, follow_redirects=False, timeout=5) as client:
        with ThreadingHTTPServer(("127.0.0.1", target.proxy_port), Proxy) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield trace
            finally:
                server.shutdown()
                thread.join(timeout=5)


def _verify_fixture(tc):
    assert tc.execute("SELECT count(*) FROM public.flyway_schema_history WHERE version = '12' AND success").fetchone() == (1,)
    assert tc.execute("""
        SELECT flow.message_name, flow.workflow_name FROM public.tc_model_message_flow flow
        JOIN public.tc_eqp eqp USING (model_version_key) WHERE eqp.eqp_id = 'P3_TEST_EQP'
        ORDER BY flow.message_flow_key
        """).fetchall() == list(zip(*VALUES.values(), strict=True))
    assert tc.execute("""
        SELECT member.user_pk, member.group_id FROM public.tc_user_group_member member
        JOIN public.tc_user_group policy_group USING (group_id)
        WHERE policy_group.is_active AND member.user_pk IN (99000901,99000902)
        ORDER BY member.user_pk, member.group_id
        """).fetchall() == [(99000901, 99000901), (99000901, GROUP), (99000902, CONTROL_GROUP)]
    assert tc.execute("SELECT count(*) FROM public.tc_ai_field_block").fetchone() == (0,)


@contextmanager
def _control_model_permission(tc):
    # 일반 권한 거절을 본 뒤 대조 계정에도 모델 읽기만 부여해 그룹 차단의 범위를 비교합니다.
    row = tc.execute("""
        INSERT INTO public.tc_user_group_permission (group_id, perm_id)
        SELECT %s, perm_id FROM public.tc_ui_permission WHERE perm_code = 'MODEL_READ' AND is_active
        RETURNING perm_id
        """, (CONTROL_GROUP,)).fetchone()
    assert row is not None
    try:
        yield
    finally:
        tc.execute("DELETE FROM public.tc_user_group_permission WHERE group_id=%s AND perm_id=%s",
                   (CONTROL_GROUP, row[0]))


def _open_browser(browser, target, user, password):
    from hashlib import sha256

    context = browser.new_context(service_workers="block")
    origin = urlsplit(target.browser_url).netloc
    context.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).netloc == origin else route.abort())
    page = context.new_page()
    page.goto(target.browser_url)
    page.locator("#userId").fill(user)
    page.locator("#password").fill(password)
    page.locator('button[type="submit"]').click()
    with page.expect_response(lambda response: response.url.endswith("/api/ai/session") and response.ok) as session:
        page.get_by_role("button", name="AI 대화 열기", exact=True).click()
    assert session.value.json()["integrationVersion"] == target.integration_version
    asset_url = session.value.url.removesuffix("/session") + "/assets/widget.js"
    asset = page.request.get(asset_url, max_redirects=0)
    assert asset.ok and sha256(asset.body()).hexdigest() == target.widget_sha256
    return page, page.locator("nori-ai-widget")


@dataclass(frozen=True)
class Receipt:
    job_id: str
    conversation: str
    endpoint: str
    answer_index: int


def _send(page, widget, question, *, new=True):
    if new:
        widget.get_by_role("button", name="새 대화", exact=True).click()
    answer_index = widget.get_by_role("region", name="답변", exact=True).count()
    widget.get_by_role("textbox", name="질문", exact=True).fill(question)
    with page.expect_response(lambda response: response.request.method == "POST" and re.search(
        r"/api/ai/v1/(?:query|conversations/[^/]+/messages)$", response.url,
    )) as accepted:
        widget.get_by_role("button", name="보내기", exact=True).click()
    assert accepted.value.status == 202
    data = accepted.value.json()
    job_id, conversation = str(UUID(data["jobId"])), str(UUID(data["conversationId"]))
    return Receipt(job_id, conversation,
                   accepted.value.url.split("/v1/", 1)[0] + f"/v1/analyses/{job_id}", answer_index)


def _read(page, url):
    response = page.request.get(url, max_redirects=0)
    assert response.status == 200
    return response.json()


def _completed(page, widget, receipt):
    deadline = monotonic() + 45
    while monotonic() < deadline:
        view = _read(page, receipt.endpoint)
        if view["terminalAt"] is not None:
            assert view["jobId"] == receipt.job_id
            break
        sleep(0.1)
    else:
        pytest.fail(f"Job {receipt.job_id}의 종결을 시간 안에 관측하지 못했습니다")
    events = page.request.get(receipt.endpoint + "/events", max_redirects=0)
    assert events.status == 200 and "text/event-stream" in events.headers["content-type"]
    text = events.text()
    frames = [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data:")]
    assert frames and all(frame["jobId"] == receipt.job_id for frame in frames)
    sequences = [frame["seq"] for frame in frames]
    assert sequences == sorted(set(sequences))
    assert frames[-1]["type"] in {"job.completed", "job.partial", "job.failed"}
    answer = widget.get_by_role("region", name="답변", exact=True).nth(receipt.answer_index).locator(".answer-text")
    answer.wait_for(state="visible")
    return view, answer.inner_text(), text


def _projection(evidence, *, visible, hidden=()):
    view, answer, events = evidence
    public = json.dumps(view, ensure_ascii=False) + "\n" + answer + "\n" + events
    assert all(marker in answer for marker in visible)
    assert all(marker not in public for marker in hidden)


def _related_urls(receipt, view):
    payload = view["result"]["payload"]
    citations = payload["answer"]["citations"]
    blocks = payload["blocks"]
    assert citations and blocks
    return [receipt.endpoint, *(f"{receipt.endpoint}/evidence/{item['evidenceId']}/source" for item in citations),
            *(f"{receipt.endpoint}/blocks/{item['id']}/export" for item in blocks)]


def _scope_verdicts(trace, receipt, purpose, revision, expected):
    decisions = trace.decisions(receipt.job_id, purpose)
    assert decisions and all(observed == revision for observed, _ in decisions)
    scopes = {scope for _, batch in decisions for scope in batch}
    for field_id, verdict in expected.items():
        assert {row for row, name, value in scopes if name == field_id and value == verdict and row} == FLOW_ROWS


def _field_revocation(tc, broker, trace, page, widget, control_page, control_widget, target, baseline, history):
    for blocked, independent in (tuple(VALUES), tuple(reversed(VALUES))):
        prior = tc.execute("SELECT revision FROM public.tc_ai_policy_revision WHERE singleton").fetchone()[0]
        with trace.hold_commit() as hold:
            pending = _send(page, widget, BOTH_QUESTION, new=False)
            assert pending.conversation == history.conversation
            assert hold.entered.wait(40) and hold.job_id == pending.job_id
            try:
                tc.execute("INSERT INTO public.tc_ai_field_block (group_id,tool_id,field_id) VALUES (%s,%s,%s)",
                           (GROUP, TOOL, blocked))
                revision = tc.execute("SELECT revision FROM public.tc_ai_policy_revision WHERE singleton").fetchone()[0]
                assert revision == prior + 1
                hold.release.set()
                committed = _completed(page, widget, pending)
                _projection(committed, visible=VALUES[independent], hidden=VALUES[blocked])
                sources = [_read(page, url) for url in _related_urls(pending, committed[0])[1:]]
                public_sources = json.dumps(sources, ensure_ascii=False)
                assert all(marker not in public_sources for marker in VALUES[blocked])
                _scope_verdicts(trace, pending, "RESULT_COMMIT", revision, {blocked: "DENY", independent: "ALLOW"})
                follow_up = _send(page, widget, "앞서 확인한 두 Flow를 다시 정리해 주세요.", new=False)
                assert follow_up.conversation == pending.conversation
                _projection(_completed(page, widget, follow_up), visible=VALUES[independent], hidden=VALUES[blocked])
                inputs = broker.execute("SELECT input FROM broker.model_call WHERE job_id = %s", (follow_up.job_id,)).fetchall()
                assert inputs and all(marker not in json.dumps(inputs, ensure_ascii=False) for marker in VALUES[blocked])
                _scope_verdicts(trace, follow_up, "HISTORY_USE", revision, {blocked: "DENY", independent: "ALLOW"})
                for url in baseline[blocked]:
                    view = _read(page, url)
                    assert set(view) == DENIED_KEYS and view["resultAccess"] == "DENIED"
                assert all(_read(page, url).get("resultAccess") != "DENIED" for url in baseline[independent])
                _projection(_completed(page, widget, _send(page, widget, BOTH_QUESTION)),
                            visible=VALUES[independent], hidden=VALUES[blocked])
                control = _send(control_page, control_widget, BOTH_QUESTION)
                _projection(_completed(control_page, control_widget, control), visible=sum(VALUES.values(), ()))
                _scope_verdicts(trace, control, "RESULT_COMMIT", revision, {blocked: "ALLOW", independent: "ALLOW"})
                _projection(_completed(page, widget, _send(page, widget, target.document_question)),
                            visible=(target.document_marker,))
            finally:
                hold.release.set()
                tc.execute("DELETE FROM public.tc_ai_field_block WHERE group_id=%s AND tool_id=%s AND field_id=%s",
                           (GROUP, TOOL, blocked))
        assert all(_read(page, url).get("resultAccess") != "DENIED" for url in baseline[blocked])
        history = _send(page, widget, BOTH_QUESTION)
        _projection(_completed(page, widget, history), visible=sum(VALUES.values(), ()))


def test_tc_field_revocation_closes_commit_history_and_saved_reads(record_property):
    target, directory = approved("NORI_BROKER_LIVE_TC_AUTH_CONFIG", Target, "승인된 격리 TC 인수 입력이 필요합니다")
    from playwright.sync_api import sync_playwright

    login = Login.model_validate(read_json(read_input(directory / target.login_file)))
    record_property("tc_candidate_sha", target.tc_candidate_sha)
    record_property("broker_candidate_sha", target.broker_candidate_sha)
    with (_database(target.tc_database, directory, writable=True) as tc,
          _database(target.broker_database, directory) as broker, _tc_proxy(target) as trace,
          sync_playwright() as playwright):
        _verify_fixture(tc)
        assert broker.execute("SELECT version_num FROM broker.alembic_version").fetchone() == ("0007_system_revision",)
        browser = playwright.chromium.launch()
        try:
            page, widget = _open_browser(browser, target, "p3_reader", login.reader)
            limited, limited_widget = _open_browser(browser, target, "p3_other", login.limited)
            baseline = {}
            for field_id, question in FLOW_QUESTION.items():
                receipt = _send(page, widget, question)
                evidence = _completed(page, widget, receipt)
                _projection(evidence, visible=VALUES[field_id])
                baseline[field_id] = _related_urls(receipt, evidence[0])
                assert all(_read(page, url).get("resultAccess") != "DENIED" for url in baseline[field_id])
            history = _send(page, widget, BOTH_QUESTION)
            _projection(_completed(page, widget, history), visible=sum(VALUES.values(), ()))
            _projection(_completed(limited, limited_widget, _send(limited, limited_widget, BOTH_QUESTION)),
                        visible=(), hidden=sum(VALUES.values(), ()))
            limited.context.close()
            with _control_model_permission(tc):
                control_page, control_widget = _open_browser(browser, target, "p3_other", login.limited)
                _field_revocation(tc, broker, trace, page, widget, control_page, control_widget, target, baseline, history)
        finally:
            browser.close()
