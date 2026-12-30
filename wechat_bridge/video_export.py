"""Export inbound WeChat videos from the Huawei phone to the Pi through ADB."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

from wechat_bridge.adb import AdbError, list_remote_files, pull

LOGGER = logging.getLogger(__name__)
VIDEO_SUFFIXES = (".mp4", ".mov", ".3gp", ".mkv")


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


def newest_new_video(before: set[str], after: set[str]) -> str | None:
    added = sorted(after - before)
    if not added:
        return None
    return added[-1]


def wait_for_new_video(
    device_name: str,
    media_paths: tuple[str, ...],
    before: set[str],
    *,
    timeout_seconds: float,
    sleeper: Callable[[float], None] = time.sleep,
    lister: Callable[[str, str], list[str]] = list_remote_files,
) -> str:
    deadline = time.monotonic() + timeout_seconds
    while True:
        current = snapshot_videos(device_name, media_paths, lister=lister)
        candidate = newest_new_video(before, current)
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
) -> Path:
    destination_dir.mkdir(parents=True, exist_ok=True)
    before = snapshot_videos(device_name, media_paths, lister=lister)
    LOGGER.info("saving inbound WeChat video event_id=%s", event_id[:12])
    save_video()
    remote = wait_for_new_video(
        device_name,
        media_paths,
        before,
        timeout_seconds=timeout_seconds,
        sleeper=sleeper,
        lister=lister,
    )
    suffix = Path(remote).suffix or ".mp4"
    local_path = destination_dir / f"{event_id}{suffix}"
    puller(device_name, remote, local_path)
    if local_path.stat().st_size <= 0:
        raise AdbError("exported WeChat video is empty")
    LOGGER.info(
        "exported WeChat video event_id=%s bytes=%s", event_id[:12], local_path.stat().st_size
    )
    return local_path
