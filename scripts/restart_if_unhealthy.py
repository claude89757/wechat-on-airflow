#!/usr/bin/env python3
"""Terminate a wedged Airflow process after repeated local health failures.

Docker's unless-stopped policy restarts a container only after its main process
exits. A single uvicorn worker or triggerer can stay alive while no longer
serving, and the healthcheck then remains unhealthy until someone intervenes.

The failure counter lives under ``/tmp`` on the container writable layer, so it
survives Docker restarting the *same* container. Clear it when deciding to kill
PID 1; otherwise the first failed probe during the next start_period would
immediately kill again and crash-loop the service.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

FAILURE_LIMIT = 5
CHECK_TIMEOUT_SECONDS = 8
RECYCLE_COOLDOWN_SECONDS = 180


def failure_action(previous: int, healthy: bool, limit: int = FAILURE_LIMIT) -> tuple[int, str]:
    if healthy:
        return 0, "ok"
    count = previous + 1
    if count >= limit:
        return count, "restart"
    return count, "wait"


def read_count(path: Path) -> int:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return 0
    if not raw.isdigit():
        return 0
    return int(raw)


def cooldown_active(path: Path, cooldown_seconds: int, now: float) -> bool:
    if cooldown_seconds <= 0:
        return False
    try:
        previous = float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return (now - previous) < cooldown_seconds


def _parse_proc_memory_kb(status_text: str) -> int:
    rss_kb = 0
    swap_kb = 0
    for line in status_text.splitlines():
        if line.startswith(("VmRSS:", "VmSwap:")):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                value = int(parts[1])
                if line.startswith("VmRSS:"):
                    rss_kb = value
                else:
                    swap_kb = value
    return rss_kb + swap_kb


def find_worker_memory_kb(proc_root: Path, self_pid: int | None = None) -> list[tuple[int, int]]:
    """Return ``(pid, rss_plus_swap_kb)`` for uvicorn spawn worker processes."""
    workers: list[tuple[int, int]] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return workers
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if self_pid is not None and pid == self_pid:
            continue
        try:
            cmdline = (
                (entry / "cmdline")
                .read_bytes()
                .replace(b"\x00", b" ")
                .decode("utf-8", errors="ignore")
            )
        except OSError:
            continue
        if "multiprocessing.spawn" not in cmdline or "spawn_main" not in cmdline:
            continue
        try:
            status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        workers.append((pid, _parse_proc_memory_kb(status_text)))
    return workers


def select_worker_to_recycle(workers: list[tuple[int, int]], max_memory_mb: int) -> int | None:
    """Return the highest-memory worker PID if it exceeds ``max_memory_mb`` and >=2 workers exist."""
    if max_memory_mb <= 0 or len(workers) < 2:
        return None
    threshold_kb = max_memory_mb * 1024
    pid, memory_kb = max(workers, key=lambda item: item[1])
    if memory_kb >= threshold_kb:
        return pid
    return None


def command_succeeded(command: list[str]) -> bool:
    try:
        completed = subprocess.run(
            command,
            timeout=CHECK_TIMEOUT_SECONDS,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--limit", type=int, default=FAILURE_LIMIT)
    parser.add_argument("--state-dir", default="/tmp")
    parser.add_argument("--pid", type=int, default=1)
    parser.add_argument("--max-worker-memory-mb", type=int, default=0)
    parser.add_argument("--recycle-cooldown-seconds", type=int, default=RECYCLE_COOLDOWN_SECONDS)
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    safe_name = args.name.replace("-", "")
    if not command or args.limit < 1 or not safe_name.isalnum():
        return 2

    state_path = Path(args.state_dir) / f"airflow-unhealthy-{args.name}"
    count, action = failure_action(
        read_count(state_path),
        command_succeeded(command),
        args.limit,
    )
    if action == "ok":
        state_path.unlink(missing_ok=True)
        if args.max_worker_memory_mb > 0:
            recycle_path = Path(args.state_dir) / f"airflow-recycle-{args.name}"
            now = time.time()
            if not cooldown_active(recycle_path, args.recycle_cooldown_seconds, now):
                workers = find_worker_memory_kb(Path(args.proc_root), self_pid=os.getpid())
                worker_pid = select_worker_to_recycle(workers, args.max_worker_memory_mb)
                if worker_pid is not None:
                    try:
                        os.kill(worker_pid, signal.SIGTERM)
                        recycle_path.write_text(f"{now:.3f}\n", encoding="utf-8")
                    except OSError:
                        pass
        return 0
    if action == "restart":
        # Drop the persisted streak before SIGTERM so the replacement process
        # gets a fresh FAILURE_LIMIT window (Docker keeps /tmp across restart).
        state_path.unlink(missing_ok=True)
        try:
            os.kill(args.pid, signal.SIGTERM)
        except OSError:
            return 1
        return 1
    state_path.write_text(f"{count}\n", encoding="utf-8")
    return 1


if __name__ == "__main__":
    sys.exit(main())
