"""Bounded ADB helpers for the configured Android serial."""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

LOGGER = logging.getLogger(__name__)
_SAFE_MEDIA_FILENAME = re.compile(r"^[A-Za-z0-9._-]+$")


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


def touch_remote(device_name: str, remote_path: str, *, timeout: int = 12) -> bool:
    try:
        result = run_adb(
            device_name,
            "shell",
            "touch",
            remote_path,
            timeout=timeout,
            text=True,
        )
    except AdbError:
        LOGGER.info("remote media touch skipped")
        return False
    if result.returncode != 0:
        LOGGER.info("remote media touch returned code=%s", result.returncode)
        return False
    return True


def push(device_name: str, local_path: Path, remote_path: str, *, timeout: int = 60) -> str:
    result = run_adb(
        device_name,
        "push",
        str(local_path),
        remote_path,
        timeout=timeout,
        text=True,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip() if isinstance(result.stderr, str) else ""
        raise AdbError(stderr or f"failed to push {remote_path}")
    LOGGER.info("pushed WeChat media bytes=%s", local_path.stat().st_size)
    touch_remote(device_name, remote_path)
    return remote_path


def mkdir_p(device_name: str, remote_dir: str, *, timeout: int = 12) -> None:
    adb_ok(device_name, "shell", "mkdir", "-p", remote_dir, timeout=timeout)


def remove_remote(device_name: str, remote_path: str, *, timeout: int = 12) -> None:
    result = run_adb(
        device_name,
        "shell",
        "rm",
        "-f",
        remote_path,
        timeout=timeout,
        text=True,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip() if isinstance(result.stderr, str) else ""
        raise AdbError(stderr or f"failed to remove {remote_path}")


def _canonical_media_path(remote_path: str) -> str:
    stripped = remote_path.removeprefix("file://")
    if stripped.startswith("/sdcard/"):
        return "/storage/emulated/0/" + stripped[len("/sdcard/") :]
    return stripped


def media_scan(device_name: str, remote_path: str, *, timeout: int = 12) -> None:
    uri = remote_path if remote_path.startswith("file://") else f"file://{remote_path}"
    adb_ok(
        device_name,
        "shell",
        "am",
        "broadcast",
        "-a",
        "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
        "-d",
        uri,
        timeout=timeout,
    )
    _media_store_scan_file(device_name, remote_path, timeout=timeout)


def _media_store_scan_file(device_name: str, remote_path: str, *, timeout: int) -> None:
    canonical = _canonical_media_path(remote_path)
    raw_path = remote_path.removeprefix("file://")
    candidates: list[str] = []
    for item in (canonical, raw_path, f"file://{canonical}", f"file://{raw_path}"):
        if item and item not in candidates:
            candidates.append(item)
    for arg in candidates:
        try:
            result = run_adb(
                device_name,
                "shell",
                "content",
                "call",
                "--uri",
                "content://media",
                "--method",
                "scan_file",
                "--arg",
                arg,
                timeout=timeout,
                text=True,
            )
        except AdbError:
            LOGGER.info("mediastore scan_file skipped")
            continue
        stdout = result.stdout if isinstance(result.stdout, str) else ""
        if result.returncode == 0 and "value=null" not in stdout.lower():
            LOGGER.info("mediastore scan_file accepted")
            return
    LOGGER.info("mediastore scan_file unavailable")


def wait_for_mediastore_video(
    device_name: str,
    remote_path: str,
    *,
    timeout_seconds: float = 6.0,
    poll_interval: float = 0.5,
    sleeper: Callable[[float], None] = time.sleep,
) -> bool:
    filename = Path(remote_path.removeprefix("file://")).name
    if not _SAFE_MEDIA_FILENAME.fullmatch(filename):
        return False
    # adb shell joins argv with spaces and evaluates them in Android's
    # /system/bin/sh, which would strip the SQL quotes around the filename.
    query_command = shlex.join(
        [
            "content",
            "query",
            "--uri",
            "content://media/external/video/media",
            "--projection",
            "_id:duration:date_modified",
            "--where",
            f"_display_name='{filename}'",
        ]
    )
    deadline = time.monotonic() + max(timeout_seconds, 0.0)
    while True:
        try:
            result = run_adb(
                device_name,
                "shell",
                query_command,
                timeout=8,
                text=True,
            )
        except AdbError:
            LOGGER.info("mediastore video query skipped")
            return False
        stdout = result.stdout if isinstance(result.stdout, str) else ""
        if result.returncode != 0:
            LOGGER.info("mediastore video query unavailable code=%s", result.returncode)
            return False
        if "Row:" in stdout:
            LOGGER.info("mediastore video indexed name=%s", filename)
            return True
        if time.monotonic() >= deadline:
            LOGGER.info("mediastore video index wait timed out name=%s", filename)
            return False
        sleeper(poll_interval)


def pull(device_name: str, remote_path: str, local_path: Path, *, timeout: int = 60) -> Path:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    try:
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
    except Exception:
        try:
            local_path.unlink(missing_ok=True)
        except OSError:
            LOGGER.warning("partial adb pull cleanup failed path=%s", local_path.name)
        raise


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


def list_remote_files_with_mtime(
    device_name: str,
    remote_dir: str,
    *,
    timeout: int = 20,
) -> dict[str, float]:
    result = run_adb(
        device_name,
        "shell",
        "find",
        remote_dir,
        "-type",
        "f",
        "-printf",
        "%T@ %p\n",
        timeout=timeout,
        text=True,
    )
    found: dict[str, float] = {}
    if result.returncode == 0 and isinstance(result.stdout, str) and result.stdout.strip():
        for line in result.stdout.splitlines():
            stamp, _, path = line.strip().partition(" ")
            if not path:
                continue
            try:
                found[path] = float(stamp)
            except ValueError:
                found[path] = 0.0
        if found:
            return found
    for path in list_remote_files(device_name, remote_dir, timeout=timeout):
        found[path] = 0.0
    return found
