import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from nori_ai_broker import model_egress
from nori_ai_broker.model_contract import canonical, proof_time
from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.worker import claim_job, resume_job
from nori_ai_broker.workflow import build_graph, next_step

from test_job_capacity import execution, submit
from test_model_receiver import DrainClock, GROUP, PATH, ReceiverTest, Upstream, runtime_for

pytestmark = pytest.mark.postgres


@pytest.fixture
def receiver_chain(tmp_path):
    with Upstream(0) as upstream, listener() as sock:
        upstream.chat_content = '{"decision":"confirmed"}'
        receiver = ReceiverTest(tmp_path, upstream, base_url=f"https://127.0.0.1:{sock.getsockname()[1]}")
        receiver.drain("vllm-metrics")
        yield receiver, upstream, sock


@contextmanager
def listener(port=0):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        yield sock


def runtime_config(receiver, registration):
    config = runtime_for(receiver)
    config.update(running=2, waiting=2, registration_revision=getattr(registration, "revision", "host"))
    system = dict(config["systems"]["host"], running=2, waiting=2)
    config["systems"] = {name: dict(system) for name in ("system-a", "system-b")}
    config["profiles"]["qwen"].update(timeout_seconds=5)
    return config


def ledger(receiver):
    with closing(sqlite3.connect(receiver.state)) as db:
        rows = db.execute("SELECT call_id, attempt, terminal FROM receiver_call ORDER BY rowid").fetchall()
        generation, = db.execute("SELECT generation FROM receiver_group WHERE group_id = ?", (GROUP,)).fetchone()
    return generation, rows


def model_call(db, job):
    row = db.execute("SELECT * FROM broker.model_call WHERE job_id = %s", (job,)).fetchone()
    assert row is not None
    return row


def send(egress, approval):
    return egress.client.post("/internal/model/v1/dispatch", json=approval.wire(),
                              headers={"Authorization": f"Bearer {egress.credential}"})


def replay(client, receiver, row, binding):
    headers = {
        "Authorization": f"Bearer {receiver.sender[binding['generation']]}",
        "Content-Type": "application/json",
        **{f"X-Nori-{name}": str(binding[key]) for name, key in (
            ("Group", "group"), ("Generation", "generation"), ("Call", "call_id"),
            ("Attempt", "attempt"), ("Ownership", "ownership"), ("Digest", "digest"), ("Deadline", "deadline"),
        )},
    }
    return client.post(PATH, content=canonical(row["payload"]["body"]), headers=headers)


def reconcile(egress, receiver):
    async def reconcile_group():
        async with http_client(receiver.verify) as control:
            return await model_egress.reconcile_received(egress.app.state.pool, control, egress.secrets, GROUP)

    return egress.run(reconcile_group())


async def run_job(store, egress):
    job = await claim_job(store, uuid4())
    if job is not None:
        async with http_client() as http:
            await resume_job(store, build_graph(store, EgressClient(egress.url, egress.credential, http)), job)
    return job


def approve(api, job_id):
    store = api.app.state.jobs
    job = api.run(claim_job(store, uuid4()))
    assert job["id"] == job_id
    return api.run(next_step(store, execution(job)))["approval"]


