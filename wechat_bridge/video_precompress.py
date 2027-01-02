"""Lightweight inbound video pre-compression before the background upload.

The background upload thread may shrink large inbound WeChat videos with
``ffmpeg`` before handing them to the media transfer backend. Every failure
mode (disabled, below threshold, missing binary, low disk space, timeout,
non-zero exit, empty output, insufficient size gain) transparently falls back
to the original file so the upload itself never fails because of compression.
Temporary compressed files live in ``<media_dir>/precompress`` and are removed
right after the upload attempt; leftovers from a crash are removed by
``cleanup_stale_precompress_files``.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger(__name__)

PRECOMPRESS_DIRNAME = "precompress"
PRECOMPRESS_SUFFIX = ".precompress.mp4"
PRECOMPRESS_PARTIAL_SUFFIX = ".precompress.part.mp4"
DEFAULT_MIN_BYTES = 5 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 180.0
DEFAULT_MIN_FREE_BYTES = 512 * 1024 * 1024
MIN_SIZE_RATIO = 0.90
NICE_LEVEL = 10

_SAFE_STEM = re.compile(r"[^A-Za-z0-9_.-]+")

WhichFunc = Callable[[str], str | None]
RunnerFunc = Callable[..., "subprocess.CompletedProcess[bytes]"]
DiskUsageFunc = Callable[[Path], "shutil._ntuple_diskusage"]


@dataclass(frozen=True)
class PrecompressConfig:
    enabled: bool = True
    min_bytes: int = DEFAULT_MIN_BYTES
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES
    min_size_ratio: float = MIN_SIZE_RATIO


@dataclass
class PreparedUpload:
    """Result of the pre-compression decision for one upload attempt."""

    upload_path: Path
    source_path: Path
    original_bytes: int
    upload_bytes: int
    compressed: bool
    reason: str
    duration_ms: int
    temp_path: Path | None = None
    release: Callable[[Path], None] | None = None
    _cleaned: bool = False

    @property
    def ratio(self) -> float:
        if self.original_bytes <= 0:
            return 1.0
        return self.upload_bytes / self.original_bytes

    def cleanup(self) -> None:
        """Delete the temporary compressed file (idempotent)."""
        if self._cleaned:
            return
        self._cleaned = True
        temp = self.temp_path
        if temp is None:
            return
        for candidate in (temp, _partial_path(temp)):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("video precompress temp cleanup failed name=%s", candidate.name)
        if self.release is not None:
            self.release(temp)


def _partial_path(temp_path: Path) -> Path:
    name = temp_path.name
    if name.endswith(PRECOMPRESS_SUFFIX):
        stem = name[: -len(PRECOMPRESS_SUFFIX)]
    else:
        stem = temp_path.stem
    return temp_path.with_name(f"${stem}{PRECOMPRESS_PARTIAL_SUFFIX}")


def precompress_dir(media_dir: Path) -> Path:
    return Path(media_dir) / PRECOMPRESS_DIRNAME


def build_ffmpeg_command(
    ffmpeg: str,
    source: Path,
    destination: Path,
    *,
    nice: str | None = None,
) -> list[str]:
    command: list[str] = []
    if nice:
        command.extend([nice, "-n", str(NICE_LEVEL)])
    command.extend(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:"
            "force_divisible_by=2",
            "-r",
            "30",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "28",
            "-threads",
            "2",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-f",
            "mp4",
            str(destination),
        ]
    )
    return command


def _log_decision(prepared: PreparedUpload, *, event_id: str) -> None:
    LOGGER.info(
        "video precompress event_id=%s compressed=%s reason=%s original_bytes=%s "
        "upload_bytes=%s ratio=%.3f duration_ms=%s",
        event_id[:12],
        prepared.compressed,
        prepared.reason,
        prepared.original_bytes,
        prepared.upload_bytes,
        prepared.ratio,
        prepared.duration_ms,
    )


class VideoPrecompressor:
    """Decides and performs inbound pre-compression for one upload at a time."""

    def __init__(
        self,
        media_dir: Path,
        config: PrecompressConfig | None = None,
        *,
        which: WhichFunc = shutil.which,
        runner: RunnerFunc = subprocess.run,
        disk_usage: DiskUsageFunc = shutil.disk_usage,
    ):
        self.media_dir = Path(media_dir)
        self.config = config or PrecompressConfig()
        self._which = which
        self._runner = runner
        self._disk_usage = disk_usage
        self._active: set[Path] = set()
        self._active_lock = threading.Lock()

    @property
    def temp_dir(self) -> Path:
        return precompress_dir(self.media_dir)

    def active_paths(self) -> set[Path]:
        with self._active_lock:
            return set(self._active)

    def _activate(self, path: Path) -> None:
        with self._active_lock:
            self._active.add(_resolve(path))
            self._active.add(_resolve(_partial_path(path)))

    def _release(self, path: Path) -> None:
        with self._active_lock:
            self._active.discard(_resolve(path))
            self._active.discard(_resolve(_partial_path(path)))

    def cleanup_stale(self) -> list[Path]:
        return cleanup_stale_precompress_files(self.media_dir, protected_paths=self.active_paths())

    def prepare(self, source: Path, *, event_id: str = "") -> PreparedUpload:
        source = Path(source)
        started = time.monotonic()
        try:
            original_bytes = source.stat().st_size
        except OSError:
            original_bytes = 0

        def original(reason: str, *, temp: Path | None = None) -> PreparedUpload:
            if temp is not None:
                _unlink_quietly(temp)
                _unlink_quietly(_partial_path(temp))
                self._release(temp)
            prepared = PreparedUpload(
                upload_path=source,
                source_path=source,
                original_bytes=original_bytes,
                upload_bytes=original_bytes,
                compressed=False,
                reason=reason,
                duration_ms=_elapsed_ms(started),
            )
            _log_decision(prepared, event_id=event_id)
            return prepared

        config = self.config
        if not config.enabled:
            return original("disabled")
        if original_bytes <= 0:
            return original("source_missing_or_empty")
        if original_bytes < max(config.min_bytes, 0):
            return original("below_min_bytes")

        ffmpeg = self._which("ffmpeg")
        if not ffmpeg:
            return original("ffmpeg_unavailable")

        try:
            self.temp_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return original("temp_dir_unavailable")

        try:
            free_bytes = self._disk_usage(self.temp_dir).free
        except OSError:
            return original("disk_usage_unavailable")
        required_free = max(int(config.min_free_bytes), original_bytes * 2)
        if free_bytes < required_free:
            LOGGER.warning(
                "video precompress skipped: low disk space event_id=%s free_bytes=%s "
                "required_free_bytes=%s",
                event_id[:12],
                free_bytes,
                required_free,
            )
            return original("disk_space_low")

        stem = _SAFE_STEM.sub("_", event_id or source.stem) or "video"
        temp = self.temp_dir / f"${stem}{PRECOMPRESS_SUFFIX}"
        partial = _partial_path(temp)
        self._activate(temp)
        _unlink_quietly(temp)
        _unlink_quietly(partial)

        command = build_ffmpeg_command(ffmpeg, source, partial, nice=self._which("nice"))
        try:
            completed = self._runner(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=max(float(config.timeout_seconds), 1.0),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return original("ffmpeg_timeout", temp=temp)
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.warning("video precompress ffmpeg failed error=%s", type(exc).__name__)
            return original("ffmpeg_error", temp=temp)
        except Exception as exc:  # never let compression break the upload
            LOGGER.warning("video precompress unexpected error=%s", type(exc).__name__)
            return original("ffmpeg_error", temp=temp)

        if getattr(completed, "returncode", 1) != 0:
            stderr = getattr(completed, "stderr", b"") or b""
            stderr_text = (
                stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr)
            )
            LOGGER.warning(
                "video precompress ffmpeg exit=%s detail=%s",
                getattr(completed, "returncode", None),
                stderr_text.strip()[-300:],
            )
            return original("ffmpeg_failed", temp=temp)

        try:
            compressed_bytes = partial.stat().st_size if partial.is_file() else 0
        except OSError:
            compressed_bytes = 0
        if compressed_bytes <= 0:
            return original("output_missing_or_empty", temp=temp)
        if compressed_bytes >= original_bytes * config.min_size_ratio:
            _unlink_quietly(partial)
            return original("insufficient_size_gain", temp=temp)
        try:
            os.replace(partial, temp)
        except OSError:
            return original("output_rename_failed", temp=temp)

        prepared = PreparedUpload(
            upload_path=temp,
            source_path=source,
            original_bytes=original_bytes,
            upload_bytes=compressed_bytes,
            compressed=True,
            reason="compressed",
            duration_ms=_elapsed_ms(started),
            temp_path=temp,
            release=self._release,
        )
        _log_decision(prepared, event_id=event_id)
        return prepared


def cleanup_stale_precompress_files(
    media_dir: Path,
    *,
    protected_paths: Iterable[Path] = (),
) -> list[Path]:
    """Remove pre-compression temp files that no in-flight upload owns."""
    protected = {_resolve(Path(path)) for path in protected_paths}
    directory = precompress_dir(Path(media_dir))
    candidates: list[Path] = []
    if directory.is_dir():
        candidates.extend(path for path in directory.iterdir() if path.is_file())
    root = Path(media_dir)
    if root.is_dir():
        candidates.extend(
            path
            for path in root.iterdir()
            if path.is_file()
            and (
                path.name.endswith(PRECOMPRESS_SUFFIX)
                or path.name.endswith(PRECOMPRESS_PARTIAL_SUFFIX)
            )
        )
    deleted: list[Path] = []
    for path in candidates:
        if _resolve(path) in protected:
            continue
        try:
            path.unlink()
        except OSError:
            LOGGER.warning("stale precompress cleanup failed name=%s", path.name)
            continue
        deleted.append(path)
    if deleted:
        LOGGER.info("stale precompress cleanup deleted=%s", len(deleted))
    return deleted


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        LOGGER.warning("video precompress temp cleanup failed name=%s", path.name)


def _elapsed_ms(started: float) -> int:
    return max(int((time.monotonic() - started) * 1000), 0)
