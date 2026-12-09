"""실제 수신 펜스와 브로커 영속 정원 대사를 검증합니다.

NORI_BROKER_LIVE_FENCE_CONFIG는 시험 전용 PVC와 비활성 시험 브로커 DB를
지정합니다. 이 시험은 격리 수신기의 1세대를 영구 차단합니다.
NORI_BROKER_LIVE_RECOVERY_ENDED_CONFIG와
NORI_BROKER_LIVE_RECOVERY_NOT_STARTED_CONFIG는 별도 제어 실측에서
이미 발생한 호출을 고정하며 해당 브로커 DB를 읽기 전용으로 대사합니다.
"""

import http.client
import socket
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row
from pydantic import Field

from nori_ai_broker.json_codec import read_json
from nori_ai_broker.model_contract import Name, proof_time, verify_proof
from nori_ai_broker.model_egress import _binding, _terminal

from _live_models import AcceptanceConfig, LiveModels, Pod, Target, Uid, approved, forward, kubectl, read_input, verify_pod

PROMPT = "안녕하세요. 시험 연결에서 한국어로 짧게 인사해 주세요."
LEDGER_QUERY = """
import json, os, sqlite3, sys
from pathlib import Path

group, *selected = sys.argv[1:]
uri = Path(os.environ["NORI_MODEL_RECEIVER_STATE"]).as_uri() + "?mode=ro"
with sqlite3.connect(uri, uri=True, timeout=2) as db:
    config = json.loads(Path(os.environ["NORI_MODEL_RECEIVER_CONFIG"]).read_bytes())
    generation = db.execute("SELECT generation FROM receiver_group WHERE group_id = ?", (group,)).fetchone()[0]
    calls = db.execute(
        "SELECT count(*), count(*) - count(terminal) FROM receiver_call WHERE group_id = ?", (group,),
    ).fetchone()
    fences = db.execute(
        "SELECT generation FROM receiver_fence WHERE group_id = ? ORDER BY generation", (group,),
    ).fetchall()
    ids = {}
    for call_id in selected:
        rows = db.execute(
            "SELECT attempt, received_at, terminal FROM receiver_call WHERE group_id = ? AND call_id = ?",
            (group, call_id),
        ).fetchall()
        ids[call_id] = [[attempt, received, json.loads(proof) if proof else None] for attempt, received, proof in rows]
    print(json.dumps({"c": config["groups"][group]["limit"], "generation": generation,
                      "count": calls[0], "pending": calls[1], "fences": [item[0] for item in fences], "calls": ids}))
"""


class DatabaseTarget(AcceptanceConfig):
    pod: Pod
    user: Name
    password_file: str
    port: Annotated[int, Field(ge=1, le=65535)] = 5432


class FenceCase(Target):
    receiver_pvc_uid: Uid
    control_token_file: str
    database: DatabaseTarget


class RecoveryCase(Target):
    database: DatabaseTarget
    prior_call: Uid
    next_call: Uid
    # 제어 실측에서 첫 대사 직후 관찰한 시각을 재조회 결과와 대조합니다.
    first_release_at: str


@contextmanager
def _read_only_database(target, directory):
    db = target.database
    with forward(target, db.pod, db.port) as port:
        password = read_input(directory / db.password_file).decode("utf-8").rstrip("\r\n")
        try:
            connection = psycopg.connect(
                host="127.0.0.1", hostaddr="127.0.0.1", port=port, dbname="nori_ai_broker", user=db.user,
                password=password,
                options="-c default_transaction_read_only=on -c statement_timeout=5000 -c timezone=UTC",
                connect_timeout=4, row_factory=dict_row,
            )
        except psycopg.Error:
            pytest.fail("격리 브로커 DB의 읽기 전용 관찰 연결을 설정할 수 없습니다", pytrace=False)
        with connection:
            settings = connection.execute(
                """SELECT current_database() AS database, current_user AS role,
                          current_setting('transaction_read_only') AS read_only"""
            ).fetchone()
            assert settings == {"database": "nori_ai_broker", "role": db.user, "read_only": "on"}
            yield connection


def _ledger(target, *call_ids):
    pod = target.receiver
    verify_pod(target, pod)
    return read_json(kubectl(
        target, "-n", pod.namespace, "exec", pod.name, "-c", pod.container,
        "--", "python", "-c", LEDGER_QUERY, target.group, *call_ids,
    ))


