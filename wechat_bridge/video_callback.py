"""Idempotent GPT video callback: Drive download, native WeChat send, cleanup."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from wechat_bridge.device_lock import DeviceLock
from wechat_bridge.drive import DriveClient, DriveDownloadError
from wechat_bridge.ledger import BridgeLedger, payload_hash
from wechat_bridge.matching import chat_is_group
from wechat_bridge.media_transfer import GoogleDriveMediaTransfer, build_media_transfer
from wechat_bridge.outbound import brief_reply, format_group_reply_text
from wechat_bridge.replies import ReplyService
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_send import NativeVideoSender, VideoSendError

LOGGER = logging.getLogger(__name__)
CALLBACK_TEMP_DIRNAME = "callback"
CALLBACK_CACHE_MAX_AGE_HOURS = 24.0


def callback_idempotency_key(
    *,
    receiver: str,
    file_id: str,
    idempotency_key: str | None,
) -> str:
    cleaned = (idempotency_key or "").strip()
    if cleaned:
        return cleaned
    material = f"{receiver.strip()}\0{file_id.strip()}"
    return hashlib.sha256(material.encode()).hexdigest()


def callback_payload_hash(
    *,
    receiver: str,
    file_id: str,
    caption: str | None,
    filename: str | None,
) -> str:
    return payload_hash(
        {
            "receiver": receiver,
            "file_id": file_id,
            "caption": caption or "",
            "filename": filename or "",
        }
    )


class VideoCallbackService:
    def __init__(
        self,
        settings: BridgeSettings,
        ledger: BridgeLedger,
        *,
        drive: DriveClient | None,
        sender: NativeVideoSender,
        replies: ReplyService,
        media_transfer: Any | None = None,
    ):
        self.settings = settings
        self.ledger = ledger
        self.drive = drive
        self.media_transfer = (
            media_transfer
            if media_transfer is not None
            else build_media_transfer(
                drive, backend=getattr(settings, "media_storage_backend", "drive")
            )
        )
        self.sender = sender
        self.replies = replies
        self.temp_dir = settings.media_dir / CALLBACK_TEMP_DIRNAME
        self.temp_dir.mkdir(parents=True, exist_ok=True)

    def enqueue(
        self,
        *,
        receiver: str,
        file_id: str,
        caption: str | None = None,
        filename: str | None = None,
        idempotency_key: str | None = None,
        task_id: str | None = None,
        sender: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        key = callback_idempotency_key(
            receiver=receiver,
            file_id=file_id,
            idempotency_key=idempotency_key,
        )
        digest = callback_payload_hash(
            receiver=receiver,
            file_id=file_id,
            caption=caption,
            filename=filename,
        )
        status, row = self.ledger.claim_video_callback(
            idempotency_key=key,
            payload_hash_value=digest,
            receiver=receiver,
            file_id=file_id,
            caption=caption,
            filename=filename,
            task_id=task_id,
            sender=sender,
        )
        if status == "conflict":
            return 409, {
                "success": False,
                "error": "idempotency_conflict",
                "message": "idempotency key has a different payload",
            }
        if status == "sent":
            result = json.loads(row["result_json"]) if row.get("result_json") else {"success": True}
            result["replayed"] = True
            result["idempotency_key"] = key
            return 200, result
        if status == "submission_unknown":
            return 409, {
                "success": False,
                "error": "submission_unknown",
                "message": "previous UI outcome requires reconciliation",
                "idempotency_key": key,
            }
        if status == "failed":
            return 409, {
                "success": False,
                "error": row.get("last_error") or "callback_failed",
                "message": "previous callback failed permanently",
                "idempotency_key": key,
            }
        dispatched = self.dispatch(key)
        dispatched["idempotency_key"] = key
        if dispatched.get("success") is True:
            return 200, dispatched
        if dispatched.get("queued"):
            return 202, dispatched
        return 409, dispatched

    def dispatch_due(self) -> None:
        for row in self.ledger.due_video_callbacks():
            try:
                self.dispatch(row["idempotency_key"])
            except Exception:
                LOGGER.exception(
                    "callback dispatch isolated failure key=%s",
                    str(row.get("idempotency_key") or "")[:12],
                )

    def dispatch(self, idempotency_key: str) -> dict[str, Any]:
        row = self.ledger.get_video_callback(idempotency_key)
        if row is None:
            return {"success": False, "error": "not_found"}
        if row["status"] == "sent":
            result = json.loads(row["result_json"]) if row.get("result_json") else {"success": True}
            result["replayed"] = True
            return result
        if row["status"] == "submission_unknown":
            return {
                "success": False,
                "error": "submission_unknown",
                "message": "previous UI outcome requires reconciliation",
            }
        if row["status"] == "failed":
            return {
                "success": False,
                "error": row.get("last_error") or "callback_failed",
                "message": "previous callback failed permanently",
            }
        if int(row.get("attempt_count") or 0) >= self.settings.video_callback_max_attempts:
            return self._fail_exhausted(
                idempotency_key,
                row.get("last_error") or "callback_attempts_exhausted",
            )
        local_path: Path | None = None
        remote_path = ""
        destination = self._callback_temp_path(row)
        keep_local_cache = False
        receiver = str(row["receiver"])
        caption = str(row.get("caption") or "").strip()
        caption_key = f"{idempotency_key}:caption"
        formatted_caption = ""
        caption_already_sent = False
        if caption:
            is_group = chat_is_group(
                receiver,
                group_prefixes=self.settings.group_prefixes,
                title=receiver,
                allowlisted_chats=self.settings.allowlisted_chats,
            )
            formatted_caption = format_group_reply_text(
                brief_reply(caption),
                is_group=is_group,
                sender=str(row.get("sender") or ""),
                chat_name=receiver,
            )
            existing_caption = self.ledger.get_reply(caption_key)
            caption_already_sent = (
                existing_caption is not None and existing_caption.get("status") == "sent"
            )
        inline_caption = (
            formatted_caption if (formatted_caption and not caption_already_sent) else None
        )
        try:
            local_path = self._download(row)
            self.ledger.mark_video_callback(
                idempotency_key,
                "sending",
                local_file_path=str(local_path),
            )
            remote_path, caption_sent = self._send_with_lock(
                receiver,
                local_path,
                caption_text=inline_caption,
            )
            if formatted_caption and not caption_already_sent:
                if caption_sent:
                    self.replies.record_sent(
                        receiver=receiver,
                        messages=[formatted_caption],
                        device_name=self.settings.device_name,
                        idempotency_key=caption_key,
                        result={"success": True, "sent_count": 1, "same_session": True},
                    )
                else:
                    self.replies.enqueue(
                        receiver=receiver,
                        messages=[formatted_caption],
                        device_name=self.settings.device_name,
                        idempotency_key=caption_key,
                    )
            result: dict[str, Any] = {
                "success": True,
                "receiver": receiver,
                "file_id": row["file_id"],
                "native_video": True,
            }
            if formatted_caption:
                result["caption_same_session"] = bool(caption_sent)
            self.ledger.mark_video_callback(idempotency_key, "sent", result=result)
            task_id = str(row.get("task_id") or "")
            sender = str(row.get("sender") or "")
            if task_id:
                self.ledger.close_video_session_for_task(task_id)
                self.ledger.consume_task_lease(task_id, idempotency_key=idempotency_key)
            elif sender:
                LOGGER.info(
                    "callback completed without task binding receiver=%s; leaving sessions open",
                    receiver,
                )
            else:
                LOGGER.info(
                    "callback completed without task binding receiver=%s; leaving other sessions open",
                    receiver,
                )
            return result
        except DriveDownloadError as exc:
            return self._mark_retryable_failure(
                idempotency_key,
                error=str(exc),
                retryable=exc.retryable,
                retry_delay_seconds=20,
            )
        except VideoSendError as exc:
            if exc.submitted:
                self.ledger.mark_video_callback(
                    idempotency_key,
                    "submission_unknown",
                    error=str(exc),
                )
                return {
                    "success": False,
                    "error": "submission_unknown",
                    "message": "sender outcome requires reconciliation",
                }
            # device_busy is lock contention, not a failed send attempt — retry immediately
            # without burning the attempt budget (tick may dispatch multiple times while busy).
            retry_delay = 0 if str(exc) == "device_busy" else 15
            outcome = self._mark_retryable_failure(
                idempotency_key,
                error=str(exc),
                retryable=exc.retryable,
                retry_delay_seconds=retry_delay,
                count_attempt=str(exc) != "device_busy",
            )
            if outcome.get("queued") and local_path is not None and local_path.is_file():
                keep_local_cache = True
                LOGGER.info(
                    "preserving cached callback video for retry key=%s error=%s",
                    idempotency_key[:12],
                    exc,
                )
            return outcome
        finally:
            if remote_path:
                self.sender.cleanup_remote(remote_path)
            if not keep_local_cache:
                for path in {local_path, destination}:
                    if path is None:
                        continue
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        LOGGER.warning("local callback video cleanup failed")

    def _mark_retryable_failure(
        self,
        idempotency_key: str,
        *,
        error: str,
        retryable: bool,
        retry_delay_seconds: int,
        count_attempt: bool = True,
    ) -> dict[str, Any]:
        current = self.ledger.get_video_callback(idempotency_key) or {}
        current_attempts = int(current.get("attempt_count") or 0)
        next_attempt = current_attempts + (1 if count_attempt else 0)
        exhausted = (
            retryable
            and count_attempt
            and next_attempt >= self.settings.video_callback_max_attempts
        )
        retry_at = None
        status = "failed" if (not retryable or exhausted) else "not_submitted"
        if retryable and not exhausted:
            retry_at = (
                (datetime.now(UTC) + timedelta(seconds=retry_delay_seconds))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
        stored = self.ledger.mark_video_callback(
            idempotency_key,
            status,
            error=error,
            retry_at=retry_at,
            increment_attempt=count_attempt and status in {"not_submitted", "failed"},
        )
        stored_attempts = int(stored.get("attempt_count") or 0)
        if exhausted or (
            count_attempt and stored_attempts >= self.settings.video_callback_max_attempts
        ):
            if stored.get("status") != "failed":
                stored = self.ledger.mark_video_callback(
                    idempotency_key,
                    "failed",
                    error=error,
                    retry_at=None,
                    increment_attempt=False,
                )
            self._cleanup_callback_files(stored)
            return {
                "success": False,
                "queued": False,
                "error": error,
                "safe_to_retry": False,
            }
        queued = retryable and stored.get("status") == "not_submitted"
        return {
            "success": False,
            "queued": queued,
            "error": error,
            "safe_to_retry": queued,
        }

    def _fail_exhausted(self, idempotency_key: str, error: str) -> dict[str, Any]:
        stored = self.ledger.mark_video_callback(
            idempotency_key,
            "failed",
            error=error,
            retry_at=None,
        )
        self._cleanup_callback_files(stored)
        return {
            "success": False,
            "queued": False,
            "error": error,
            "safe_to_retry": False,
        }

    def _cleanup_callback_files(self, row: dict[str, Any]) -> None:
        remote_path = str(row.get("remote_file_path") or "")
        if remote_path:
            self.sender.cleanup_remote(remote_path)
        local_file = str(row.get("local_file_path") or "")
        if local_file:
            try:
                Path(local_file).unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("local callback video cleanup failed")

    def cleanup_stale_local(self, *, max_age_hours: float = CALLBACK_CACHE_MAX_AGE_HOURS) -> None:
        if not self.temp_dir.is_dir():
            return
        active_paths: set[Path] = set()
        active_getter = getattr(self.ledger, "active_video_callback_file_paths", None)
        if callable(active_getter):
            for raw in active_getter():
                try:
                    active_paths.add(Path(raw).resolve())
                except OSError:
                    continue
        cutoff = datetime.now(UTC) - timedelta(hours=max(max_age_hours, 0.0))
        for path in self.temp_dir.glob("*"):
            if not path.is_file():
                continue
            try:
                resolved = path.resolve()
                stat = path.stat()
            except OSError:
                continue
            mtime = datetime.fromtimestamp(stat.st_mtime, UTC)
            if resolved in active_paths and mtime >= cutoff:
                continue
            try:
                path.unlink()
            except OSError:
                LOGGER.warning("stale callback file cleanup failed name=%s", path.name)

    def _callback_temp_path(self, row: dict[str, Any]) -> Path:
        suffix = Path(str(row.get("filename") or "video.mp4")).suffix or ".mp4"
        material = f"{row['idempotency_key']}\0{row.get('file_id') or ''}"
        digest = hashlib.sha256(material.encode()).hexdigest()
        return self.temp_dir / f"{digest}{suffix}"

    def _reusable_cached_path(self, row: dict[str, Any], *, max_bytes: int) -> Path | None:
        """Reuse only a path previously recorded after a completed download.

        Digest-path fallthrough is intentionally omitted: an interrupted download can
        leave a truncated file at the deterministic cache path, and size alone cannot
        prove completeness.
        """
        stored_path = str(row.get("local_file_path") or "").strip()
        if not stored_path:
            return None
        # Only trust cache preserved after a completed download hit device_busy.
        if str(row.get("status") or "") != "not_submitted":
            return None
        try:
            cache_root = self.temp_dir.resolve()
        except OSError:
            return None
        candidate = Path(stored_path)
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved.parent != cache_root:
            return None
        try:
            stat = resolved.stat()
        except OSError:
            return None
        if resolved.is_file() and 0 < stat.st_size <= max_bytes:
            return candidate
        return None

    def _download_backend(self) -> Any | None:
        transfer = self.media_transfer
        if transfer is not None:
            checker = getattr(transfer, "is_configured", None)
            if not callable(checker) or checker():
                return transfer
        if self.drive is not None:
            # Legacy behaviour: a directly assigned ``drive`` keeps working.
            return GoogleDriveMediaTransfer(self.drive)
        return None

    def _download(self, row: dict[str, Any]) -> Path:
        max_bytes = self.settings.callback_max_mb * 1024 * 1024
        cached = self._reusable_cached_path(row, max_bytes=max_bytes)
        if cached is not None:
            LOGGER.info(
                "reusing cached callback video key=%s file_id=%s bytes=%s",
                str(row["idempotency_key"])[:12],
                row["file_id"],
                cached.stat().st_size,
            )
            return cached
        transfer = self._download_backend()
        if transfer is None:
            raise DriveDownloadError("drive_not_configured", retryable=False)
        destination = self._callback_temp_path(row)
        usage = shutil.disk_usage(self.settings.media_dir)
        if usage.free < max_bytes:
            raise DriveDownloadError("disk_space_low", retryable=True)
        # Record the destination immediately so periodic cleanup cannot unlink an
        # in-flight download (active_video_callback_file_paths requires a path).
        self.ledger.mark_video_callback(
            row["idempotency_key"],
            "downloading",
            local_file_path=str(destination),
        )
        try:
            return transfer.download_video(row["file_id"], destination, max_bytes=max_bytes)
        except Exception:
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("partial callback download cleanup failed")
            try:
                self.ledger.mark_video_callback(
                    row["idempotency_key"],
                    "downloading",
                    clear_local_file_path=True,
                    increment_attempt=False,
                )
            except Exception:
                LOGGER.warning(
                    "failed to clear callback local path after download error key=%s",
                    str(row["idempotency_key"])[:12],
                )
            raise

    def _send_with_lock(
        self,
        receiver: str,
        local_path: Path,
        *,
        caption_text: str | None = None,
    ) -> tuple[str, bool]:
        if not self.settings.device_name:
            raise VideoSendError("device_not_configured", retryable=False)
        lock = DeviceLock(
            self.settings.device_name,
            self.settings.lock_dir,
            owner="wechat-bridge-callback",
        )
        try:
            acquired = lock.acquire(timeout=0)
        except FileNotFoundError as exc:
            raise VideoSendError("lock_dir_unavailable", retryable=True) from exc
        if not acquired:
            raise VideoSendError("device_busy", retryable=True)
        try:
            send_with_result = getattr(self.sender, "send_with_result", None)
            overridden_send = (
                isinstance(self.sender, NativeVideoSender)
                and type(self.sender).send is not NativeVideoSender.send
                and type(self.sender).send_with_result is NativeVideoSender.send_with_result
            )
            if callable(send_with_result) and not overridden_send:
                outcome = send_with_result(
                    receiver=receiver,
                    local_path=local_path,
                    caption_text=caption_text,
                )
                return str(outcome.remote_path), bool(outcome.caption_sent)
            remote_path = self.sender.send(receiver=receiver, local_path=local_path)
            return str(remote_path), False
        finally:
            lock.release()
