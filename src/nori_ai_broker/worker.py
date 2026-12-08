import argparse
import asyncio
import logging
import os
import signal
from pathlib import Path
from tempfile import gettempdir
from time import time

from .db import DATABASE_ERRORS, database_ready, database_url, open_pool
from .jobs import JobStore

LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 1
PROBE_STALE_SECONDS = 15


async def run(health: Path) -> None:
    health.mkdir(parents=True, exist_ok=True)
    (health / "ready").unlink(missing_ok=True)
    pool = open_pool(database_url())
    jobs = JobStore(pool)
    stop = asyncio.Event()
    if os.name != "nt":
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await pool.open()
    try:
        while not stop.is_set():
            (health / "live").touch()
            try:
                if await database_ready(pool):
                    # 1단계에는 업무 실행기가 없으므로 저장소의 만료·예약 반환만 처리합니다.
                    await jobs.expire_jobs()
                    (health / "ready").touch()
                else:
                    (health / "ready").unlink(missing_ok=True)
            except DATABASE_ERRORS:
                (health / "ready").unlink(missing_ok=True)
                LOGGER.warning("워커의 Job 만료 확인에 실패했습니다")
            try:
                await asyncio.wait_for(stop.wait(), POLL_SECONDS)
            except TimeoutError:
                continue
    finally:
        (health / "ready").unlink(missing_ok=True)
        (health / "live").unlink(missing_ok=True)
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="브로커 Job 워커")
    parser.add_argument("--probe", choices=("live", "ready"), help="워커 상태 확인")
    args = parser.parse_args()
    health = Path(os.environ.get(
        "NORI_BROKER_WORKER_HEALTH_DIR", str(Path(gettempdir()) / "nori-ai-broker-worker")
    ))
    if args.probe:
        try:
            healthy = time() - (health / args.probe).stat().st_mtime < PROBE_STALE_SECONDS
        except FileNotFoundError:
            healthy = False
        raise SystemExit(0 if healthy else 1)
    asyncio.run(run(health), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
