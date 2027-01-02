"""Media transfer storage abstraction for inbound/outbound bridge videos.

``MediaTransferBackend`` describes the minimal contract a storage backend must
provide (upload a local video, download a remote video). ``GoogleDriveMediaTransfer``
adapts the existing ``DriveClient`` (or any duck-typed test double exposing
``upload``/``download``) without changing its behaviour. ``MediaTransferRouter``
tries a primary backend and falls back to secondary backends when the primary
is unconfigured or fails, which lets a future Cloudflare R2 backend be plugged
in as primary while Google Drive stays the safety net.

The backend is selected with ``WECHAT_BRIDGE_MEDIA_STORAGE_BACKEND`` (default
``drive``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from wechat_bridge.drive import DriveClient, DriveDownloadError, DriveUploadError, upload_with_retry

LOGGER = logging.getLogger(__name__)

BACKEND_DRIVE = "drive"
BACKEND_R2 = "r2"
DEFAULT_BACKEND = BACKEND_DRIVE


@dataclass(frozen=True)
class UploadedMedia:
    """Backend-neutral description of an uploaded video."""

    file_id: str
    web_view_link: str
    storage_backend: str = BACKEND_DRIVE
    object_key: str = ""
    download_url: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)

    def as_drive_result(self) -> dict[str, str]:
        """Return the legacy ``{"file_id", "web_view_link"}`` mapping."""
        return {"file_id": self.file_id, "web_view_link": self.web_view_link}


@runtime_checkable
class MediaTransferBackend(Protocol):
    name: str

    def is_configured(self) -> bool: ...

    def upload_video(
        self,
        local_path: Path,
        *,
        remote_name: str | None = None,
        session_uri: str | None = None,
        on_session_uri: Callable[[str | None], None] | None = None,
    ) -> UploadedMedia: ...

    def download_video(self, file_id: str, destination: Path, *, max_bytes: int) -> Path: ...


class GoogleDriveMediaTransfer:
    """Adapter exposing an existing Drive client through ``MediaTransferBackend``."""

    name = BACKEND_DRIVE

    def __init__(self, client: Any | None):
        self.client = client

    def is_configured(self) -> bool:
        return self.client is not None

    @staticmethod
    def _session_kwargs(
        client: Any,
        session_uri: str | None,
        on_session_uri: Callable[[str | None], None] | None,
    ) -> dict[str, Any]:
        # Mirror upload_with_retry: only pass resumable-session kwargs to real
        # DriveClient instances or when a session is actually in play, so simple
        # test doubles with a narrow upload() signature keep working.
        if isinstance(client, DriveClient) or session_uri is not None or on_session_uri is not None:
            return {
                "session_uri": session_uri,
                "on_session_uri": on_session_uri,
            }
        return {}

    def upload_video(
        self,
        local_path: Path,
        *,
        remote_name: str | None = None,
        session_uri: str | None = None,
        on_session_uri: Callable[[str | None], None] | None = None,
    ) -> UploadedMedia:
        if self.client is None:
            raise DriveUploadError("drive_not_configured", retryable=True)
        kwargs: dict[str, Any] = {}
        if remote_name:
            kwargs["remote_name"] = remote_name
        kwargs.update(self._session_kwargs(self.client, session_uri, on_session_uri))
        result = self.client.upload(Path(local_path), **kwargs)
        return _coerce_uploaded(result, backend=self.name)

    def upload_video_with_retry(
        self,
        local_path: Path,
        *,
        attempts: int,
        remote_name: str | None = None,
        session_uri: str | None = None,
        on_session_uri: Callable[[str | None], None] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> UploadedMedia:
        if self.client is None:
            raise DriveUploadError("drive_not_configured", retryable=True)
        result = upload_with_retry(
            self.client,
            Path(local_path),
            attempts=attempts,
            sleeper=sleeper,
            remote_name=remote_name,
            session_uri=session_uri,
            on_session_uri=on_session_uri,
        )
        return _coerce_uploaded(result, backend=self.name)

    def download_video(self, file_id: str, destination: Path, *, max_bytes: int) -> Path:
        if self.client is None:
            raise DriveDownloadError("drive_not_configured", retryable=False)
        return self.client.download(file_id, Path(destination), max_bytes=max_bytes)


def _coerce_uploaded(result: Any, *, backend: str) -> UploadedMedia:
    if isinstance(result, UploadedMedia):
        return result
    if not isinstance(result, Mapping):
        raise DriveUploadError("drive_upload_result_invalid", retryable=True)
    file_id = str(result.get("file_id") or "")
    link = str(result.get("web_view_link") or "")
    return UploadedMedia(
        file_id=file_id,
        web_view_link=link,
        storage_backend=backend,
        object_key=str(result.get("object_key") or file_id),
        download_url=str(result.get("download_url") or ""),
    )


def _upload_with_optional_retry(
    backend: Any,
    local_path: Path,
    *,
    attempts: int,
    remote_name: str | None,
    session_uri: str | None,
    on_session_uri: Callable[[str | None], None] | None,
) -> UploadedMedia:
    retrying = getattr(backend, "upload_video_with_retry", None)
    if callable(retrying):
        return retrying(
            local_path,
            attempts=attempts,
            remote_name=remote_name,
            session_uri=session_uri,
            on_session_uri=on_session_uri,
        )
    return backend.upload_video(
        local_path,
        remote_name=remote_name,
        session_uri=session_uri,
        on_session_uri=on_session_uri,
    )


class MediaTransferRouter:
    """Primary backend with ordered fallbacks (e.g. future R2 -> Google Drive)."""

    def __init__(
        self,
        primary: MediaTransferBackend | None,
        fallbacks: Iterable[MediaTransferBackend] = (),
    ):
        self.primary = primary
        self.fallbacks = [backend for backend in fallbacks if backend is not None]
        self._backends: list[Any] = []
        for backend in [primary, *self.fallbacks]:
            if backend is not None and all(backend is not seen for seen in self._backends):
                self._backends.append(backend)

    @property
    def name(self) -> str:
        if self._backends:
            return str(self._backends[0].name)
        return "none"

    @property
    def backends(self) -> tuple[Any, ...]:
        return tuple(self._backends)

    def is_configured(self) -> bool:
        return any(_is_configured(backend) for backend in self._backends)

    def upload_video(
        self,
        local_path: Path,
        *,
        remote_name: str | None = None,
        session_uri: str | None = None,
        on_session_uri: Callable[[str | None], None] | None = None,
    ) -> UploadedMedia:
        return self.upload_video_with_retry(
            local_path,
            attempts=1,
            remote_name=remote_name,
            session_uri=session_uri,
            on_session_uri=on_session_uri,
        )

    def upload_video_with_retry(
        self,
        local_path: Path,
        *,
        attempts: int,
        remote_name: str | None = None,
        session_uri: str | None = None,
        on_session_uri: Callable[[str | None], None] | None = None,
    ) -> UploadedMedia:
        candidates = [backend for backend in self._backends if _is_configured(backend)]
        if not candidates:
            raise DriveUploadError("media_storage_not_configured", retryable=True)
        for index, backend in enumerate(candidates):
            is_last = index == len(candidates) - 1
            try:
                uploaded = _upload_with_optional_retry(
                    backend,
                    local_path,
                    attempts=attempts,
                    remote_name=remote_name,
                    session_uri=session_uri,
                    on_session_uri=on_session_uri,
                )
            except Exception as exc:
                if is_last:
                    raise
                LOGGER.warning(
                    "media upload backend=%s failed error=%s; falling back to backend=%s",
                    backend.name,
                    exc,
                    candidates[index + 1].name,
                )
                continue
            if index > 0:
                LOGGER.info(
                    "media upload served by fallback backend=%s file_id=%s",
                    uploaded.storage_backend,
                    uploaded.file_id,
                )
            return uploaded
        raise DriveUploadError("media_upload_failed", retryable=True)

    def download_video(self, file_id: str, destination: Path, *, max_bytes: int) -> Path:
        candidates = [backend for backend in self._backends if _is_configured(backend)]
        if not candidates:
            raise DriveDownloadError("drive_not_configured", retryable=False)
        for index, backend in enumerate(candidates):
            is_last = index == len(candidates) - 1
            try:
                return backend.download_video(file_id, Path(destination), max_bytes=max_bytes)
            except Exception as exc:
                if is_last:
                    raise
                LOGGER.warning(
                    "media download backend=%s failed error=%s; falling back to backend=%s",
                    backend.name,
                    exc,
                    candidates[index + 1].name,
                )
        raise DriveDownloadError("media_download_failed", retryable=True)


def _is_configured(backend: Any) -> bool:
    checker = getattr(backend, "is_configured", None)
    if not callable(checker):
        return True
    try:
        return bool(checker())
    except Exception:
        return False


def normalize_backend_name(value: str | None) -> str:
    cleaned = (value or "").strip().lower()
    return cleaned or DEFAULT_BACKEND


def build_media_transfer(
    drive: Any | None,
    *,
    backend: str | None = DEFAULT_BACKEND,
    extra_backends: Mapping[str, MediaTransferBackend] | None = None,
) -> MediaTransferRouter | None:
    """Build the router for the configured backend.

    Returns ``None`` when no backend is usable (e.g. Drive not configured and
    no alternative registered), matching the legacy ``drive is None`` path.
    """
    selected = normalize_backend_name(backend)
    drive_backend = GoogleDriveMediaTransfer(drive) if drive is not None else None
    registry: dict[str, Any] = dict(extra_backends or {})
    if drive_backend is not None:
        registry.setdefault(BACKEND_DRIVE, drive_backend)

    if selected == BACKEND_DRIVE:
        if drive_backend is None:
            return None
        return MediaTransferRouter(drive_backend)

    primary = registry.get(selected)
    if primary is None or not _is_configured(primary):
        LOGGER.warning(
            "media storage backend=%s unavailable; using Google Drive fallback", selected
        )
        if drive_backend is None:
            return None
        return MediaTransferRouter(drive_backend)
    fallbacks = [drive_backend] if drive_backend is not None else []
    return MediaTransferRouter(primary, fallbacks)
