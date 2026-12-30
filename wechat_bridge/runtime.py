"""Bridge loops: short phone sweeps, then Drive/webhook/reply work off-lock."""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from wechat_bridge.device_lock import DeviceLock
from wechat_bridge.drive import DriveClient, DriveUploadError, upload_with_retry
from wechat_bridge.http import ensure_loopback_no_proxy
from wechat_bridge.ledger import BridgeLedger, event_payload
from wechat_bridge.media_cleanup import (
    PROTECTED_MEDIA_STATUSES,
    cleanup_media_directory,
    protected_media_paths,
)
from wechat_bridge.reader import AppiumChatSurface, InboundReader
from wechat_bridge.replies import ReplyService
from wechat_bridge.sender_client import SenderClient
from wechat_bridge.settings import BridgeSettings, load_settings
from wechat_bridge.webhook import WebhookError, deliver_with_retry

LOGGER = logging.getLogger(__name__)


class BridgeRuntime:
    def __init__(
        self,
        settings: BridgeSettings | None = None,
        *,
        ledger: BridgeLedger | None = None,
        reader: InboundReader | None = None,
        replies: ReplyService | None = None,
        drive: DriveClient | None = None,
    ):
        self.settings = settings or load_settings()
        ensure_loopback_no_proxy()
        self.settings.media_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = ledger or BridgeLedger(self.settings.ledger_path)
        recovered = self.ledger.recover_interrupted_replies()
        if recovered:
            LOGGER.warning("quarantined %s interrupted reply dispatches", recovered)
        self.reader = reader or InboundReader(
            self.settings,
            self.ledger,
            chat_surface_factory=self._chat_surface,
        )
        sender = SenderClient(self.settings.sender_url)
        self.replies = replies or ReplyService(self.ledger, sender, self.settings.device_name)
        self.drive = drive
        if self.drive is None and self.settings.drive_configured:
            self.drive = DriveClient(
                self.settings.drive_credentials_path,
                self.settings.drive_folder_id,
            )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_media_cleanup = 0.0
        self.cleanup_media()

    def _chat_surface(self) -> AppiumChatSurface:
        return AppiumChatSurface(self.settings.appium_url, self.settings.device_name)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self.run_forever, name="wechat-bridge", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def run_forever(self) -> None:
        LOGGER.info("wechat bridge loop started")
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                LOGGER.exception("wechat bridge tick failed")
            self._stop.wait(self.settings.poll_interval_seconds)

    def tick(self) -> None:
        self._sweep_phone()
        self.reader.pair_group_videos()
        self.reader.expire_unpaired_group_videos()
        self._upload_videos()
        self._deliver_webhooks()
        self.replies.dispatch_due()
        self._cleanup_media_if_due()

    def cleanup_media(self) -> list[Path]:
        protected = protected_media_paths(self.ledger.inbound_file_paths(PROTECTED_MEDIA_STATUSES))
        deleted = cleanup_media_directory(
            self.settings.media_dir,
            protected_paths=protected,
            ttl_hours=self.settings.media_ttl_hours,
            max_mb=self.settings.media_max_mb,
        )
        self._last_media_cleanup = time.monotonic()
        return deleted

    def _cleanup_media_if_due(self) -> None:
        elapsed = time.monotonic() - self._last_media_cleanup
        if elapsed < self.settings.media_cleanup_interval_seconds:
            return
        self.cleanup_media()

    def _sweep_phone(self) -> None:
        if not self.settings.device_name or not self.settings.chats_configured:
            return
        lock = DeviceLock(self.settings.device_name, self.settings.lock_dir)
        try:
            acquired = lock.acquire(timeout=0)
        except FileNotFoundError:
            LOGGER.warning("shared phone lock directory is unavailable")
            return
        if not acquired:
            LOGGER.info("skipping reader sweep; phone is owned by another worker")
            return
        deadline = time.monotonic() + self.settings.max_lock_seconds
        try:
            self.reader.sweep(deadline=deadline)
            pending_video = self.ledger.due_inbound(("pending_export",), limit=1)
            if pending_video:
                event_id = str(pending_video[0].get("event_id") or "")
                if time.monotonic() >= deadline:
                    LOGGER.info(
                        "video export deferred due to lock budget event_id=%s chat=%s",
                        event_id[:12],
                        pending_video[0].get("chat_name"),
                    )
                else:
                    LOGGER.info(
                        "pending video remained after sweep; retrying export event_id=%s",
                        event_id[:12],
                    )
                    surface = self._chat_surface()
                    try:
                        self.reader.export_pending(surface, deadline=deadline)
                    finally:
                        surface.close()
        finally:
            held = lock.held_seconds()
            lock.release()
            if held > self.settings.max_lock_seconds:
                LOGGER.warning("reader held phone lock for %.1fs", held)

    def _upload_videos(self) -> None:
        if self.drive is None:
            for row in self.ledger.due_inbound(("pending_upload",), limit=10):
                self.ledger.update_inbound(row["event_id"], delivery_status="pending_webhook")
            return
        for row in self.ledger.due_inbound(("pending_upload",), limit=3):
            local = row.get("local_file_path")
            if not local or not Path(local).is_file():
                self.ledger.update_inbound(
                    row["event_id"],
                    delivery_status="pending_export",
                    last_error="local_video_missing",
                )
                continue
            try:
                uploaded = upload_with_retry(
                    self.drive,
                    Path(local),
                    attempts=self.settings.drive_max_attempts,
                )
            except DriveUploadError as exc:
                retry_at = None
                status = "failed" if not exc.retryable else "pending_upload"
                if exc.retryable:
                    retry_at = (
                        (datetime.now(UTC) + timedelta(seconds=30))
                        .replace(microsecond=0)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                self.ledger.update_inbound(
                    row["event_id"],
                    delivery_status=status,
                    last_error=str(exc),
                    next_attempt_at=retry_at,
                    attempt_count=int(row["attempt_count"]) + 1,
                )
                continue
            self.ledger.update_inbound(
                row["event_id"],
                google_drive_file_id=uploaded["file_id"],
                google_drive_web_view_link=uploaded["web_view_link"],
                delivery_status="pending_webhook",
                last_error=None,
            )

    def _deliver_webhooks(self) -> None:
        if not self.settings.webhook_configured:
            return
        for row in self.ledger.due_inbound(("pending_webhook",), limit=10):
            payload = event_payload(row)
            payload["delivery_status"] = "delivered"
            try:
                deliver_with_retry(
                    self.settings.webhook_url,
                    payload,
                    secret=self.settings.webhook_secret,
                    attempts=self.settings.webhook_max_attempts,
                    timeout=self.settings.http_timeout_seconds,
                )
            except WebhookError as exc:
                retry_at = None
                status = "failed" if not exc.retryable else "pending_webhook"
                if exc.retryable:
                    retry_at = (
                        (datetime.now(UTC) + timedelta(seconds=20))
                        .replace(microsecond=0)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                self.ledger.update_inbound(
                    row["event_id"],
                    delivery_status=status,
                    last_error=str(exc),
                    next_attempt_at=retry_at,
                    attempt_count=int(row["attempt_count"]) + 1,
                )
                continue
            self.ledger.update_inbound(
                row["event_id"],
                delivery_status="delivered",
                last_error=None,
            )
            if self.settings.cleanup_local_after_delivery and row.get("local_file_path"):
                path = Path(row["local_file_path"])
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    LOGGER.warning("local video cleanup failed event_id=%s", row["event_id"][:12])
