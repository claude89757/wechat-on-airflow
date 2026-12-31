"""One-time short-TTL task leases for public GPT video callbacks."""

from __future__ import annotations

import logging
import secrets
from typing import Any
from urllib.parse import quote

from wechat_bridge.ledger import BridgeLedger, hash_lease_token, utc_now
from wechat_bridge.matching import is_ephemeral_group_identity
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_callback import VideoCallbackService, callback_idempotency_key

LOGGER = logging.getLogger(__name__)
ACTIVE_TASK_STATES = frozenset({"awaiting_option", "processing"})
TERMINAL_TASK_STATES = frozenset({"completed", "expired"})


def callback_path_for_token(token: str) -> str:
    return f"/v1/wechat/video-callback/{quote(token, safe='-._~')}"


def callback_url_for_token(public_base_url: str, token: str) -> str | None:
    base = (public_base_url or "").strip().rstrip("/")
    if not base:
        return None
    return f"{base}{callback_path_for_token(token)}"


def lease_webhook_fields(
    *,
    task: dict[str, Any],
    token: str | None,
    public_base_url: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "task_id": task["task_id"],
        "task_state": task["state"],
        "task_turn_count": int(task["turn_count"]),
        "task_max_turns": int(task["max_turns"]),
        "task_lease_expires_at": task["expires_at"],
        "task_lease_token": token,
        "callback_path": callback_path_for_token(token) if token else None,
        "callback_url": callback_url_for_token(public_base_url, token) if token else None,
    }
    return payload


