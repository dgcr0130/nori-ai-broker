"""SPEC 009의 격리 TC 후보 두 Pod에서 실제 접수 증명 발급을 검증합니다.

NORI_BROKER_LIVE_CUTOVER_CONFIG의 파일은 격리 클러스터·두 후보 Pod,
두 PostgreSQL Pod, 활성 epoch, 승인한 프런트 origin과 제한 자격 파일을 지정합니다.
session_file에는 동일 출처 정상 로그인에서 회수한 origin, subject, cookie,
csrf_token만 넣습니다. DB는 시험 전용이며 TC DB 관측자는 epoch 행 잠금과
후보 앱 세션의 pg_stat_activity 조회 권한을 가집니다.
"""

import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from ipaddress import ip_address
from threading import Barrier
from time import monotonic, sleep
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row
from pydantic import Field, model_validator

from nori_ai_broker.json_codec import read_json
from nori_ai_broker.model_contract import Name, canonical, fingerprint

from _live_models import AcceptanceConfig, IsolatedCluster, Pod, approved, forward, kubectl, read_input, verify_pod

CSRF_HEADER = "X-Nori-AI-CSRF"
ISSUANCE_PATH = "/api/ai/admission-origin"
LOCK_WAIT_SECONDS = 3


class CutoverDatabase(AcceptanceConfig):
    pod: Pod
    database: Name
    user: Name
    password_file: str
    port: Annotated[int, Field(ge=1, le=65535)] = 5432


class BrowserSession(AcceptanceConfig):
    origin: str
    subject: Annotated[str, Field(min_length=1, max_length=64)]
    cookie: Annotated[str, Field(min_length=1, max_length=8192, repr=False)]
    csrf_token: Annotated[str, Field(min_length=1, max_length=512, repr=False)]


class CutoverCase(IsolatedCluster):
    candidates: Annotated[list[Pod], Field(min_length=2, max_length=2)]
    origin: str
    system: Literal["tc"] = "tc"
    integration_version: Annotated[str, Field(min_length=1, max_length=64)]
    epoch: Annotated[int, Field(ge=1)]
    session_file: str
    tc_database: CutoverDatabase
    candidate_db_user: Name
    broker_database: CutoverDatabase

    @model_validator(mode="after")
    def bind_candidate(self):
        first, second = self.candidates
        if (
            first.namespace != "tc" or second.namespace != "tc" or first.name == second.name or first.uid == second.uid
            or first.image_digest != second.image_digest or self.tc_database.database in {"nori_ai_gateway", "nori_ai_broker"}
            or self.broker_database.database != "nori_ai_broker"
        ):
            raise ValueError("서로 다른 두 시험 TC Pod와 동일 digest, 시험 전용 데이터베이스가 필요합니다")
        target = urlsplit(self.origin)
        if (
            target.scheme != "https" or target.hostname != target.netloc or target.username is not None or target.port
            or target.path or target.query or target.fragment or not re.fullmatch(r"[a-z0-9.-]+\.[a-z0-9-]+", target.netloc)
        ):
            raise ValueError("동일 출처 HTTPS 시험 hostname이 필요합니다")
        return self


def _browser_session(case, directory):
    path = directory / case.session_file
    try:
        if not path.is_file() or (os.name != "nt" and path.stat().st_mode & 0o077):
            raise ValueError
        session = BrowserSession.model_validate(read_json(read_input(path)))
        cookies = SimpleCookie(session.cookie)
        csrf = cookies.get("NORI_AI_XSRF")
        if (
            session.origin != case.origin or csrf is None or csrf.value != session.csrf_token
            or any(ord(char) < 32 or ord(char) > 126 for char in session.cookie + session.csrf_token)
        ):
            raise ValueError
        return session
    except (OSError, ValueError, CookieError):
        pytest.fail("승인된 동일 출처 정상 로그인의 제한 세션 파일을 확인해 주세요", pytrace=False)