def _assert_unused_receiver(case, directory):
    pod = case.receiver
    verify_pod(case, pod)
    document = read_json(kubectl(case, "-n", pod.namespace, "get", "pod", pod.name, "-o", "json"))
    states = [item for item in document["spec"]["volumes"] if item["name"] == "state"]
    assert len(states) == 1, "수신기의 시험 전용 영속 볼륨을 확인할 수 없습니다"
    claim = states[0]["persistentVolumeClaim"]["claimName"]
    pvc = read_json(kubectl(case, "-n", pod.namespace, "get", "pvc", claim, "-o", "json"))
    assert pvc["metadata"]["uid"] == case.receiver_pvc_uid and pvc["status"]["phase"] == "Bound"
    assert _ledger(case) == {"c": 1, "generation": 1, "count": 0, "pending": 0, "fences": [], "calls": {}}, (
        "이미 사용한 원장에서는 수신 펜스를 실행할 수 없습니다"
    )
    with _read_only_database(case, directory) as db:
        gate = db.execute("SELECT runtime_revision FROM broker.admission_gate WHERE id").fetchone()
        group = db.execute("SELECT id FROM broker.model_group WHERE id = %s", (case.group,)).fetchone()
        assert gate == {"runtime_revision": None} and group is None, "연결된 브로커 런타임은 비활성이어야 합니다"


def _proof_request(models, client, token_file, call):
    operation = f"calls/{call.binding['call_id']}/{call.binding['attempt']}"
    response = models.control(client, token_file, operation, call.binding)
    assert response.status_code == 200
    return response.json()


def test_real_receiver_response_loss_old_connections_and_generation_reopen(record_property):
    case, directory = approved(
        "NORI_BROKER_LIVE_FENCE_CONFIG", FenceCase,
        "실제 펜싱용 격리 클러스터 UID·수신기 Pod/PVC UID·비활성 시험 DB가 필요합니다",
    )
    models = LiveModels(case, directory)
    profile = models.profile("classification")
    path, payload, _ = profile.prepare({"text": PROMPT})
    with models.connect() as (client, port):
        _assert_unused_receiver(case, directory)
        premature = models.call(profile, path, payload, generation=2)
        with models.stream(client, premature, 5) as response:
            assert response.status_code == 409
        lost = models.call(profile, path, payload)
        # 수신기의 실제 상류 종료 기록이 생성된 뒤 논리 호출자에게 응답 본문을 전달하지 않습니다.
        with models.stream(client, lost, profile.timeout_seconds) as response:
            observed = models.terminal(response, lost)
        assert _proof_request(models, client, case.control_token_file, lost) == observed
        with models.stream(client, lost, 5) as response:
            assert response.status_code == 409
        assert _ledger(case, lost.binding["call_id"])["count"] == 1

        queued = models.call(profile, path, payload)
        wire = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            original = models.ca.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=5),
                                             server_hostname=models.hostname)
            wire.sock = original
            wire.request("GET", "/health/ready")
            with wire.getresponse() as health:
                assert health.status == 204
                health.read()
            assert wire.sock is original
            wire.putrequest("POST", queued.path)
            headers = queued.headers(directory / case.sender_dir)
            for name, value in headers.items():
                wire.putheader(name, value)
            wire.putheader("Content-Length", str(len(queued.content)))
            wire.endheaders(queued.content[:1])
            fence = models.control(client, case.control_token_file, "fence", {"generation": 1})
            assert fence.status_code == 200
            fence_proof = fence.json()
            cut = verify_proof(models.group.controller_key, fence_proof, {
                "kind": "fence", "group": case.group, "generation": 1, "sender": f"{case.group}:1",
                "new_connections_blocked": True, "existing_connections_blocked": True, "queued_sends_blocked": True,
            })
            assert proof_time(observed["body"]["received_at"]) <= proof_time(cut["last_accept_at"])
            assert proof_time(cut["last_accept_at"]) <= proof_time(cut["effective_at"]) < proof_time(queued.binding["deadline"])
            wire.send(queued.content[1:])
            with wire.getresponse() as delayed:
                assert delayed.status == 409
                delayed.read()
            assert wire.sock is original, "기존 TLS 연결이 재사용되어야 합니다"
            existing = models.call(profile, path, payload)
            wire.request("POST", existing.path, body=existing.content, headers=existing.headers(directory / case.sender_dir))
            with wire.getresponse() as reused:
                assert reused.status == 409
                reused.read()
        finally:
            wire.close()
        fresh = models.call(profile, path, payload)
        with httpx.Client(base_url=client.base_url, verify=models.ca, trust_env=False) as new_client:
            with models.stream(new_client, fresh, 5) as response:
                assert response.status_code == 409
        for call in (queued, existing, fresh):
            proof = _proof_request(models, client, case.control_token_file, call)
            body = verify_proof(models.group.controller_key, proof, {
                **call.binding, "kind": "terminal", "sealed": True, "state": "not_started",
            })
            assert proof_time(body["observed_at"]) >= proof_time(cut["effective_at"])
        assert _proof_request(models, client, case.control_token_file, lost) == observed
        selection = [call.binding["call_id"] for call in (lost, queued, existing, fresh)]
        old = _ledger(case, *selection)
        assert old["count"] == 1 and old["pending"] == 0 and old["fences"] == [1]
        assert [len(old["calls"][call_id]) for call_id in selection] == [1, 0, 0, 0]
        next_call = models.call(profile, path, payload, generation=2)
        _, next_proof = models.infer(client, next_call, profile.timeout_seconds)
        updated = _ledger(case, next_call.binding["call_id"])
        assert updated["generation"] == 2 and updated["count"] == 2 and updated["pending"] == 0
        assert updated["calls"][next_call.binding["call_id"]][0][2] == next_proof
    record_property("receiver_pod_uid", case.receiver.uid)
    record_property("fence_effective_at", cut["effective_at"])
    record_property("lost_response_call", lost.binding["call_id"])
    record_property("next_generation_call", next_call.binding["call_id"])


