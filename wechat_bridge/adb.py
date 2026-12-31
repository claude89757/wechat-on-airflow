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
    args = [remote_path]
    if not remote_path.startswith("file://"):
        args.append(f"file://{remote_path}")
    for arg in args:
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
        if result.returncode == 0:
            LOGGER.info("mediastore scan_file accepted")
            return
    LOGGER.info("mediastore scan_file unavailable")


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
        "%T@ %p\\n",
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