@contextmanager
def _database(case, configuration, directory, *, locking=False):
    with forward(case, configuration.pod, configuration.port) as port:
        password = read_input(directory / configuration.password_file).decode("utf-8").rstrip("\r\n")
        options = "-c statement_timeout=5000 -c lock_timeout=3000 -c timezone=UTC"
        options += " -c idle_in_transaction_session_timeout=7000" if locking else " -c default_transaction_read_only=on"
        try:
            connection = psycopg.connect(
                host="127.0.0.1", hostaddr="127.0.0.1", port=port, dbname=configuration.database,
                user=configuration.user, password=password, options=options, connect_timeout=4,
                autocommit=not locking, row_factory=dict_row,
            )
        except psycopg.Error:
            pytest.fail("승인된 시험 PostgreSQL 연결을 설정할 수 없습니다", pytrace=False)
        with connection:
            identity = connection.execute(
                """SELECT current_database() AS database, current_user AS role,
                          current_setting('transaction_read_only') AS read_only"""
            ).fetchone()
            assert identity == {"database": configuration.database, "role": configuration.user,
                                "read_only": "off" if locking else "on"}
            if locking:
                connection.commit()
            yield connection


def _waiters(observer, holder_pid, candidate_db_user, addresses):
    deadline = monotonic() + LOCK_WAIT_SECONDS
    while monotonic() < deadline:
        rows = observer.execute(
            """SELECT pid, host(client_addr) AS address, query_start, pg_blocking_pids(pid) AS blockers
               FROM pg_stat_activity
               WHERE datname = current_database() AND usename = %s AND wait_event_type = 'Lock'
                 AND query LIKE 'SELECT public.tc_ai_lock_admission_origin_epoch(%%'
                 AND host(client_addr) = ANY(%s)""",
            (candidate_db_user, addresses),
        ).fetchall()
        if len(rows) == 2 and {row["address"] for row in rows} == set(addresses):
            first, second = rows
            for row, other in ((first, second), (second, first)):
                if holder_pid not in row["blockers"] and (
                    other["pid"] not in row["blockers"] or holder_pid not in other["blockers"]
                ):
                    break
            else:
                return rows
        sleep(0.02)
    pytest.fail("두 Pod의 발급 연결이 같은 활성 epoch 행 잠금을 기다린 근거를 확인할 수 없습니다", pytrace=False)


def _broker_counts(db, system, subject):
    return db.execute(
        """SELECT
           (SELECT count(*) FROM broker.job WHERE owner_system = %(system)s AND owner_subject = %(subject)s) AS jobs,
           (SELECT count(*) FROM broker.message m JOIN broker.conversation c ON c.id = m.conversation_id
            WHERE c.owner_system = %(system)s AND c.owner_subject = %(subject)s) AS messages,
           (SELECT count(*) FROM broker.reservation r JOIN broker.job j ON j.id = r.job_id
            WHERE j.owner_system = %(system)s AND j.owner_subject = %(subject)s) AS reservations""",
        {"system": system, "subject": subject},
    ).fetchone()


def _session_preflight(client, expected, case):
    response = client.get("/api/ai/session")
    assert response.status_code == 200, "두 후보 Pod가 같은 정상 로그인 세션을 받아야 합니다"
    session = read_json(response.content)
    assert session.get("subject") == expected.subject and session.get("integrationVersion") == case.integration_version
    assert session.get("admissionOriginEpoch") == str(case.epoch)
    assert (session.get("csrf") or {}).get("headerName") == CSRF_HEADER


def _issue(client, body, barrier):
    barrier.wait(timeout=3)
    try:
        response = client.post(ISSUANCE_PATH, content=body, headers={"Content-Type": "application/json"})
    except httpx.HTTPError:
        pytest.fail("격리 후보 Pod의 접수 증명 응답을 받을 수 없습니다", pytrace=False)
    assert response.status_code == 200, f"접수 증명 발급 상태가 {response.status_code}입니다"
    payload = read_json(response.content)
    if not isinstance(payload, dict) or set(payload) != {"idempotencyKey", "originProof"} or not all(
        isinstance(value, str) for value in payload.values()
    ):
        pytest.fail("접수 증명 발급 응답 외피가 기존 계약과 다릅니다", pytrace=False)
    request_id = response.headers["X-Request-Id"]
    assert request_id == str(UUID(request_id))
    return request_id, payload


def _pod_log(case, pod, request_id, since):
    verify_pod(case, pod)
    output = kubectl(
        case, "-n", pod.namespace, "logs", pod.name, "-c", pod.container, "--timestamps", f"--since-time={since}",
    ).decode("utf-8", errors="replace")
    match = [line for line in output.splitlines()
             if f"requestId={request_id} " in line and " stage=admission-origin httpStatus=200 " in line]
    assert len(match) == 1, "후보 Pod 서비스 로그에서 같은 발급 요청을 확인할 수 없습니다"
    elapsed = re.search(r"\belapsedMs=(\d+)\b", match[0])
    assert elapsed is not None
    return match[0].split(maxsplit=1)[0], int(elapsed[1])


