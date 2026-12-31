"""Export inbound WeChat videos from the Huawei phone to the Pi through ADB."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

from wechat_bridge.adb import AdbError, list_remote_files, list_remote_files_with_mtime, pull

LOGGER = logging.getLogger(__name__)
VIDEO_SUFFIXES = (".mp4", ".mov", ".3gp", ".mkv")


class VideoAlreadyExportedError(AdbError):
    """Raised when a duplicate video save leaves the phone gallery unchanged."""


def is_video_path(path: str) -> bool:
    lowered = path.lower()
    return lowered.endswith(VIDEO_SUFFIXES)


def snapshot_videos(
    device_name: str,
    media_paths: tuple[str, ...],
    *,
    lister: Callable[[str, str], list[str]] = list_remote_files,
) -> set[str]:
    found: set[str] = set()
    for remote_dir in media_paths:
        try:
            for path in lister(device_name, remote_dir):
                if is_video_path(path):
                    found.add(path)
        except AdbError as exc:
            LOGGER.warning("video snapshot skipped path=%s error=%s", remote_dir, exc)
    LOGGER.info("video snapshot count=%s", len(found))
    return found


def snapshot_videos_with_mtime(
    device_name: str,
    media_paths: tuple[str, ...],
    *,
    lister: Callable[[str, str], dict[str, float]] | None = None,
) -> dict[str, float]:
    found: dict[str, float] = {}
    reader = lister or list_remote_files_with_mtime
    for remote_dir in media_paths:
        try:
            for path, mtime in reader(device_name, remote_dir).items():
                if is_video_path(path):
                    found[path] = float(mtime)
        except AdbError as exc:
            LOGGER.warning("video mtime snapshot skipped path=%s error=%s", remote_dir, exc)
    return found


def newest_new_video(
    before: set[str],
    after: set[str],
    *,
    mtimes: dict[str, float] | None = None,
    started_at: float | None = None,
) -> str | None:
    candidates = set(after - before)
    if mtimes and started_at is not None:
        for path, mtime in mtimes.items():
            if is_video_path(path) and mtime >= started_at:
                candidates.add(path)
    if not candidates:
        return None
    if mtimes:
        return max(candidates, key=lambda path: (mtimes.get(path, 0.0), path))
    added = sorted(candidates)
    return added[-1]


def wait_for_new_video(
    device_name: str,
    media_paths: tuple[str, ...],
    before: set[str],
    *,
    timeout_seconds: float,
    sleeper: Callable[[float], None] = time.sleep,
    lister: Callable[[str, str], list[str]] = list_remote_files,
    mtime_lister: Callable[[str, str], dict[str, float]] | None = None,
    started_at: float | None = None,
) -> str:
    deadline = time.monotonic() + timeout_seconds
    export_started = started_at if started_at is not None else time.time()
    collect_mtimes = mtime_lister is not None or lister is list_remote_files
    while True:
        current = snapshot_videos(device_name, media_paths, lister=lister)
        mtimes = (
            snapshot_videos_with_mtime(
                device_name,
                media_paths,
                lister=mtime_lister,
            )
            if collect_mtimes
            else {}
        )
        candidate = newest_new_video(
            before,
            current,
            mtimes=mtimes or None,
            started_at=export_started,
        )
        if candidate:
            LOGGER.info("found new WeChat video on device")
            return candidate
        if time.monotonic() >= deadline:
            raise AdbError("timed out waiting for exported WeChat video")
        sleeper(1.0)


def export_video(
    *,
    device_name: str,
    media_paths: tuple[str, ...],
    destination_dir: Path,
    event_id: str,
    timeout_seconds: float,
    save_video: Callable[[], None],
    sleeper: Callable[[float], None] = time.sleep,
    lister: Callable[[str, str], list[str]] = list_remote_files,
    puller: Callable[[str, str, Path], Path] = pull,
    mtime_lister: Callable[[str, str], dict[str, float]] | None = None,
    duplicate_probe: bool = False,
) -> Path:
    destination_dir.mkdir(parents=True, exist_ok=True)
    before = snapshot_videos(device_name, media_paths, lister=lister)
    started_at = time.time()
    LOGGER.info("saving inbound WeChat video event_id=%s", event_id[:12])
    save_video()
    try:
        remote = wait_for_new_video(
            device_name,
            media_paths,
            before,
            timeout_seconds=timeout_seconds,
            sleeper=sleeper,
            lister=lister,
            mtime_lister=mtime_lister,
            started_at=started_at,
        )
    except AdbError as exc:
        if duplicate_probe and "timed out waiting for exported WeChat video" in str(exc):
            raise VideoAlreadyExportedError(
                "video already present in phone gallery; snapshot unchanged"
            ) from exc
        raise
    suffix = Path(remote).suffix or ".mp4"
    local_path = destination_dir / f"{event_id}{suffix}"
    try:
        puller(device_name, remote, local_path)
        if local_path.stat().st_size <= 0:
            raise AdbError("exported WeChat video is empty")
    except Exception:
        try:
            local_path.unlink(missing_ok=True)
        except OSError:
            LOGGER.warning("partial exported video cleanup failed event_id=%s", event_id[:12])
        raise
    LOGGER.info(
        "exported WeChat video event_id=%s bytes=%s", event_id[:12], local_path.stat().st_size
    )
    return local_path
