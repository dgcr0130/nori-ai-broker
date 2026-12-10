import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, contextmanager
from threading import Event
from time import monotonic

import pytest

from nori_ai_broker.registration import RegistrationRevision

from test_admission_sse import job_path, submit

pytestmark = pytest.mark.postgres


def assert_queue_full(response):
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    response.read()
    assert response.json() == {"error": "QUEUE_FULL"}


def test_admission_storm_from_a_keeps_b_admission(launch, registration_files, signers, monkeypatch):
    signer_a, signer_b = signers
    storm_size = 30
    limit = 2
    path, raw = registration_files
    # 저장 대기열을 넉넉히 두어 동시 상한에 의한 거절만 확인합니다.
    raw["queueLimit"] = storm_size + 1
    raw["systems"][signer_a.system]["queueLimit"] = storm_size
    path.write_text(json.dumps(raw), encoding="utf-8")
    registration = RegistrationRevision.from_file(path)

    with (
        launch(registration, admission_concurrency=limit) as broker,
        ThreadPoolExecutor(max_workers=storm_size + 1) as workers,
    ):
        held = 0
        slots_occupied = Event()
        release_admissions = asyncio.Event()
        admit_job = broker.app.state.jobs.admit_job

        async def hold_first_admissions(actor, *args):
            nonlocal held
            if actor.system_id == signer_a.system and held < limit:
                held += 1
                if held == limit:
                    slots_occupied.set()
                # DB 잠금 없이 접수 슬롯만 점유해야 B가 같은 DB에서 진행할 수 있습니다.
                await release_admissions.wait()
            return await admit_job(actor, *args)

        monkeypatch.setattr(broker.app.state.jobs, "admit_job", hold_first_admissions)

        def submit_b():
            started = monotonic()
            response = submit(broker, signer_b, "storm-b")
            return response, monotonic() - started

        try:
            occupying = [workers.submit(submit, broker, signer_a, f"storm-a-{i}") for i in range(limit)]
            assert slots_occupied.wait(timeout=5), "A의 접수 슬롯 두 개가 점유되지 않았습니다"
            excess = [
                workers.submit(submit, broker, signer_a, f"storm-a-{i}") for i in range(limit, storm_size)
            ]
            pending_b = workers.submit(submit_b)
            for pending in excess:
                assert_queue_full(pending.result())
            response_b, elapsed_b = pending_b.result()
            assert response_b.status_code == 202
            assert elapsed_b <= 3
        finally:
            broker.loop.call_soon_threadsafe(release_admissions.set)

        assert [pending.result().status_code for pending in occupying] == [202, 202]


@contextmanager
def open_events(broker, path, signer):
    with broker.client.stream("GET", path, headers=signer.headers()) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        yield response.iter_lines()


def test_stream_storm_from_a_is_capped_per_system(launch, signers, eventually):
    signer_a, signer_b = signers
    with launch(stream_limit=2) as broker:
        def create_job(signer, key):
            response = submit(broker, signer, key)
            assert response.status_code == 202
            return response.json()

        first_job = create_job(signer_a, "stream-a-first")
        second_job = create_job(signer_a, "stream-a-second")
        b_job = create_job(signer_b, "stream-b")
        first_path = job_path(first_job) + "/events"
        second_path = job_path(second_job) + "/events"
        b_path = job_path(b_job) + "/events"

        with open_events(broker, first_path, signer_a) as first:
            assert next(first) == ":connected"
            with open_events(broker, second_path, signer_a) as second:
                assert next(second) == ":connected"
                with broker.client.stream("GET", first_path, headers=signer_a.headers()) as excess:
                    assert_queue_full(excess)
                with open_events(broker, b_path, signer_b) as stream_b:
                    assert next(stream_b) == ":connected"

            # 클라이언트의 연결 종료가 서버의 취소 처리까지 도달한 뒤 슬롯을 다시 사용합니다.
            eventually(lambda: second_job["jobId"] not in broker.app.state.notifications.waiters)
            with open_events(broker, second_path, signer_a) as reopened:
                assert next(reopened) == ":connected"


async def hold_pool_connections(pool):
    async with AsyncExitStack() as connections:
        # 획득 도중 실패해도 이미 점유한 연결은 반환합니다.
        async with asyncio.timeout(6):
            for _ in range(12):
                await connections.enter_async_context(pool.connection())
        return connections.pop_all()


def test_pool_exhaustion_fails_fast_then_recovers(broker, signers):
    signer_b = signers[1]
    connections = broker.run(hold_pool_connections(broker.app.state.pool))
    try:
        started = monotonic()
        unavailable = submit(broker, signer_b, "pool-b")
        elapsed = monotonic() - started
        assert unavailable.status_code == 503
        assert unavailable.headers["retry-after"] == "1"
        assert elapsed <= 4
    finally:
        broker.run(connections.aclose())

    assert submit(broker, signer_b, "pool-b").status_code == 202