def test_two_real_candidate_pods_issue_the_same_origin_once(record_property):
    case, directory = approved(
        "NORI_BROKER_LIVE_CUTOVER_CONFIG", CutoverCase,
        "승인된 별도 TC 시험 클러스터와 후보 Pod·시험 DB·브라우저 세션이 필요합니다",
    )
    session = _browser_session(case, directory)
    pod_ips = [str(ip_address(verify_pod(case, pod)["status"]["podIP"])) for pod in case.candidates]
    assert len(set(pod_ips)) == 2
    nonce = uuid4().hex
    path = "/v1/analyses"
    question = {"query": "격리된 후보 두 대의 동일 발급을 확인하는 시험 질문입니다."}
    request = canonical({"nonce": nonce, "path": path, "body": question})
    empty = {"jobs": 0, "messages": 0, "reservations": 0}
    with ExitStack() as connections:
        clients = []
        for pod in case.candidates:
            port = connections.enter_context(forward(case, pod, 8080))
            client = connections.enter_context(httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, follow_redirects=False, timeout=8,
                headers={"Host": urlsplit(case.origin).netloc, "Origin": case.origin, "Cookie": session.cookie,
                         CSRF_HEADER: session.csrf_token, "X-Nori-AI-Admission-Epoch": str(case.epoch)},
            ))
            _session_preflight(client, session, case)
            clients.append(client)
        broker = connections.enter_context(_database(case, case.broker_database, directory))
        assert _broker_counts(broker, case.system, session.subject) == empty
        observer = connections.enter_context(_database(case, case.tc_database, directory))
        holder = connections.enter_context(_database(case, case.tc_database, directory, locking=True))
        owns = observer.execute(
            """SELECT current_user = %s OR pg_has_role(current_user, 'pg_read_all_stats', 'USAGE') AS visible""",
            (case.candidate_db_user,),
        ).fetchone()
        assert owns["visible"], "시험 TC DB의 후보 Pod 세션을 확인할 조회 권한이 필요합니다"
        since = (datetime.now(UTC) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        executor = connections.enter_context(ThreadPoolExecutor(max_workers=2))
        barrier = Barrier(3)
        try:
            lock = holder.execute(
                """SELECT epoch, state, pg_backend_pid() AS pid
                   FROM public.tc_ai_admission_origin_epoch WHERE singleton FOR UPDATE"""
            ).fetchone()
            assert lock and lock["epoch"] == case.epoch and lock["state"] == "OPEN", "시험 활성 epoch가 다릅니다"
            futures = [executor.submit(_issue, client, request, barrier) for client in clients]
            barrier.wait(timeout=3)
            waiters = _waiters(observer, lock["pid"], case.candidate_db_user, pod_ips)
            assert not any(future.done() for future in futures)
        finally:
            holder.rollback()
        first, second = [future.result(timeout=8) for future in futures]
        if first[0] == second[0] or first[1] != second[1]:
            pytest.fail("두 Pod의 추적 ID 또는 공통 발급 결과가 맞지 않습니다", pytrace=False)
        issued = first[1]
        key = issued["idempotencyKey"]
        if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", key) or not re.fullmatch(
            re.escape(key) + r"\.[A-Za-z0-9_-]{43}", issued["originProof"],
        ):
            pytest.fail("발급 키 또는 증명 형식이 기존 계약과 다릅니다", pytrace=False)
        rows = observer.execute(
            """SELECT idempotency_key, origin_proof, path, fingerprint
               FROM public.tc_ai_admission_origin_issuance
               WHERE epoch = %s AND system_id = %s AND subject = %s AND nonce = %s""",
            (case.epoch, case.system, session.subject, nonce),
        ).fetchall()
        if rows != [{"idempotency_key": key, "origin_proof": issued["originProof"],
                     "path": path, "fingerprint": fingerprint(question)}]:
            pytest.fail("응답 두 건의 발급 결과와 TC 유일 원장 행이 다릅니다", pytrace=False)
        assert _broker_counts(broker, case.system, session.subject) == empty
    for pod, address, result in zip(case.candidates, pod_ips, (first, second), strict=True):
        row = next(item for item in waiters if item["address"] == address)
        logged_at, elapsed = _pod_log(case, pod, result[0], since)
        record_property(f"pod_{pod.name}", f"{pod.uid} {result[0]} {row['query_start'].isoformat()} {logged_at} {elapsed}ms")
