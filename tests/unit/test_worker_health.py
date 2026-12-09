import os
import subprocess
import sys
from time import time

from nori_ai_broker.worker_health import PROBE_STALE_SECONDS, probe_healthy


def test_worker_probe_rejects_absent_and_stale_markers(tmp_path):
    marker = tmp_path / "ready"
    assert not probe_healthy(tmp_path, "ready")
    marker.touch()
    assert probe_healthy(tmp_path, "ready")
    age = time() - PROBE_STALE_SECONDS - 1
    os.utime(marker, (age, age))
    assert not probe_healthy(tmp_path, "ready")


def test_worker_probe_command_uses_configured_health_directory(tmp_path):
    (tmp_path / "ready").touch()
    env = dict(os.environ, NORI_BROKER_WORKER_HEALTH_DIR=str(tmp_path))
    command = [sys.executable, "-m", "nori_ai_broker.worker_health"]
    assert subprocess.run([*command, "ready"], env=env).returncode == 0
    assert subprocess.run([*command, "live"], env=env).returncode == 1
