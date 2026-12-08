from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "restart_if_unhealthy.py"

sys.path.insert(0, str(ROOT / "scripts"))

import restart_if_unhealthy as restart  # noqa: E402


def _write_proc(proc_root: Path, pid: int, cmdline: bytes, rss_kb: int, swap_kb: int = 0) -> None:
    entry = proc_root / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(cmdline)
    (entry / "status").write_text(
        f"Name:\tpython3.12\nVmRSS:\t{rss_kb} kB\nVmSwap:\t{swap_kb} kB\n"
    )


def test_one_failure_waits_and_the_fifth_restarts():
    assert restart.failure_action(0, healthy=False) == (1, "wait")
    assert restart.failure_action(3, healthy=False) == (4, "wait")
    assert restart.failure_action(4, healthy=False) == (5, "restart")


def test_success_resets_the_failure_count():
    assert restart.failure_action(4, healthy=True) == (0, "ok")


def test_script_stops_only_the_requested_process(tmp_path: Path):
    target = subprocess.Popen(["sleep", "30"])
    state = tmp_path / "airflow-unhealthy-api-server"
    try:
        first = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--name",
                "api-server",
                "--state-dir",
                str(tmp_path),
                "--pid",
                str(target.pid),
                "--limit",
                "2",
                "--",
                "false",
            ],
            check=False,
        )
        assert first.returncode == 1
        assert target.poll() is None
        assert state.read_text(encoding="utf-8") == "1\n"

        second = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--name",
                "api-server",
                "--state-dir",
                str(tmp_path),
                "--pid",
                str(target.pid),
                "--limit",
                "2",
                "--",
                "false",
            ],
            check=False,
        )
        assert second.returncode == 1
        assert target.wait(timeout=5) != 0
        # Restart clears the streak so Docker's same-container /tmp reuse cannot
        # immediately re-kill during the next start_period.
        assert not state.exists()
    finally:
        if target.poll() is None:
            target.kill()
            target.wait(timeout=5)


def test_restart_clears_persisted_count_so_replacement_gets_fresh_window(tmp_path: Path):
    """Simulate Docker keeping /tmp after unless-stopped replaces PID 1."""
    state = tmp_path / "airflow-unhealthy-api-server"
    state.write_text("5\n", encoding="utf-8")
    first_target = subprocess.Popen(["sleep", "30"])
    try:
        kill = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--name",
                "api-server",
                "--state-dir",
                str(tmp_path),
                "--pid",
                str(first_target.pid),
                "--limit",
                "5",
                "--",
                "false",
            ],
            check=False,
        )
        assert kill.returncode == 1
        assert first_target.wait(timeout=5) != 0
        assert not state.exists()
    finally:
        if first_target.poll() is None:
            first_target.kill()
            first_target.wait(timeout=5)

    replacement = subprocess.Popen(["sleep", "30"])
    try:
        boot_probe = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--name",
                "api-server",
                "--state-dir",
                str(tmp_path),
                "--pid",
                str(replacement.pid),
                "--limit",
                "5",
                "--",
                "false",
            ],
            check=False,
        )
        assert boot_probe.returncode == 1
        assert replacement.poll() is None
        assert state.read_text(encoding="utf-8") == "1\n"
    finally:
        if replacement.poll() is None:
            replacement.kill()
            replacement.wait(timeout=5)


def test_compose_restarts_wedged_api_and_triggerer_processes():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "command: api-server --workers 2 --proxy-headers" in compose
    assert compose.count("restart_if_unhealthy.py") == 2
    assert "--max-worker-memory-mb 768 --name api-server -- curl --fail --max-time 8" in compose
    assert "--name triggerer -- airflow jobs check --job-type TriggererJob" in compose
    assert 'AIRFLOW__CELERY__WORKER_CONCURRENCY: "10"' in compose
    assert "mem_limit: 2g" in compose
    assert "mem_limit: 2560m" in compose


def test_find_worker_memory_kb_matches_only_uvicorn_spawn_workers(tmp_path: Path):
    spawn_cmd = (
        b"/usr/python/bin/python3.12\x00-c\x00"
        b"from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=9, pipe_handle=18)\x00"
        b"--multiprocessing-fork\x00"
    )
    tracker_cmd = (
        b"/usr/python/bin/python3.12\x00-c\x00from multiprocessing.resource_tracker import main\x00"
    )
    master_cmd = b"airflow api_server -- host:0.0.0.0 port:8080\x00"
    _write_proc(tmp_path, 100, master_cmd, rss_kb=200_000, swap_kb=100_000)
    _write_proc(tmp_path, 101, tracker_cmd, rss_kb=5_000, swap_kb=0)
    _write_proc(tmp_path, 201, spawn_cmd, rss_kb=500_000, swap_kb=50_000)
    _write_proc(tmp_path, 202, spawn_cmd, rss_kb=900_000, swap_kb=100_000)

    workers = sorted(restart.find_worker_memory_kb(tmp_path, self_pid=202))
    assert workers == [(201, 550_000)]

    all_workers = sorted(restart.find_worker_memory_kb(tmp_path))
    assert all_workers == [(201, 550_000), (202, 1_000_000)]


def test_select_worker_to_recycle_requires_at_least_two_workers():
    assert restart.select_worker_to_recycle([(202, 1_000_000)], max_memory_mb=768) is None
    assert (
        restart.select_worker_to_recycle([(201, 400_000), (202, 500_000)], max_memory_mb=768)
        is None
    )
    assert (
        restart.select_worker_to_recycle([(201, 800_000), (202, 1_000_000)], max_memory_mb=768)
        == 202
    )


def test_cooldown_active_respects_timestamp(tmp_path: Path):
    recycle_file = tmp_path / "airflow-recycle-api-server"
    now = time.time()
    assert restart.cooldown_active(recycle_file, 180, now) is False
    recycle_file.write_text(f"{now - 60:.3f}\n", encoding="utf-8")
    assert restart.cooldown_active(recycle_file, 180, now) is True
    recycle_file.write_text(f"{now - 200:.3f}\n", encoding="utf-8")
    assert restart.cooldown_active(recycle_file, 180, now) is False