@pytest.mark.parametrize("limit", [2, 3])
def test_real_receiver_dispatches_configured_capacity_and_releases_each_call(
    receiver_chain, real_receiver_egress, registration, launch, activate, signers, database, eventually, limit,
):
    receiver, upstream, sock = receiver_chain
    receiver.capacity(limit)
    receiver.reconfigure({"timeout_seconds": 15})
    config = runtime_config(receiver, registration)
    config["running"] = limit + 1
    for system in config["systems"].values():
        system["running"] = limit + 1
    config["groups"][GROUP]["limit"] = limit
    config["pools"]["pool"]["limit"] = limit
    config["endpoints"]["qwen"]["limit"] = limit
    config["profiles"]["qwen"]["timeout_seconds"] = 15
    instance = receiver.new_receiver()
    db = database.admin
    with launch(phase_one_admission=False) as api, real_receiver_egress(receiver) as egress:
        with receiver.run(instance, listener=sock) as (client, _), ThreadPoolExecutor(max_workers=limit) as executor:
            assert api.run(activate(config, instance.registration(config)))
            upstream.allow.clear()
            jobs = []
            try:
                for _ in range(limit):
                    job = submit(api, signers[0])["jobId"]
                    approval = approve(api, job)
                    jobs.append((job, executor.submit(send, egress, approval)))
                eventually(lambda: len(upstream.requests) == limit)
                assert all(not request.done() for _, request in jobs)
                for job, _ in jobs:
                    row = model_call(db, job)
                    assert row["state"] == "CONSUMED" and row["released_at"] is None
                    assert receiver.terminal(client, model_egress._binding(row)).status_code == 409
                following = submit(api, signers[0])["jobId"]
                assert api.run(claim_job(api.app.state.jobs, uuid4())) is None
                assert model_call(db, following)["consumed_at"] is None
            finally:
                upstream.allow.set()
            for job, request in jobs:
                assert request.result(timeout=8).status_code == 204
                row = model_call(db, job)
                assert row["state"] == "COMPLETED" and row["released_at"] is not None
                assert row["receipt"] == receiver.terminal(client, model_egress._binding(row)).json()
            assert reconcile(egress, receiver)["released"] == 0
            assert api.run(run_job(api.app.state.jobs, egress))["id"] == following
            assert model_call(db, following)["state"] == "COMPLETED"
            assert len(upstream.requests) == limit + 1
            assert all(row[2] is not None for row in ledger(receiver)[1])


def test_real_receiver_drained_hold_releases_once_and_unblocks_other_job(
    receiver_chain, real_receiver_egress, registration, launch, activate, signers, database,
):
    receiver, upstream, sock = receiver_chain
    a, b = signers
    db = database.admin
    upstream.allow.clear()
    upstream.running = 1
    with launch(phase_one_admission=False) as api, real_receiver_egress(receiver) as egress:
        store = api.app.state.jobs
        with ThreadPoolExecutor(max_workers=1) as executor:
            port = sock.getsockname()[1]
            config = runtime_config(receiver, registration)
            instance = receiver.new_receiver()
            clock = DrainClock(instance)
            with receiver.run(instance, listener=sock) as (client, _):
                clock.synchronize()
                assert api.run(activate(config, instance.registration(config)))
                a_job = submit(api, a)["jobId"]
                approval = approve(api, a_job)
                dispatch = executor.submit(send, egress, approval)
                assert upstream.arrived.wait(8)
                sent = model_call(db, a_job)
                binding = model_egress._binding(sent)
                call_id = binding["call_id"]
                assert sent["state"] == "CONSUMED" and sent["released_at"] is None
                assert receiver.terminal(client, binding).status_code == 409
                assert ledger(receiver) == (1, [(call_id, approval.attempt, None)])
            assert dispatch.result(timeout=8).status_code == 204
        assert model_call(db, a_job)["state"] == "UNCERTAIN"
        assert ledger(receiver) == (1, [(call_id, approval.attempt, None)])

        instance = receiver.new_receiver()
        clock = DrainClock(instance)
        with listener(port) as sock, receiver.run(instance, listener=sock) as (client, _):
            clock.synchronize()
            assert receiver.terminal(client, binding).status_code == 409
            assert replay(client, receiver, sent, binding).status_code == 409
            assert replay(client, receiver, sent, {**binding, "call_id": str(uuid4())}).status_code == 409
            b_job = submit(api, b)["jobId"]
            assert api.run(run_job(store, egress)) is None
            assert model_call(db, b_job)["consumed_at"] is None
            assert [request[1] for request in upstream.requests] == [call_id]
            assert ledger(receiver) == (1, [(call_id, approval.attempt, None)])
            assert api.client.post(f"/v1/analyses/{a_job}/cancel", headers=a.headers()).status_code == 204

            busy_at = clock.booted_at + clock.interval
            clock.tick(busy_at)
            assert receiver.terminal(client, binding).status_code == 409
            assert reconcile(egress, receiver)["released"] == 0
            assert model_call(db, a_job)["released_at"] is None
            upstream.allow.set()
            upstream.running = 0
            first_idle = busy_at + clock.interval
            clock.tick(first_idle)
            assert receiver.terminal(client, binding).status_code == 409
            assert reconcile(egress, receiver)["released"] == 0
            assert model_call(db, a_job)["released_at"] is None
            clock.tick(first_idle + clock.interval)
            proof = receiver.terminal(client, binding)
            assert proof.status_code == 200
            assert proof.json()["body"]["outcome"] == "pool_drained"
            assert proof_time(proof.json()["body"]["observed_at"]) == first_idle + clock.interval
            assert model_call(db, a_job)["released_at"] is None
            assert reconcile(egress, receiver)["released"] == 1
            released = model_call(db, a_job)
            assert released["released_at"] is not None and released["receipt"] == proof.json()
            assert released["response"] is None and released["state"] == "COMPLETED"
            settled_ledger = ledger(receiver)
            assert settled_ledger == (1, [(call_id, approval.attempt, canonical(proof.json()))])
            repeated = reconcile(egress, receiver)
            assert (repeated["released"], repeated["generation"], repeated["fencing"]) == (0, 1, False)
            assert model_call(db, a_job)["released_at"] == released["released_at"]
            assert ledger(receiver) == settled_ledger

            assert api.run(run_job(store, egress))["id"] == b_job
            following = model_call(db, b_job)
            assert following["role"] == "classification" and following["generation"] == 1
            assert following["state"] == "COMPLETED" and following["released_at"] is not None
            assert following["response"] == {"structured": {"decision": "confirmed"}}
            assert [request[1] for request in upstream.requests] == [call_id, str(following["call_id"])]
            assert ledger(receiver)[1][0] == settled_ledger[1][0]