class TaskLeaseService:
    def __init__(
        self,
        settings: BridgeSettings,
        ledger: BridgeLedger,
        callbacks: VideoCallbackService,
    ):
        self.settings = settings
        self.ledger = ledger
        self.callbacks = callbacks

    def issue_for_admitted_video(self, row: dict[str, Any]) -> dict[str, Any]:
        instruction = str(row.get("paired_text") or "").strip()
        state = "processing" if instruction else "awaiting_option"
        task, token = self.ledger.issue_task_lease(
            chat_name=str(row["chat_name"]),
            sender=str(row["sender"]),
            event_id=str(row["event_id"]),
            ttl_seconds=self.settings.task_lease_ttl_seconds,
            max_turns=self.settings.task_max_turns,
            state=state,
        )
        LOGGER.info(
            "issued task lease task_id=%s chat=%s state=%s",
            str(task["task_id"])[:12],
            task["chat_name"],
            task["state"],
        )
        issued = dict(task)
        issued["task_lease_token"] = token
        return issued

    def mint(
        self,
        *,
        chat_name: str,
        sender: str,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        task, token = self.ledger.issue_task_lease(
            chat_name=chat_name,
            sender=sender,
            event_id=event_id or f"admin:{utc_now()}:{secrets.token_hex(8)}",
            ttl_seconds=self.settings.task_lease_ttl_seconds,
            max_turns=self.settings.task_max_turns,
            state="processing",
            replace_existing=True,
        )
        self.ledger.open_video_session(
            chat_name=chat_name,
            sender=sender,
            event_id=str(task["event_id"]),
            ttl_seconds=self.settings.video_session_ttl_seconds,
        )
        return {
            "success": True,
            "task_id": task["task_id"],
            "chat_name": task["chat_name"],
            "sender": task["sender"],
            "state": task["state"],
            "task_lease_token": token,
            "task_lease_expires_at": task["expires_at"],
            "callback_path": callback_path_for_token(token),
            "callback_url": callback_url_for_token(self.settings.public_base_url, token),
        }

    def webhook_fields_for_event(self, row: dict[str, Any]) -> dict[str, Any]:
        self.ledger.expire_stale_task_leases()
        message_type = str(row.get("message_type") or "")
        if message_type == "video":
            task = self.ledger.get_task_lease_by_event(str(row["event_id"]))
        else:
            task = self.ledger.get_active_task_lease(
                chat_name=str(row.get("chat_name") or ""),
                sender=str(row.get("sender") or ""),
            )
        if task is None:
            return {}
        token = self.ledger.issued_lease_token(str(task["task_id"]))
        if token is None and message_type == "video" and str(task["state"]) in ACTIVE_TASK_STATES:
            task, token = self.ledger.rotate_task_lease_token(str(task["task_id"]))
        return lease_webhook_fields(
            task=task,
            token=token,
            public_base_url=self.settings.public_base_url,
        )

    def _parent_video_readiness(self, event_id: str) -> str:
        """Return 'ready', 'pending', or 'invalid' for a parent video event."""
        if not event_id:
            return "invalid"
        parent = self.ledger.get_inbound(event_id)
        if parent is None:
            # Admin-minted or synthetic task leases/sessions have no inbound_events row.
            return "ready"
        if str(parent.get("message_type") or "") != "video":
            return "ready"
        status = str(parent.get("delivery_status") or "")
        if status in {"pending_export", "pending_pair", "pending_upload"}:
            return "pending"
        if status in {"export_failed", "quota_blocked", "ignored", "failed"}:
            return "invalid"
        if (
            self.settings.drive_configured
            and self.settings.worker_dispatch_enabled
            and not str(parent.get("google_drive_file_id") or "").strip()
        ):
            return "pending"
        return "ready"

    def route_follow_up_text(self, row: dict[str, Any]) -> str:
        """Return webhook, companion, session, or wait_for_video for a follow-up text event."""
        self.ledger.expire_stale_task_leases()
        chat_name = str(row.get("chat_name") or "")
        sender = str(row.get("sender") or "")
        event_id = str(row.get("event_id") or "")
        if is_ephemeral_group_identity(
            is_group=bool(row.get("is_group")),
            sender=sender,
        ):
            return "companion"
        task = self.ledger.get_active_task_lease(chat_name=chat_name, sender=sender)
        if task is None:
            session = self.ledger.get_active_video_session(chat_name=chat_name, sender=sender)
            if session is not None:
                latest = self.ledger.get_latest_task_lease(chat_name=chat_name, sender=sender)
                if latest is None:
                    readiness = self._parent_video_readiness(str(session.get("event_id") or ""))
                    if readiness == "ready":
                        return "session"
                    if readiness == "pending":
                        return "wait_for_video"
                    self.ledger.close_video_session_for_event(str(session.get("event_id") or ""))
            return "companion"
        readiness = self._parent_video_readiness(str(task.get("event_id") or ""))
        if readiness == "pending":
            return "wait_for_video"
        if readiness == "invalid":
            self.ledger.expire_task_lease(str(task["task_id"]), reason="parent_video_unavailable")
            self.ledger.close_video_session_for_event(str(task["event_id"]))
            return "companion"
        if str(task.get("last_turn_event_id") or "") == event_id:
            return "webhook"
        if int(task["turn_count"]) >= int(task["max_turns"]):
            self.ledger.expire_task_lease(str(task["task_id"]), reason="max_turns")
            self.ledger.close_video_session_for_event(str(task["event_id"]))
            return "companion"
        self.ledger.record_task_follow_up(str(task["task_id"]), event_id=event_id)
        return "webhook"

    def handle_callback(
        self,
        lease_token: str,
        *,
        file_id: str,
        caption: str | None = None,
        filename: str | None = None,
        idempotency_key: str | None = None,
        receiver: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        token = (lease_token or "").strip()
        if not token:
            return 404, {
                "success": False,
                "error": "lease_not_found",
                "message": "task lease token is missing",
            }
        token_hash = hash_lease_token(token)
        peeked = self.ledger.get_task_lease_by_token_hash(token_hash)
        if peeked is None:
            return 404, {
                "success": False,
                "error": "lease_not_found",
                "message": "task lease token is unknown",
            }
        bound_receiver = str(peeked["chat_name"])
        if receiver and receiver.strip() and receiver.strip() != bound_receiver:
            return 403, {
                "success": False,
                "error": "receiver_mismatch",
                "message": "receiver does not match the lease",
            }
        key = callback_idempotency_key(
            receiver=bound_receiver,
            file_id=file_id,
            idempotency_key=idempotency_key,
        )
        reserved = self.ledger.reserve_task_lease(token_hash, idempotency_key=key)
        outcome = reserved[0]
        task = reserved[1]
        if outcome == "missing":
            return 404, {
                "success": False,
                "error": "lease_not_found",
                "message": "task lease token is unknown",
            }
        if outcome == "expired":
            return 410, {
                "success": False,
                "error": "lease_expired",
                "message": "task lease is expired or already used",
            }
        if outcome == "replay":
            status, payload = self.callbacks.enqueue(
                receiver=bound_receiver,
                file_id=file_id,
                caption=caption,
                filename=filename,
                idempotency_key=key,
            )
            return status, payload
        if outcome == "busy":
            return 202, {
                "success": False,
                "queued": True,
                "error": "lease_in_flight",
                "message": "task lease callback is already in progress",
                "safe_to_retry": True,
            }
        status, payload = self.callbacks.enqueue(
            receiver=bound_receiver,
            file_id=file_id,
            caption=caption,
            filename=filename,
            idempotency_key=key,
            task_id=str(task["task_id"]),
            sender=str(task["sender"]),
        )
        if status == 200:
            self.ledger.consume_task_lease(
                str(task["task_id"]),
                idempotency_key=key,
            )
            self.ledger.close_video_session_for_task(str(task["task_id"]))
            self.ledger.forget_issued_lease_token(str(task["task_id"]))
            return status, payload
        if status == 202:
            self.ledger.release_task_lease_reservation(str(task["task_id"]))
            return status, payload
        if payload.get("error") == "submission_unknown":
            self.ledger.consume_task_lease(
                str(task["task_id"]),
                idempotency_key=key,
            )
            self.ledger.close_video_session_for_task(str(task["task_id"]))
            self.ledger.forget_issued_lease_token(str(task["task_id"]))
            return status, payload
        self.ledger.release_task_lease_reservation(str(task["task_id"]))
        return status, payload
