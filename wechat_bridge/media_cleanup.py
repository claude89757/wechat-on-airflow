"""TTL and size-cap cleanup for the WeChat bridge media cache."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

LOGGER = logging.getLogger(__name__)
PROTECTED_MEDIA_STATUSES = ("pending_upload", "pending_export")


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def protected_media_paths(raw_paths: list[str]) -> set[Path]:
    protected: set[Path] = set()
    for raw in raw_paths:
        candidate = Path(raw)
        if not candidate.is_absolute():
            continue
        protected.add(_resolved(candidate))
    return protected


def _iter_media_files(media_dir: Path) -> list[Path]:
    if not media_dir.is_dir():
        return []
    files: list[Path] = []
    for path in media_dir.rglob("*"):
        if path.is_file():
            files.append(path)
    return files


def cleanup_media_directory(
    media_dir: Path,
    *,
    protected_paths: set[Path],
    ttl_hours: int,
    max_mb: int,
    now: datetime | None = None,
) -> list[Path]:
    media_root = _resolved(media_dir)
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(hours=max(ttl_hours, 1))
    max_bytes = max(max_mb, 1) * 1024 * 1024
    deleted: list[Path] = []

    def is_protected(path: Path) -> bool:
        return _resolved(path) in protected_paths

    remaining: list[tuple[float, int, Path]] = []
    for path in _iter_media_files(media_root):
        try:
            stat = path.stat()
        except OSError:
            continue
        mtime = datetime.fromtimestamp(stat.st_mtime, UTC)
        if mtime < cutoff and not is_protected(path):
            try:
                path.unlink()
            except OSError:
                LOGGER.warning("media TTL cleanup failed path=%s", path.name)
                remaining.append((stat.st_mtime, stat.st_size, path))
                continue
            deleted.append(path)
            continue
        remaining.append((stat.st_mtime, stat.st_size, path))

    total = sum(size for _mtime, size, _path in remaining)
    if total <= max_bytes:
        if deleted:
            LOGGER.info("media cleanup deleted=%s remaining_bytes=%s", len(deleted), total)
        return deleted

    remaining.sort(key=lambda item: item[0])
    for _mtime, size, path in remaining:
        if total <= max_bytes:
            break
        if is_protected(path):
            continue
        try:
            path.unlink()
        except OSError:
            LOGGER.warning("media size cleanup failed path=%s", path.name)
            continue
        deleted.append(path)
        total -= size
    LOGGER.info("media cleanup deleted=%s remaining_bytes=%s", len(deleted), total)
    return deleted
