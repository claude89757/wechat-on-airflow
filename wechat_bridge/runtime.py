"""Bridge loops: short phone sweeps, then Drive/webhook/reply work off-lock."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from wechat_bridge.companion import CompanionAgent, desk_context_key
from wechat_bridge.device_lock import DeviceLock
from wechat_bridge.drive import DriveClient, DriveUploadError
from wechat_bridge.http import ensure_loopback_no_proxy
from wechat_bridge.ledger import (
    BridgeLedger,
    coalesce_pending_text_rows,
    event_payload,
    log_video_pipeline_stage,
)
from wechat_bridge.local_fast_path import (
    LocalFastPathConfig,
    LocalFastPathProcessor,
    parse_local_fast_path_intent,
)
from wechat_bridge.matching import is_cancel_phrase, is_ephemeral_group_identity
from wechat_bridge.media_cleanup import (
    PROTECTED_MEDIA_STATUSES,
    cleanup_media_directory,
    protected_media_paths,
)
from wechat_bridge.media_transfer import MediaTransferBackend, build_media_transfer
from wechat_bridge.naming import drive_filename, username_for_event
from wechat_bridge.outbound import (
    COMPANION_FALLBACK_REPLY,
    MEDIA_HINT_REPLIES,
    TASK_CANCELLED_REPLY,
    brief_reply,
    format_group_reply_text,
)
from wechat_bridge.quota import QuotaService
from wechat_bridge.reader import AppiumChatSurface, InboundReader, merge_notified_target_chats
from wechat_bridge.replies import ReplyService
from wechat_bridge.sender_client import SenderClient
from wechat_bridge.settings import BridgeSettings, load_settings
from wechat_bridge.task_lease import TaskLeaseService
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_precompress import PrecompressConfig, VideoPrecompressor
from wechat_bridge.video_send import AppiumVideoSurface, NativeVideoSender
from wechat_bridge.webhook import WebhookError, deliver_with_retry
from wechat_bridge.worker_queue import WorkerQueueService, astra_task_eligible

LOGGER = logging.getLogger(__name__)
NON_VIDEO_MEDIA_TYPES = frozenset({"image", "voice", "sticker", "file", "link"})
CHAT_LOCK_YIELD_SECONDS = 0.05


class BridgeRuntime:
    def __init__(
        self,
        settings: BridgeSettings | None = None,
        *,
        ledger: BridgeLedger | None = None,
        reader: InboundReader | None = None,
        replies: ReplyService | None = None,
        drive: DriveClient | None = None,
        companion: CompanionAgent | None = None,
        quota: QuotaService | None = None,
        callbacks: VideoCallbackService | None = None,
        leases: TaskLeaseService | None = None,
        worker_queue: WorkerQueueService | None = None,
        media_transfer: MediaTransferBackend | None = None,
        precompressor: VideoPrecompressor | None = None,
        local_fast_path: LocalFastPathProcessor | None = None,
    ):
        self.settings = settings or load_settings()
        ensure_loopback_no_proxy()
        self.settings.media_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = ledger or BridgeLedger(self.settings.ledger_path)
        recovered = self.ledger.recover_interrupted_replies()
        if recovered:
            LOGGER.warning("quarantined %s interrupted reply dispatches", recovered)
        recovered_callbacks = self.ledger.recover_interrupted_callbacks()
        if recovered_callbacks:
            LOGGER.warning("quarantined %s interrupted video callbacks", recovered_callbacks)
        sender = SenderClient(self.settings.sender_url)
        self.replies = replies or ReplyService(self.ledger, sender, self.settings.device_name)
        self.quota = quota or QuotaService(self.ledger, free_limit=self.settings.free_video_limit)
        self.companion = companion or CompanionAgent(
            enabled=self.settings.companion_enabled,
            api_key=self.settings.companion_api_key,
            base_url=self.settings.companion_base_url,
            model=self.settings.companion_model,
            timeout_seconds=self.settings.companion_timeout_seconds,
            fallback_enabled=self.settings.companion_fallback_enabled,
        )
        self.reader = reader or InboundReader(
            self.settings,
            self.ledger,
            chat_surface_factory=self._chat_surface,
            quota=self.quota,
            reply_enqueue=self.replies.enqueue,
        )
        self.drive = drive
        if self.drive is None and self.settings.drive_configured:
            self.drive = DriveClient(
                self.settings.drive_credentials_path,
                self.settings.drive_folder_id,
                timeout=self.settings.http_timeout_seconds,
                chunk_size=self.settings.drive_upload_chunk_bytes,
                chunk_timeout=self.settings.drive_upload_chunk_timeout_seconds,
                chunk_attempts=self.settings.drive_upload_chunk_attempts,
            )
        video_sender = NativeVideoSender(
            device_name=self.settings.device_name,
            phone_dir=self.settings.phone_video_dir,
            surface_factory=self._video_surface,
        )
        self.media_transfer: Any = media_transfer or build_media_transfer(
            self.drive,
            backend=self.settings.media_storage_backend,
        )
        self.precompressor = precompressor or VideoPrecompressor(
            self.settings.media_dir,
            PrecompressConfig(
                enabled=self.settings.video_precompress_enabled,
                min_bytes=self.settings.video_precompress_min_bytes,
                timeout_seconds=self.settings.video_precompress_timeout_seconds,
                min_free_bytes=self.settings.video_precompress_min_free_bytes,
            ),
        )
        self.local_fast_path = local_fast_path or LocalFastPathProcessor(
            self.settings.media_dir,
            LocalFastPathConfig(
                enabled=self.settings.local_fast_path_enabled,
                timeout_seconds=self.settings.local_fast_path_timeout_seconds,
                min_free_bytes=self.settings.local_fast_path_min_free_bytes,
            ),
        )
        self.callbacks = callbacks or VideoCallbackService(
            self.settings,
            self.ledger,
            drive=self.drive,
            sender=video_sender,
            replies=self.replies,
            media_transfer=self.media_transfer,
        )
        self.leases = leases or TaskLeaseService(self.settings, self.ledger, self.callbacks)
        self.worker_queue = worker_queue or WorkerQueueService.from_runtime(self)
        self._stop = threading.Event()
        self._upload_wake = threading.Event()
        self._upload_lock = threading.Lock()
        self._webhook_dispatch_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._upload_thread: threading.Thread | None = None
        self._last_media_cleanup = 0.0
        self._local_fast_path_attempted: set[str] = set()
        self.cleanup_media()
        self.callbacks.cleanup_stale_local()

    def _chat_surface(self) -> AppiumChatSurface:
        return AppiumChatSurface(
            self.settings.appium_url,
            self.settings.device_name,
            ledger=self.ledger,
            allowlisted_chats=self.settings.allowlisted_chats,
            full_scan_interval_seconds=self.settings.full_scan_interval_seconds,
            allow_all_private_chats=self.settings.allow_all_private_chats,
            group_prefixes=self.settings.group_prefixes,
        )

    def _video_surface(self) -> AppiumVideoSurface:
        if self.settings.group_prefixes:
            return AppiumVideoSurface(
                self.settings.appium_url,
                self.settings.device_name,
                group_prefixes=self.settings.group_prefixes,
            )
        return AppiumVideoSurface(self.settings.appium_url, self.settings.device_name)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self.run_forever, name="wechat-bridge", daemon=True
            )
            self._thread.start()
        if self._upload_thread is None:
            self._upload_thread = threading.Thread(
                target=self.run_upload_forever, name="wechat-bridge-upload", daemon=True
            )
            self._upload_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._upload_wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._upload_thread is not None:
            self._upload_thread.join(timeout=5)
            self._upload_thread = None

    def run_forever(self) -> None:
        LOGGER.info("wechat bridge loop started")
        while not self._stop.is_set():
            try:
                self.tick(include_uploads=False)
            except Exception:
                LOGGER.exception("wechat bridge tick failed")
            self._stop.wait(self.settings.poll_interval_seconds)

    def run_upload_forever(self) -> None:
        LOGGER.info("wechat bridge upload worker started")
        wait_seconds = min(self.settings.poll_interval_seconds, 5.0)
        while not self._stop.is_set():
            self._upload_wake.clear()
            try:
                self._upload_videos()
            except Exception:
                LOGGER.exception("wechat bridge upload tick failed")
            if self._stop.is_set():
                break
            self._upload_wake.wait(wait_seconds)

    def tick(self, *, include_uploads: bool | None = None) -> None:
        self._dispatch_queued_phone_work()
        self._sweep_phone()
        self.reader.pair_group_videos()
        self.reader.expire_unpaired_group_videos()
        self.ledger.expire_stale_task_leases()
        self._dispatch_queued_phone_work()
        if include_uploads is None:
            include_uploads = not (
                self._upload_thread is not None and self._upload_thread.is_alive()
            )
        if include_uploads:
            self._upload_videos()
        elif not self._media_upload_configured():
            self._upload_videos()
        else:
            self._upload_wake.set()
        self._deliver_webhooks()
        self._dispatch_queued_phone_work()
        self._cleanup_media_if_due()

    def _dispatch_queued_phone_work(self) -> None:
        try:
            self.replies.dispatch_due()
        except Exception:
            LOGGER.exception("reply dispatch tick failed")
        try:
            self.callbacks.dispatch_due()
        except Exception:
            LOGGER.exception("video callback dispatch tick failed")

    def _has_due_outbound_work(self) -> bool:
        checker = getattr(self.ledger, "has_due_outbound_work", None)
        if callable(checker):
            return bool(checker())
        return bool(self.ledger.due_replies(limit=1) or self.ledger.due_video_callbacks(limit=1))

    def _yield_for_outbound_work(self, *, reason: str) -> bool:
        if not self._has_due_outbound_work():
            return False
        LOGGER.info("yielding phone sweep for due outbound work reason=%s", reason)
        self._dispatch_queued_phone_work()
        return True

    def cleanup_media(self) -> list[Path]:
        self.callbacks.cleanup_stale_local()
        raw_protected = list(self.ledger.inbound_file_paths(PROTECTED_MEDIA_STATUSES))
        active_cb_getter = getattr(self.ledger, "active_video_callback_file_paths", None)
        if callable(active_cb_getter):
            raw_protected.extend(active_cb_getter())
        protected = protected_media_paths(raw_protected)
        protected |= self.precompressor.active_paths()
        protected |= self.local_fast_path.active_paths()
        deleted = cleanup_media_directory(
            self.settings.media_dir,
            protected_paths=protected,
            ttl_hours=self.settings.media_ttl_hours,
            max_mb=self.settings.media_max_mb,
        )
        deleted.extend(self.precompressor.cleanup_stale())
        deleted.extend(self.local_fast_path.cleanup_stale())
        self._last_media_cleanup = time.monotonic()
        return deleted

    def _cleanup_media_if_due(self) -> None:
        elapsed = time.monotonic() - self._last_media_cleanup
        if elapsed < self.settings.media_cleanup_interval_seconds:
            return
        self.cleanup_media()

    def _acquire_phone_lock(self) -> DeviceLock | None:
        lock = DeviceLock(self.settings.device_name, self.settings.lock_dir)
        try:
            acquired = lock.acquire(timeout=0)
        except FileNotFoundError:
            LOGGER.warning("shared phone lock directory is unavailable")
            return None
        if not acquired:
            LOGGER.info("skipping reader sweep; phone is owned by another worker")
            return None
        return lock

    def _release_phone_lock(self, lock: DeviceLock) -> None:
        held = lock.held_seconds()
        lock.release()
        if held > self.settings.max_lock_seconds:
            LOGGER.warning("reader held phone lock for %.1fs", held)

    def _sweep_phone(self) -> None:
        if not self.settings.device_name or not self.settings.chats_configured:
            return
        self._yield_for_outbound_work(reason="pre_sweep")
        lock = self._acquire_phone_lock()
        if lock is None:
            return
        surface = None
        messages: list = []
        chats: list[str] = []
        try:
            messages = self.reader.collect_notifications()
            if self.reader.chat_surface_factory:
                surface = self.reader.chat_surface_factory()
                target_chats = getattr(surface, "target_chats", None)
                if callable(target_chats):
                    note = getattr(surface, "note_tick_notifications", None)
                    if callable(note):
                        note([item.chat_name for item in messages])
                    chats = merge_notified_target_chats(
                        list(
                            target_chats(
                                self.settings.allowlisted_chats,
                                self.settings.group_prefixes,
                            )
                        ),
                        [item.chat_name for item in messages],
                        self.settings.allowlisted_chats,
                        self.settings.group_prefixes,
                        self.settings.allow_all_private_chats,
                    )
                else:
                    ui_messages = surface.collect(
                        self.settings.allowlisted_chats,
                        self.settings.self_display_names,
                        self.settings.group_prefixes,
                    )
                    messages = [*messages, *ui_messages]
        finally:
            self._release_phone_lock(lock)
        recorded_notifications = self.reader.persist_messages(messages)
        if recorded_notifications:
            self._deliver_webhooks()
        self._dispatch_queued_phone_work()
        collect_chat = getattr(surface, "collect_chat", None) if surface is not None else None
        try:
            if surface is not None:
                self.reader.pair_group_videos()
                self._promote_paired_private_video_leases()
                self._dispatch_queued_phone_work()
                self._export_pending_in_dedicated_lock(surface, reason="sweep_priority")
            if callable(collect_chat):
                for chat_name in chats:
                    self._yield_for_outbound_work(reason=f"before_chat:{chat_name}")
                    chat_lock = self._acquire_phone_lock()
                    if chat_lock is None:
                        LOGGER.info("chat sweep deferred; phone is busy chat=%s", chat_name)
                        break
                    try:
                        ui_messages = collect_chat(
                            chat_name,
                            self.settings.allowlisted_chats,
                            self.settings.self_display_names,
                            self.settings.group_prefixes,
                        )
                    finally:
                        self._release_phone_lock(chat_lock)
                    recorded = self.reader.persist_messages(ui_messages)
                    paired = self.reader.pair_group_videos()
                    self._promote_paired_private_video_leases()
                    if recorded or paired:
                        self._deliver_webhooks()
                    self._dispatch_queued_phone_work()
                    if self._has_due_pending_export(chat_name):
                        time.sleep(CHAT_LOCK_YIELD_SECONDS)
                        self._export_pending_in_dedicated_lock(
                            surface,
                            chat_name=chat_name,
                            reason="post_chat_read",
                        )
                    time.sleep(CHAT_LOCK_YIELD_SECONDS)
            else:
                self.reader.pair_group_videos()
                self._promote_paired_private_video_leases()
                self._dispatch_queued_phone_work()
                self._export_pending_in_dedicated_lock(surface, reason="non_per_chat_sweep")
            if surface is not None:
                self._dispatch_queued_phone_work()
                self._export_pending_in_dedicated_lock(surface, reason="sweep_remainder")
        finally:
            if surface is not None:
                surface.close()

    def _export_lock_budget_seconds(self) -> float:
        return max(
            float(self.settings.max_lock_seconds),
            float(self.settings.video_export_timeout_seconds),
        )

    def _has_due_pending_export(self, chat_name: str | None = None) -> bool:
        rows = self.ledger.due_inbound(("pending_export",), limit=3)
        if chat_name is None:
            return bool(rows)
        return any(str(row.get("chat_name") or "") == chat_name for row in rows)

    def _wake_upload_worker(self) -> None:
        if self._upload_thread is not None and self._upload_thread.is_alive():
            self._upload_wake.set()

    def _export_pending_in_dedicated_lock(
        self,
        surface,
        *,
        chat_name: str | None = None,
        reason: str = "dedicated",
    ) -> bool:
        if surface is None or not self._has_due_pending_export(chat_name):
            return False
        self._yield_for_outbound_work(reason=f"before_export:{reason}")
        export_lock = self._acquire_phone_lock()
        if export_lock is None:
            LOGGER.info(
                "video export deferred; phone is busy chat=%s reason=%s",
                chat_name or "*",
                reason,
            )
            return False
        try:
            deadline = time.monotonic() + self._export_lock_budget_seconds()
            if chat_name is not None:
                self._export_pending_for_chat(surface, chat_name, deadline=deadline)
            else:
                self.reader.export_pending(surface, deadline=deadline)
        finally:
            self._release_phone_lock(export_lock)
        self._wake_upload_worker()
        return True

    def _export_pending_for_chat(self, surface, chat_name: str, *, deadline: float) -> None:
        for row in self.ledger.due_inbound(("pending_export",), limit=3):
            if str(row.get("chat_name") or "") != chat_name:
                continue
            if time.monotonic() >= deadline:
                LOGGER.info(
                    "video export deferred due to lock budget event_id=%s chat=%s",
                    str(row.get("event_id") or "")[:12],
                    chat_name,
                )
                return
            self.reader._export_video(row, surface)

    def _media_upload_configured(self) -> bool:
        transfer = self.media_transfer
        if transfer is None:
            return False
        checker = getattr(transfer, "is_configured", None)
        return bool(checker()) if callable(checker) else True

    def _upload_videos(self) -> None:
        if not self._upload_lock.acquire(blocking=False):
            return
        try:
            if not self._media_upload_configured():
                transitioned = False
                for row in self.ledger.due_inbound(("pending_upload",), limit=10):
                    if self._try_local_fast_path(row):
                        continue
                    self.ledger.update_inbound(row["event_id"], delivery_status="pending_webhook")
                    log_video_pipeline_stage(
                        LOGGER,
                        "pending_webhook",
                        event_id=str(row["event_id"]),
                        chat_name=str(row.get("chat_name") or ""),
                        created_at=row.get("created_at"),
                        extra={"drive": "disabled"},
                    )
                    transitioned = True
                if transitioned:
                    self._deliver_webhooks_safely()
                return
            for row in self.ledger.due_inbound(("pending_upload",), limit=3):
                try:
                    self._upload_one_video(row)
                except Exception:
                    LOGGER.exception(
                        "video upload isolated failure event_id=%s",
                        str(row.get("event_id") or "")[:12],
                    )
                    self._backoff_inbound(
                        row, status="pending_upload", error="upload_isolated_failure"
                    )
        finally:
            self._upload_lock.release()

    def _upload_media(
        self,
        local_path: Path,
        *,
        attempts: int,
        remote_name: str | None,
        session_uri: str | None,
        on_session_uri: Callable[[str | None], None] | None,
    ) -> dict[str, str]:
        transfer = self.media_transfer
        if transfer is None:
            raise DriveUploadError("media_storage_not_configured", retryable=True)
        retrying = getattr(transfer, "upload_video_with_retry", None)
        if callable(retrying):
            uploaded = retrying(
                local_path,
                attempts=attempts,
                remote_name=remote_name,
                session_uri=session_uri,
                on_session_uri=on_session_uri,
            )
        else:
            uploaded = transfer.upload_video(
                local_path,
                remote_name=remote_name,
                session_uri=session_uri,
                on_session_uri=on_session_uri,
            )
        if isinstance(uploaded, dict):
            return uploaded
        return {
            "file_id": str(uploaded.file_id),
            "web_view_link": str(uploaded.web_view_link),
        }

    def _try_local_fast_path(self, row: dict) -> bool:
        """Handle an unambiguous local edit; return True only when fully handed off.

        Runs on the background upload thread and never takes the phone lock.
        Any miss, skip or failure returns False so the caller continues with the
        normal Drive upload + Astra worker queue path.
        """
        if not self.settings.local_fast_path_enabled:
            return False
        event_id = str(row.get("event_id") or "")
        if str(row.get("message_type") or "") != "video":
            return False
        if event_id in self._local_fast_path_attempted:
            return False
        local = row.get("local_file_path")
        if not event_id or not local or not Path(local).is_file():
            return False
        current = self.ledger.get_inbound(event_id) or row
        instruction = str(current.get("paired_text") or "").strip()
        if not instruction:
            return False
        plan = parse_local_fast_path_intent(instruction)
        if plan is None:
            return False
        if len(self._local_fast_path_attempted) > 5000:
            self._local_fast_path_attempted.clear()
        self._local_fast_path_attempted.add(event_id)
        processor = self.local_fast_path
        output: Path | None = None
        try:
            outcome = processor.execute(Path(local), plan, event_id=event_id)
            if not outcome.success or outcome.output_path is None:
                LOGGER.warning(
                    "local fast path fallback to Astra event_id=%s op=%s reason=%s",
                    event_id[:12],
                    plan.operation,
                    outcome.reason,
                )
                return False
            output = Path(outcome.output_path)
            lease_getter = getattr(self.ledger, "get_task_lease_by_event", None)
            lease = lease_getter(event_id) if callable(lease_getter) else None
            task_id = str(lease["task_id"]) if lease else None
            status, payload = self.callbacks.enqueue_local_video(
                receiver=str(row.get("chat_name") or ""),
                local_path=output,
                event_id=event_id,
                caption=plan.caption,
                sender=str(row.get("sender") or "") or None,
                task_id=task_id,
            )
            if status not in {200, 202}:
                LOGGER.warning(
                    "local fast path callback enqueue rejected event_id=%s status=%s error=%s; "
                    "falling back to Astra",
                    event_id[:12],
                    status,
                    payload.get("error"),
                )
                return False
            self.ledger.update_inbound(
                event_id,
                delivery_status="delivered",
                next_attempt_at=None,
                last_error="local_fast_path_done",
            )
            if self.settings.cleanup_local_after_delivery:
                try:
                    Path(local).unlink(missing_ok=True)
                except OSError:
                    LOGGER.warning("local video cleanup failed event_id=%s", event_id[:12])
            LOGGER.info(
                "local fast path completed event_id=%s op=%s chat=%s bytes=%s duration_ms=%s",
                event_id[:12],
                plan.operation,
                row.get("chat_name"),
                outcome.output_bytes,
                outcome.duration_ms,
            )
            return True
        except Exception:
            LOGGER.exception(
                "local fast path isolated failure event_id=%s; falling back to Astra",
                event_id[:12],
            )
            existing = self.ledger.get_video_callback(f"local-fast-{event_id}")
            if existing is not None and str(existing.get("status") or "") not in {
                "failed",
                "submission_unknown",
            }:
                # The local result is already queued for delivery; never also send it to Astra.
                try:
                    self.ledger.update_inbound(
                        event_id,
                        delivery_status="delivered",
                        next_attempt_at=None,
                        last_error="local_fast_path_done",
                    )
                except Exception:
                    LOGGER.warning("local fast path delivered marker not persisted")
                return True
            return False
        finally:
            if output is not None:
                try:
                    output.unlink(missing_ok=True)
                except OSError:
                    LOGGER.warning("local fast path output cleanup failed")
                processor.release(output)

    def _upload_one_video(self, row: dict) -> None:
        if self._try_local_fast_path(row):
            return
        local = row.get("local_file_path")
        if not local or not Path(local).is_file():
            self.ledger.update_inbound(
                row["event_id"],
                delivery_status="pending_export",
                drive_upload_session_uri=None,
                last_error="local_video_missing",
            )
            return
        remote_name = drive_filename(
            is_group=bool(row.get("is_group")),
            username=username_for_event(
                chat_name=str(row["chat_name"]),
                sender=str(row["sender"]),
                is_group=bool(row.get("is_group")),
            ),
            event_id=str(row["event_id"]),
            suffix=Path(local).suffix or ".mp4",
        )
        event_id = str(row["event_id"])
        persisted_session_uri = str(row.get("drive_upload_session_uri") or "").strip() or None

        def save_session_uri(uri: str | None) -> None:
            self.ledger.update_inbound(event_id, drive_upload_session_uri=uri)

        prepared = self.precompressor.prepare(Path(local), event_id=event_id)
        upload_path = prepared.upload_path
        session_uri = persisted_session_uri
        session_callback: Callable[[str | None], None] | None = save_session_uri
        if prepared.compressed:
            # Compressed bytes may differ between attempts, so never resume a
            # persisted Drive session for them and never persist a new one.
            # An older session (if any) is left untouched for original-file retries.
            session_uri = None
            session_callback = None
            if upload_path.suffix and upload_path.suffix != Path(remote_name).suffix:
                remote_name = str(Path(remote_name).with_suffix(upload_path.suffix))
        upload_started = time.monotonic()
        try:
            try:
                uploaded = self._upload_media(
                    upload_path,
                    attempts=min(self.settings.drive_max_attempts, 2),
                    remote_name=remote_name,
                    session_uri=session_uri,
                    on_session_uri=session_callback,
                )
            except DriveUploadError as exc:
                upload_error: DriveUploadError | None = exc
            else:
                upload_error = None
        finally:
            prepared.cleanup()
        if upload_error is not None:
            exc = upload_error
            next_attempt_count = int(row["attempt_count"]) + 1
            retry_at = None
            status = "failed" if not exc.retryable else "pending_upload"
            fields: dict[str, object] = {
                "delivery_status": status,
                "last_error": str(exc),
                "next_attempt_at": retry_at,
                "attempt_count": next_attempt_count,
            }
            if exc.retryable:
                backoff_seconds = min(30 * (2 ** min(next_attempt_count - 1, 3)), 180)
                fields["next_attempt_at"] = (
                    (datetime.now(UTC) + timedelta(seconds=backoff_seconds))
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
            else:
                fields["drive_upload_session_uri"] = None
            self.ledger.update_inbound(event_id, **fields)
            return
        upload_ms = max(int((time.monotonic() - upload_started) * 1000), 0)
        self.ledger.update_inbound(
            event_id,
            google_drive_file_id=uploaded["file_id"],
            google_drive_web_view_link=uploaded["web_view_link"],
            drive_upload_session_uri=None,
            delivery_status="pending_webhook",
            next_attempt_at=None,
            last_error=None,
        )
        log_video_pipeline_stage(
            LOGGER,
            "pending_webhook",
            event_id=event_id,
            chat_name=str(row.get("chat_name") or ""),
            created_at=row.get("created_at"),
            duration_ms=upload_ms,
        )
        self._deliver_webhooks_safely()

    def _backoff_inbound(self, row: dict, *, status: str, error: str) -> None:
        retry_at = (
            (datetime.now(UTC) + timedelta(seconds=20))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        self.ledger.update_inbound(
            row["event_id"],
            delivery_status=status,
            last_error=error,
            next_attempt_at=retry_at,
            attempt_count=int(row.get("attempt_count") or 0) + 1,
        )

    def _promote_paired_private_video_leases(self) -> None:
        for status in ("pending_export", "pending_upload", "pending_webhook"):
            for row in self.ledger.due_inbound((status,), limit=50):
                if str(row.get("message_type") or "") != "video":
                    continue
                if bool(row.get("is_group")):
                    continue
                if not str(row.get("paired_text") or "").strip():
                    continue
                self.ledger.promote_task_lease_to_processing(str(row["event_id"]))

    def _deliver_webhooks_safely(self) -> None:
        try:
            self._deliver_webhooks()
        except Exception:
            LOGGER.exception("post-upload webhook dispatch failed")

    def _deliver_webhooks(self) -> None:
        with self._webhook_dispatch_lock:
            self._deliver_webhooks_locked()

    def _deliver_webhooks_locked(self) -> None:
        self._supersede_stale_texts_for_active_videos()
        self._promote_paired_private_video_leases()
        for row in self.ledger.due_inbound(("rate_limited",), limit=20):
            self.ledger.update_inbound(
                row["event_id"],
                delivery_status="pending_webhook",
                last_error=None,
                next_attempt_at=None,
            )
        processed: set[str] = set()
        for row in self.ledger.due_inbound(("pending_webhook",), limit=10):
            event_id = str(row["event_id"])
            if event_id in processed:
                continue
            message_type = str(row.get("message_type") or "")
            if message_type == "text":
                chat_name = str(row.get("chat_name") or "")
                sender = str(row.get("sender") or "")
                if is_ephemeral_group_identity(
                    is_group=bool(row.get("is_group")),
                    sender=sender,
                ):
                    processed.add(event_id)
                    self._deliver_text_turn(row, [row])
                    continue
                batch = self.ledger.pending_inbound_texts(
                    chat_name=chat_name,
                    sender=sender,
                )
                if not batch:
                    processed.add(event_id)
                    continue
                for item in batch:
                    processed.add(str(item["event_id"]))
                combined = coalesce_pending_text_rows(batch)
                self._deliver_text_turn(combined, batch)
                continue
            if message_type in NON_VIDEO_MEDIA_TYPES:
                processed.add(event_id)
                self._deliver_media_hint(row)
                continue
            processed.add(event_id)
            if message_type != "video":
                self.ledger.update_inbound(
                    event_id,
                    delivery_status="ignored",
                    last_error="not_a_video_task",
                )
                LOGGER.info(
                    "dropped inbound event_id=%s reason=not_a_video_task type=%s",
                    event_id[:12],
                    message_type,
                )
                continue
            try:
                self._deliver_webhook_row(row)
            except Exception:
                LOGGER.exception("webhook isolated failure event_id=%s", event_id[:12])
                self._backoff_inbound(
                    row, status="pending_webhook", error="webhook_isolated_failure"
                )

    def _deliver_text_turn(self, combined: dict, batch: list[dict]) -> None:
        try:
            self._deliver_text_turn_inner(combined, batch)
        except Exception:
            LOGGER.exception(
                "text turn isolated failure event_id=%s",
                str(combined.get("event_id") or "")[:12],
            )
            self._backoff_inbound(
                combined,
                status="pending_webhook",
                error="text_turn_isolated_failure",
            )

    def _deliver_text_turn_inner(self, combined: dict, batch: list[dict]) -> None:
        if self._maybe_cancel_active_task(combined, batch):
            return
        route = self.leases.route_follow_up_text(combined)
        if route == "companion":
            self._maybe_companion_reply(combined)
            self._sync_text_batch_from_primary(combined, batch)
            primary = self.ledger.get_inbound(str(combined["event_id"]))
            if (
                primary is not None
                and str(primary.get("delivery_status") or "") == "pending_webhook"
            ):
                LOGGER.info(
                    "companion text still pending event_id=%s reason=%s",
                    str(combined["event_id"])[:12],
                    primary.get("last_error") or "unhandled",
                )
            return
        if route == "wait_for_video":
            retry_at = (
                (datetime.now(UTC) + timedelta(seconds=15))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            self.ledger.mark_inbound_events(
                [str(item["event_id"]) for item in batch],
                delivery_status="pending_webhook",
                last_error="waiting_for_parent_video",
                next_attempt_at=retry_at,
            )
            LOGGER.info(
                "deferred video_follow_up event_id=%s reason=waiting_for_parent_video next_attempt_at=%s",
                str(combined["event_id"])[:12],
                retry_at,
            )
            return
        if route != "webhook" and route != "session":
            LOGGER.info(
                "dropped text turn event_id=%s reason=route_%s",
                str(combined["event_id"])[:12],
                route,
            )
            return
        if not self.settings.webhook_configured and not self.settings.worker_dispatch_enabled:
            return
        combined = dict(combined)
        combined["event_type"] = "video_follow_up"
        delivered = self._deliver_webhook_row(combined, mark_delivered=False)
        if delivered:
            self.ledger.mark_inbound_events(
                [str(item["event_id"]) for item in batch],
                delivery_status="delivered",
                last_error=None,
            )
            return
        primary = self.ledger.get_inbound(str(combined["event_id"]))
        if primary is None:
            return
        siblings = [
            str(item["event_id"])
            for item in batch
            if str(item["event_id"]) != str(combined["event_id"])
        ]
        if siblings:
            self.ledger.mark_inbound_events(
                siblings,
                delivery_status=str(primary["delivery_status"]),
                last_error=primary.get("last_error"),
                next_attempt_at=primary.get("next_attempt_at"),
            )

    def _astra_dispatch_payload(self, row: dict) -> dict:
        payload = event_payload(row, gpt_project_name=self.settings.gpt_project_name)
        payload["delivery_status"] = "delivered"
        if str(row.get("message_type") or "") == "video":
            payload["event_type"] = "video_task_created"
        elif str(row.get("event_type") or "") == "video_follow_up":
            payload["event_type"] = "video_follow_up"
        payload.update(self.leases.webhook_fields_for_event(row))
        return payload

    def _mark_dispatch_delivered(self, row: dict, *, mark_delivered: bool) -> None:
        if mark_delivered:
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

    def _enqueue_astra_worker_task(
        self, row: dict, payload: dict, *, mark_delivered: bool = True
    ) -> bool:
        try:
            _outcome, _queued = self.worker_queue.enqueue_task(payload)
        except ValueError as exc:
            self._backoff_inbound(row, status="pending_webhook", error=str(exc))
            return False
        except Exception:
            LOGGER.exception(
                "worker enqueue isolated failure event_id=%s",
                str(row.get("event_id") or "")[:12],
            )
            self._backoff_inbound(
                row, status="pending_webhook", error="worker_enqueue_isolated_failure"
            )
            return False
        self._mark_dispatch_delivered(row, mark_delivered=mark_delivered)
        LOGGER.info(
            "enqueued astra worker task event_id=%s task_id=%s chat=%s",
            str(row.get("event_id") or "")[:12],
            str(payload.get("task_id") or "")[:12],
            payload.get("chat_name"),
        )
        log_video_pipeline_stage(
            LOGGER,
            "enqueued",
            event_id=str(row.get("event_id") or ""),
            chat_name=str(payload.get("chat_name") or ""),
            created_at=row.get("created_at"),
            extra={"task_id": str(payload.get("task_id") or "")[:12]},
        )
        return True

    def _deliver_webhook_row(self, row: dict, *, mark_delivered: bool = True) -> bool:
        if (
            mark_delivered
            and str(row.get("message_type") or "") == "video"
            and self._try_local_fast_path(row)
        ):
            # Covers videos that skipped pending_upload (Drive disabled).
            return True
        payload = self._astra_dispatch_payload(row)
        if self.settings.worker_dispatch_enabled and astra_task_eligible(payload):
            return self._enqueue_astra_worker_task(row, payload, mark_delivered=mark_delivered)
        if not self.settings.webhook_configured:
            return False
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
            return False
        self._mark_dispatch_delivered(row, mark_delivered=mark_delivered)
        return True

    def _sync_text_batch_from_primary(self, combined: dict, batch: list[dict]) -> None:
        primary = self.ledger.get_inbound(str(combined["event_id"]))
        if primary is None:
            return
        status = str(primary.get("delivery_status") or "")
        if status not in {"delivered", "ignored", "consumed", "rate_limited"}:
            return
        siblings = [
            str(item["event_id"])
            for item in batch
            if str(item["event_id"]) != str(combined["event_id"])
        ]
        if siblings:
            self.ledger.mark_inbound_events(
                siblings,
                delivery_status=status,
                last_error=primary.get("last_error"),
            )

    def _supersede_stale_texts_for_active_videos(self) -> None:
        seen: set[tuple[str, str]] = set()
        for row in self.ledger.pending_inbound_texts():
            chat_name = str(row.get("chat_name") or "")
            sender = str(row.get("sender") or "")
            if is_ephemeral_group_identity(
                is_group=bool(row.get("is_group")),
                sender=sender,
            ):
                continue
            key = (chat_name, sender)
            if key in seen:
                continue
            seen.add(key)
            video_received_at = self._active_video_received_at(chat_name, sender)
            if not video_received_at:
                continue
            self.ledger.supersede_pending_texts_before(
                chat_name=chat_name,
                sender=sender,
                received_at=video_received_at,
            )

    def _active_video_received_at(self, chat_name: str, sender: str) -> str | None:
        lease = self.ledger.get_active_task_lease(chat_name=chat_name, sender=sender)
        event_id = str(lease["event_id"]) if lease is not None else ""
        if not event_id:
            session = self.ledger.get_active_video_session(chat_name=chat_name, sender=sender)
            if session is None:
                return None
            event_id = str(session.get("event_id") or "")
        if not event_id:
            return None
        video = self.ledger.get_inbound(event_id)
        if video is None:
            return None
        return str(video.get("received_at") or "") or None

    def _maybe_cancel_active_task(self, combined: dict, batch: list[dict]) -> bool:
        text = str(combined.get("text") or "").strip()
        if not is_cancel_phrase(text, self.settings.mention_names):
            return False
        chat_name = str(combined.get("chat_name") or "")
        sender = str(combined.get("sender") or "")
        if is_ephemeral_group_identity(
            is_group=bool(combined.get("is_group")),
            sender=sender,
        ):
            return False
        task = self.ledger.get_active_task_lease(chat_name=chat_name, sender=sender)
        if task is None:
            return False
        self.ledger.expire_task_lease(str(task["task_id"]), reason="user_cancelled")
        self.ledger.close_video_session_for_event(str(task["event_id"]))
        cancel_message = format_group_reply_text(
            brief_reply(TASK_CANCELLED_REPLY),
            is_group=bool(combined.get("is_group")),
            sender=sender,
            chat_name=chat_name,
        )
        self.replies.enqueue(
            receiver=chat_name,
            messages=[cancel_message],
            device_name=self.settings.device_name,
            idempotency_key=f"cancel:{combined['event_id']}",
        )
        self.ledger.mark_inbound_events(
            [str(item["event_id"]) for item in batch],
            delivery_status="delivered",
            last_error="user_cancelled",
        )
        LOGGER.info(
            "cancelled video task task_id=%s chat=%s sender=%s",
            str(task["task_id"])[:12],
            chat_name,
            sender,
        )
        return True

    def _deliver_media_hint(self, row: dict) -> None:
        message_type = str(row.get("message_type") or "")
        chat_name = str(row.get("chat_name") or "")
        is_group = bool(row.get("is_group"))
        mentioned = bool(row.get("mentioned_bot"))
        if is_group and not mentioned:
            self.ledger.update_inbound(
                row["event_id"],
                delivery_status="ignored",
                last_error="group_media_without_mention",
            )
            LOGGER.info(
                "dropped inbound event_id=%s reason=group_media_without_mention type=%s",
                str(row["event_id"])[:12],
                message_type,
            )
            return
        hint = MEDIA_HINT_REPLIES.get(message_type, MEDIA_HINT_REPLIES["file"])
        hint_message = format_group_reply_text(
            brief_reply(hint),
            is_group=bool(row.get("is_group")),
            sender=str(row.get("sender") or ""),
            chat_name=chat_name,
        )
        status, _payload = self.replies.enqueue(
            receiver=chat_name,
            messages=[hint_message],
            device_name=self.settings.device_name,
            idempotency_key=f"media-hint:{row['event_id']}",
        )
        if status in {200, 202}:
            self.ledger.update_inbound(
                row["event_id"],
                delivery_status="delivered",
                last_error=None,
            )
            LOGGER.info(
                "replied media hint event_id=%s type=%s chat=%s",
                str(row["event_id"])[:12],
                message_type,
                chat_name,
            )
            return
        LOGGER.info(
            "media hint enqueue failed event_id=%s type=%s status=%s",
            str(row["event_id"])[:12],
            message_type,
            status,
        )

    def _maybe_companion_reply(self, row: dict) -> bool:
        if str(row.get("message_type") or "") != "text":
            return False
        chat_name = str(row.get("chat_name") or "")
        sender = str(row.get("sender") or "")
        is_group = bool(row.get("is_group"))
        if is_group:
            self.ledger.update_inbound(
                row["event_id"],
                delivery_status="delivered",
                last_error="group_companion_disabled",
            )
            LOGGER.info(
                "suppressed group companion reply event_id=%s chat=%s",
                str(row["event_id"])[:12],
                chat_name,
            )
            return True
        ephemeral = is_ephemeral_group_identity(is_group=is_group, sender=sender)
        if not ephemeral and self.ledger.get_active_task_lease(chat_name=chat_name, sender=sender):
            return False
        if not ephemeral and self.ledger.has_active_video_session(
            chat_name=chat_name, sender=sender
        ):
            latest = self.ledger.get_latest_task_lease(chat_name=chat_name, sender=sender)
            if latest is None:
                return False
        text = str(row.get("text") or "")
        context_key = desk_context_key(
            chat_name=chat_name,
            is_group=is_group,
            sender=sender,
        )
        allowed = True
        if not ephemeral:
            allowed = self.ledger.companion_allowed(
                context_key,
                cooldown_seconds=self.settings.companion_cooldown_seconds,
                hourly_limit=self.settings.companion_hourly_limit,
            )
        if not allowed:
            retry_at = (
                (datetime.now(UTC) + timedelta(seconds=self.settings.companion_cooldown_seconds))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            self.ledger.update_inbound(
                row["event_id"],
                delivery_status="rate_limited",
                last_error="companion_rate_limited",
                next_attempt_at=retry_at,
            )
            LOGGER.info(
                "rate-limited companion event_id=%s chat=%s next_attempt_at=%s",
                str(row["event_id"])[:12],
                chat_name,
                retry_at,
            )
            return True
        history = [] if ephemeral else self.ledger.companion_history(context_key)
        reply = None
        if self.settings.companion_enabled:
            reply = self.companion.reply(text, history=history, group=is_group)
        if not reply:
            reply = COMPANION_FALLBACK_REPLY
        companion_message = format_group_reply_text(
            brief_reply(reply),
            is_group=is_group,
            sender=sender,
            chat_name=chat_name,
        )
        status, _payload = self.replies.enqueue(
            receiver=chat_name,
            messages=[companion_message],
            device_name=self.settings.device_name,
            idempotency_key=f"companion:{row['event_id']}",
        )
        if status in {200, 202}:
            if not ephemeral:
                self.ledger.record_companion_reply(context_key, reply)
                self.ledger.append_companion_history(context_key, role="user", text=text)
                self.ledger.append_companion_history(context_key, role="assistant", text=reply)
            self.ledger.update_inbound(
                row["event_id"],
                delivery_status="delivered",
                last_error=None,
            )
            LOGGER.info(
                "companion replied event_id=%s chat=%s context=%s",
                str(row["event_id"])[:12],
                chat_name,
                context_key,
            )
            return True
        LOGGER.info(
            "companion enqueue failed event_id=%s status=%s",
            str(row["event_id"])[:12],
            status,
        )
        return True
