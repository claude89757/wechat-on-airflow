"""Generic durable reply queue. Unknown sender outcomes are never replayed."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from wechat_bridge.ledger import VIDEO_PROGRESS_SUFFIX, BridgeLedger, payload_hash
from wechat_bridge.sender_client import SenderClient
from wechat_bridge.sender_client import payload_hash as sender_payload_hash
from wechat_bridge.settings import video_progress_updates_enabled

LOGGER = logging.getLogger(__name__)


def reply_request_hash(receiver: str, messages: list[str], device_name: str) -> str:
    return payload_hash({"receiver": receiver, "messages": messages, "device_name": device_name})


class ReplyService:
    def __init__(self, ledger: BridgeLedger, sender: SenderClient, default_device: str):
        self.ledger = ledger
        self.sender = sender
        self.default_device = default_device

    def enqueue(
        self,
        *,
        receiver: str,
        messages: list[str],
        device_name: str | None,
        idempotency_key: str,
    ) -> tuple[int, dict[str, Any]]:
        device = (device_name or self.default_device).strip()
        digest = reply_request_hash(receiver, messages, device)
        status, row = self.ledger.claim_reply(
            idempotency_key=idempotency_key,
            payload_hash_value=digest,
            receiver=receiver,
            messages=messages,
            device_name=device,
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
            return 200, result
        if status == "submission_unknown":
            return 409, {
                "success": False,
                "error": "submission_unknown",
                "message": "previous UI outcome requires reconciliation",
            }
        if status == "failed":
            result = json.loads(row["result_json"]) if row.get("result_json") else {}
            return 409, {
                "success": False,
                "error": result.get("error") or "reply_failed",
                "message": "previous reply failed permanently",
            }
        dispatched = self.dispatch(idempotency_key)
        if dispatched.get("success") is True:
            return 200, dispatched
        if dispatched.get("queued") or dispatched.get("error") in {
            "device_busy",
            "device_not_ready",
            "ledger_unavailable",
        }:
            return 202, dispatched
        return 409, dispatched

    def enqueue_or_get(
        self,
        *,
        receiver: str,
        messages: list[str],
        device_name: str | None,
        idempotency_key: str,
        progress_event_id: str | None = None,
        progress_task_id: str | None = None,
        worker_queue_path: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist a reply for the background dispatcher without sending it now."""
        device = (device_name or self.default_device).strip()
        digest = reply_request_hash(receiver, messages, device)
        if (
            progress_event_id is not None
            and progress_task_id is not None
            and worker_queue_path is not None
        ):
            return self.ledger.enqueue_video_progress(
                event_id=progress_event_id,
                task_id=progress_task_id,
                worker_queue_path=worker_queue_path,
                idempotency_key=idempotency_key,
                payload_hash_value=digest,
                receiver=receiver,
                messages=messages,
                device_name=device,
            )
        status, row = self.ledger.claim_reply(
            idempotency_key=idempotency_key,
            payload_hash_value=digest,
            receiver=receiver,
            messages=messages,
            device_name=device,
        )
        if status == "conflict":
            raise ValueError("idempotency key has a different payload")
        return row

    def record_sent(
        self,
        *,
        receiver: str,
        messages: list[str],
        device_name: str | None,
        idempotency_key: str,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        device = (device_name or self.default_device).strip()
        digest = reply_request_hash(receiver, messages, device)
        status, row = self.ledger.claim_reply(
            idempotency_key=idempotency_key,
            payload_hash_value=digest,
            receiver=receiver,
            messages=messages,
            device_name=device,
        )
        if status == "sent":
            payload = (
                json.loads(row["result_json"]) if row.get("result_json") else {"success": True}
            )
            payload["replayed"] = True
            return payload
        if status == "conflict":
            return {
                "success": False,
                "error": "idempotency_conflict",
                "message": "idempotency key has a different payload",
            }
        sent_result = dict(result or {"success": True, "sent_count": len(messages)})
        sent_result.setdefault("success", True)
        sent_result.setdefault("sent_count", len(messages))
        stored = self.ledger.mark_reply(idempotency_key, "sent", result=sent_result)
        return json.loads(stored["result_json"]) if stored.get("result_json") else sent_result

    def dispatch_due(self) -> None:
        for row in self.ledger.due_replies():
            try:
                self.dispatch(row["idempotency_key"])
            except Exception:
                LOGGER.exception(
                    "reply dispatch isolated failure key=%s",
                    str(row.get("idempotency_key") or "")[:12],
                )

    def dispatch(self, idempotency_key: str) -> dict[str, Any]:
        progress = None
        if idempotency_key.endswith(VIDEO_PROGRESS_SUFFIX) and isinstance(
            self.ledger, BridgeLedger
        ):
            progress = self.ledger.get_video_progress(idempotency_key)
        if progress is not None:
            pending = self.ledger.get_reply(idempotency_key)
            if pending is not None and pending["status"] in {"queued", "not_submitted"}:
                ack_key = f"video-ack:{progress['event_id']}"
                ack = self.ledger.get_reply(ack_key)
                now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                if (
                    ack is not None
                    and ack["status"] in {"queued", "not_submitted"}
                    and (not ack.get("next_attempt_at") or str(ack["next_attempt_at"]) <= now)
                ):
                    self.dispatch(ack_key)
        row = self.ledger.begin_reply_dispatch(idempotency_key)
        if row is None:
            return {"success": False, "error": "not_found"}
        if row["status"] == "sent":
            result = json.loads(row["result_json"]) if row.get("result_json") else {"success": True}
            result["replayed"] = True
            return result
        if row["status"] == "submission_unknown":
            reconciled = self._reconcile(row)
            if reconciled is not None:
                return reconciled
            return {
                "success": False,
                "error": "submission_unknown",
                "message": "previous UI outcome requires reconciliation",
            }
        if row["status"] not in {"dispatching", "queued", "not_submitted"}:
            return {
                "success": False,
                "error": row["status"],
                "queued": row["status"] in {"queued", "not_submitted"},
            }
        if progress is not None:
            blocked = self.ledger.check_video_progress(
                idempotency_key, enabled=video_progress_updates_enabled()
            )
            if blocked is not None:
                return blocked
        messages = json.loads(row["messages_json"])
        sender_hash = sender_payload_hash(row["device_name"], row["receiver"], messages)
        result = self.sender.send(
            receiver=row["receiver"],
            messages=messages,
            device_name=row["device_name"],
            idempotency_key=idempotency_key,
        )
        if result.get("success") is True:
            stored = self.ledger.mark_reply(idempotency_key, "sent", result=result)
            payload = json.loads(stored["result_json"]) if stored.get("result_json") else result
            payload["success"] = True
            return payload
        if result.get("safe_to_retry") is True:
            retry_delay = 0 if str(result.get("error") or "") == "device_busy" else 15
            retry_at = (datetime.now(UTC) + timedelta(seconds=retry_delay)).replace(microsecond=0)
            self.ledger.mark_reply(
                idempotency_key,
                "not_submitted",
                result=result,
                error=str(result.get("error") or "not_submitted"),
                retry_at=retry_at.isoformat().replace("+00:00", "Z"),
            )
            return {
                "success": False,
                "queued": True,
                "error": result.get("error") or "not_submitted",
                "safe_to_retry": True,
            }
        self.ledger.mark_reply(
            idempotency_key,
            "submission_unknown",
            result=result,
            error=str(result.get("error") or "submission_unknown"),
        )
        LOGGER.warning("reply outcome unknown key=%s", idempotency_key[:12])
        _ = sender_hash
        return {
            "success": False,
            "error": "submission_unknown",
            "message": "sender outcome requires reconciliation",
        }

    def _reconcile(self, row: dict[str, Any]) -> dict[str, Any] | None:
        messages = json.loads(row["messages_json"])
        digest = sender_payload_hash(row["device_name"], row["receiver"], messages)
        evidence = self.sender.status(row["idempotency_key"], digest)
        if evidence.get("confirmed") is True:
            result = {
                "success": True,
                "sent_count": evidence.get("sent_count") or len(messages),
                "reconciled": True,
            }
            self.ledger.mark_reply(row["idempotency_key"], "sent", result=result)
            return result
        return None
