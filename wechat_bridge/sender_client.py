"""Call the existing unauthenticated Sender without changing its HTTP contract."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

from wechat_bridge.http import session_for_url

LOGGER = logging.getLogger(__name__)
SAFE_RETRY_ERRORS = {
    "device_busy",
    "device_not_ready",
    "service_misconfigured",
    "ledger_unavailable",
}


def sender_origin(send_url: str) -> str:
    parsed = urlsplit(send_url)
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def payload_hash(device_name: str, receiver: str, messages: list[str]) -> str:
    canonical = json.dumps(
        {"device": device_name, "receiver": receiver, "messages": messages},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class SenderClient:
    def __init__(
        self, send_url: str, *, timeout: float = 210.0, session: requests.Session | None = None
    ):
        self.send_url = send_url
        self.timeout = timeout
        self.session = session or session_for_url(send_url)

    def send(
        self,
        *,
        receiver: str,
        messages: list[str],
        device_name: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        try:
            response = self.session.post(
                self.send_url,
                json={
                    "receiver": receiver,
                    "messages": messages,
                    "device_name": device_name,
                    "idempotency_key": idempotency_key,
                },
                timeout=self.timeout,
            )
        except requests.ConnectTimeout:
            return {
                "success": False,
                "error": "connection_timeout_before_submission",
                "safe_to_retry": True,
                "submission_state": "not_submitted",
            }
        except requests.RequestException as exc:
            return {
                "success": False,
                "error": type(exc).__name__,
                "safe_to_retry": False,
                "submission_state": "submission_unknown",
            }
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        payload.setdefault("http_status", response.status_code)
        if response.status_code == 200 and payload.get("success") is True:
            payload["safe_to_retry"] = False
            payload["submission_state"] = "sent"
            return payload
        error = str(payload.get("error") or "sender_result_unknown")
        if error in SAFE_RETRY_ERRORS or (
            payload.get("safe_to_retry") is True
            and payload.get("submission_state") == "not_submitted"
        ):
            payload["safe_to_retry"] = True
            payload["submission_state"] = "not_submitted"
            payload["error"] = error
            return payload
        payload["success"] = False
        payload["error"] = error
        payload["safe_to_retry"] = False
        payload["submission_state"] = "submission_unknown"
        return payload

    def status(self, idempotency_key: str, payload_hash_value: str) -> dict[str, Any]:
        origin = sender_origin(self.send_url)
        try:
            response = self.session.post(
                f"{origin}/v1/wechat/status",
                json={"idempotency_key": idempotency_key, "payload_hash": payload_hash_value},
                timeout=5,
            )
            body = response.json()
            return body if isinstance(body, dict) else {"status": "not_found"}
        except (requests.RequestException, ValueError):
            return {"status": "unavailable"}