@pytest.mark.parametrize("state", ["ended", "not_started"])
def test_measured_recovery_matches_broker_and_receiver_ledgers(state, record_property):
    case, directory = approved(
        f"NORI_BROKER_LIVE_RECOVERY_{state.upper()}_CONFIG", RecoveryCase,
        "승인된 격리 Worker/집행기 제어 실측의 호출 ID·첫 정원 반환 시각과 시험 DB가 필요합니다",
    )
    models = LiveModels(case, directory)
    with _read_only_database(case, directory) as db:
        prior = db.execute(
            """SELECT call_id, attempt, job_id, group_id, generation, ownership, digest, deadline,
                      consumed_at, state, released_at, receipt
               FROM broker.model_call WHERE group_id = %s AND call_id = %s ORDER BY attempt""",
            (case.group, case.prior_call),
        ).fetchall()
        assert len(prior) == 1, "대사 대상 호출의 재전송/재배정 행 수가 다릅니다"
        call = prior[0]
        assert call["state"] == ("COMPLETED" if state == "ended" else "NOT_SENT")
        assert call["released_at"] == proof_time(case.first_release_at)
        fence = db.execute(
            "SELECT * FROM broker.model_fence WHERE group_id = %s AND generation = %s",
            (case.group, call["generation"]),
        ).fetchone()
        assert fence is not None
        cut = verify_proof(models.group.controller_key, fence["proof"], {
            "kind": "fence", "group": case.group, "generation": call["generation"],
            "sender": _binding(call)["sender"],
            "new_connections_blocked": True, "existing_connections_blocked": True, "queued_sends_blocked": True,
        })
        assert fence["effective_at"] == proof_time(cut["effective_at"]) <= call["released_at"]
        assert fence["last_accept_at"] == proof_time(cut["last_accept_at"]) <= fence["effective_at"]
        assert _terminal(call["receipt"], models.group.controller_key, call, datetime.now(UTC), fence)["state"] == state
        following = db.execute(
            """SELECT c.call_id, c.attempt, c.job_id, c.group_id, c.generation, c.ownership, c.digest, c.deadline,
                      c.consumed_at, c.state, c.released_at, c.receipt, j.status AS job_status
               FROM broker.model_call c JOIN broker.job j ON j.id = c.job_id
               WHERE c.group_id = %s AND c.call_id = %s""",
            (case.group, case.next_call),
        ).fetchall()
        assert len(following) == 1
        next_call = following[0]
        assert next_call["generation"] == call["generation"] + 1 and next_call["state"] == "COMPLETED"
        assert next_call["job_status"] == "SUCCEEDED" and next_call["job_id"] != call["job_id"]
        assert next_call["consumed_at"] >= call["released_at"]
        assert _terminal(next_call["receipt"], models.group.controller_key, next_call, datetime.now(UTC))["state"] == "ended"
    ledger = _ledger(case, case.prior_call, case.next_call)
    assert ledger["c"] == 1 and call["generation"] in ledger["fences"]
    if state == "ended":
        assert ledger["calls"][case.prior_call] == [[call["attempt"], call["receipt"]["body"]["received_at"], call["receipt"]]]
    else:
        assert ledger["calls"][case.prior_call] == []
    assert ledger["calls"][case.next_call] == [
        [next_call["attempt"], next_call["receipt"]["body"]["received_at"], next_call["receipt"]]
    ]
    record_property("receiver_pod_uid", case.receiver.uid)
    record_property("fence_effective_at", cut["effective_at"])
    record_property("released_at", call["released_at"].isoformat())