def test_real_receiver_clock_rewind_rejects_requests_until_catchup(
    receiver_chain, real_receiver_egress, registration, launch, activate, signers, database, monkeypatch,
):
    receiver, upstream, sock = receiver_chain
    with launch(phase_one_admission=False) as api, real_receiver_egress(receiver) as egress:
        config = runtime_config(receiver, registration)
        instance = receiver.new_receiver()
        clock = DrainClock(instance)
        with receiver.run(instance, listener=sock) as (client, _):
            clock.synchronize()
            assert api.run(activate(config, instance.registration(config)))
            job = submit(api, signers[0])["jobId"]
            approval = approve(api, job)
            current_time = model_egress.current_time
            broker_now = None

            async def broker_clock(db):
                return broker_now if broker_now is not None else await current_time(db)

            monkeypatch.setattr(model_egress, "current_time", broker_clock)
            now = datetime.now(UTC)
            future = now + 2 * model_egress.CLOCK_SKEW
            clock.now = future
            # 소비 자체에는 실제 DB 시간을 쓰고, 증거 검증 때의 시각만 고정합니다.
            assert send(egress, approval).status_code == 204
            broker_now = now
            held = model_call(database.admin, job)
            assert held["state"] == "UNCERTAIN" and held["released_at"] is None
            binding = model_egress._binding(held)
            response = receiver.terminal(client, binding)
            assert response.status_code == 200
            proof = response.json()
            assert proof_time(proof["body"]["observed_at"]) == future
            assert [(row["receiver"], row["reason"]) for row in reconcile(egress, receiver)["held"]] == [
                ("rejected", "PROOF_INVALID"),
            ]

            clock.now = now
            other, headers, body = receiver.call()
            result = client.post(PATH, content=body, headers=headers)
            assert result.status_code == 503
            assert receiver.terminal(client, binding).status_code == 503
            assert receiver.control(client, "fence", {"generation": 1}).status_code == 503
            assert ledger(receiver) == (1, [(binding["call_id"], approval.attempt, canonical(proof))])
            assert len(upstream.requests) == 1

            clock.now = future
            broker_now = future - model_egress.CLOCK_SKEW
            assert receiver.terminal(client, binding).json() == proof
            assert reconcile(egress, receiver)["released"] == 1
            released = model_call(database.admin, job)
            assert released["receipt"] == proof and released["released_at"] == broker_now
            assert reconcile(egress, receiver)["released"] == 0
            assert model_call(database.admin, job)["released_at"] == released["released_at"]
            result = client.post(PATH, content=body, headers=headers)
            assert result.status_code == 200
            assert [request[1] for request in upstream.requests] == [binding["call_id"], other["call_id"]]
