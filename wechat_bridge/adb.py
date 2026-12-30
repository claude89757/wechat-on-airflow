"""Bounded ADB helpers for the configured Android serial."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

LOGGER = logging.getLogger(__name__)


class AdbError(RuntimeError):
    pass


def run_adb(
    device_name: str,
    *arguments: str,
    timeout: int = 12,
    text: bool = True,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    command = ["adb", "-s", device_name, *arguments]
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=text,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AdbError(f"adb {' '.join(arguments[:2])} failed: {type(exc).__name__}") from exc


def adb_ok(device_name: str, *arguments: str, timeout: int = 12) -> str:
    result = run_adb(device_name, *arguments, timeout=timeout, text=True)
    assert isinstance(result.stdout, str)
    if result.returncode != 0:
        stderr = result.stderr.strip() if isinstance(result.stderr, str) else ""
        raise AdbError(stderr or f"adb exited {result.returncode}")
    return result.stdout


def pull(device_name: str, remote_path: str, local_path: Path, *, timeout: int = 60) -> Path:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    result = run_adb(
        device_name,
        "pull",
        remote_path,
        str(local_path),
        timeout=timeout,
        text=True,
    )
    if result.returncode != 0 or not local_path.is_file():
        stderr = result.stderr.strip() if isinstance(result.stderr, str) else ""
        raise AdbError(stderr or f"failed to pull {remote_path}")
    LOGGER.info("pulled WeChat media bytes=%s", local_path.stat().st_size)
    return local_path


def list_remote_files(device_name: str, remote_dir: str, *, timeout: int = 20) -> list[str]:
    result = run_adb(
        device_name,
        "shell",
        "find",
        remote_dir,
        "-type",
        "f",
        timeout=timeout,
        text=True,
    )
    if result.returncode != 0 or not isinstance(result.stdout, str):
        return []
    files = []
    for line in result.stdout.splitlines():
        path = line.strip()
        if path:
            files.append(path)
    return files
