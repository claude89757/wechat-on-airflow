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
from wechat_bridge.outbound import brief_reply, format_group_reply_text
from wechat_bridge.replies import ReplyService
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_send import NativeVideoSender, VideoSendError

LOGGER = logging.getLogger(__name__)
CALLBACK_TEMP_DIRNAME = "callback"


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
    ):
        self.settings = settings
        self.ledger = ledger
        self.drive = drive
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
        try:
            local_path = self._download(row)
            self.ledger.mark_video_callback(
                idempotency_key,
                "sending",
                local_file_path=str(local_path),
            )
            remote_path = self._send_with_lock(row["receiver"], local_path)
            caption = str(row.get("caption") or "").strip()
            if caption:
                receiver = str(row["receiver"])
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
                self.replies.enqueue(
                    receiver=receiver,
                    messages=[formatted_caption],
                    device_name=self.settings.device_name,
                    idempotency_key=f"{idempotency_key}:caption",
                )
            result = {
                "success": True,
                "receiver": row["receiver"],
                "file_id": row["file_id"],
                "native_video": True,
            }
            self.ledger.mark_video_callback(idempotency_key, "sent", result=result)
            task_id = str(row.get("task_id") or "")
            sender = str(row.get("sender") or "")
            if task_id:
                self.ledger.close_video_session_for_task(task_id)
                self.ledger.consume_task_lease(task_id, idempotency_key=idempotency_key)
            elif sender:
                LOGGER.info(
                    "callback completed without task binding receiver=%s; leaving sessions open",
                    row["receiver"],
                )
            else:
                LOGGER.info(
                    "callback completed without task binding receiver=%s; leaving other sessions open",
                    row["receiver"],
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
            return self._mark_retryable_failure(
                idempotency_key,
                error=str(exc),
                retryable=exc.retryable,
                retry_delay_seconds=15,
            )
        finally:
            if remote_path:
                self.sender.cleanup_remote(remote_path)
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
    ) -> dict[str, Any]:
        current = self.ledger.get_video_callback(idempotency_key) or {}
        next_attempt = int(current.get("attempt_count") or 0) + 1
        exhausted = retryable and next_attempt >= self.settings.video_callback_max_attempts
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
        )
        stored_attempts = int(stored.get("attempt_count") or 0)
        if exhausted or stored_attempts >= self.settings.video_callback_max_attempts:
            if stored.get("status") != "failed":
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

    def cleanup_stale_local(self) -> None:
        if not self.temp_dir.is_dir():
            return
        for path in self.temp_dir.glob("*"):
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    LOGGER.warning("stale callback file cleanup failed name=%s", path.name)

    def _callback_temp_path(self, row: dict[str, Any]) -> Path:
        suffix = Path(str(row.get("filename") or "video.mp4")).suffix or ".mp4"
        digest = hashlib.sha256(str(row["idempotency_key"]).encode()).hexdigest()
        return self.temp_dir / f"{digest}{suffix}"

    def _download(self, row: dict[str, Any]) -> Path:
        if self.drive is None:
            raise DriveDownloadError("drive_not_configured", retryable=False)
        destination = self._callback_temp_path(row)
        max_bytes = self.settings.callback_max_mb * 1024 * 1024
        usage = shutil.disk_usage(self.settings.media_dir)
        if usage.free < max_bytes:
            raise DriveDownloadError("disk_space_low", retryable=True)
        self.ledger.mark_video_callback(row["idempotency_key"], "downloading")
        try:
            return self.drive.download(row["file_id"], destination, max_bytes=max_bytes)
        except Exception:
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("partial callback download cleanup failed")
            raise

    def _send_with_lock(self, receiver: str, local_path: Path) -> str:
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
            return self.sender.send(receiver=receiver, local_path=local_path)
        finally:
            lock.release()
