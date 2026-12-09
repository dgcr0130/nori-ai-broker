import argparse
import os
from pathlib import Path
from tempfile import gettempdir
from time import time


PROBE_STALE_SECONDS = 15


def health_directory() -> Path:
    return Path(os.getenv("NORI_BROKER_WORKER_HEALTH_DIR", str(Path(gettempdir()) / "nori-ai-broker-worker")))


def probe_healthy(health: Path, marker: str) -> bool:
    try:
        return time() - (health / marker).stat().st_mtime < PROBE_STALE_SECONDS
    except FileNotFoundError:
        return False


def main() -> None:
    # 상태 파일을 확인하는 probe는 워커의 DB·모델 모듈 전체를 불러오지 않습니다.
    parser = argparse.ArgumentParser(description="브로커 워커 상태 확인")
    parser.add_argument("marker", choices=("live", "ready"))
    args = parser.parse_args()
    raise SystemExit(0 if probe_healthy(health_directory(), args.marker) else 1)


if __name__ == "__main__":
    main()
