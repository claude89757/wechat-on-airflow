"""POST inbound events to Grok Bot with optional Bearer/HMAC auth and backoff."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import requests

from wechat_bridge.http import outbound_session

LOGGER = logging.getLogger(__name__)
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class WebhookError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


def sign_body(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def webhook_headers(
    secret: str,
    body: bytes,
    *,
    timestamp: str | None = None,
    idempotency_key: str = "",
) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    cleaned_key = (idempotency_key or "").strip()
    if cleaned_key:
        headers["X-Idempotency-Key"] = cleaned_key
    if not secret:
        return headers
    stamp = timestamp or str(int(time.time()))
    headers["Authorization"] = f"Bearer {secret}"
    headers["X-Wechat-Bridge-Timestamp"] = stamp
    headers["X-Wechat-Bridge-Signature"] = sign_body(secret, stamp, body)
    return headers


def encode_payload(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def post_event(
    url: str,
    payload: dict[str, Any],
    *,
    secret: str = "",
    timeout: float = 20.0,
    session: requests.Session | None = None,
) -> None:
    body = encode_payload(payload)
    client = session or outbound_session()
    try:
        response = client.post(
            url,
            data=body,
            headers=webhook_headers(
                secret,
                body,
                idempotency_key=str(payload.get("event_id") or ""),
            ),
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise WebhookError(type(exc).__name__, retryable=True) from exc
    if response.status_code in RETRYABLE_STATUS or response.status_code >= 500:
        raise WebhookError("webhook_unavailable", retryable=True, status_code=response.status_code)
    if response.status_code >= 400:
        raise WebhookError("webhook_rejected", retryable=False, status_code=response.status_code)
    LOGGER.info("delivered inbound event_id=%s", str(payload.get("event_id", ""))[:12])


def deliver_with_retry(
    url: str,
    payload: dict[str, Any],
    *,
    secret: str = "",
    attempts: int = 6,
    timeout: float = 20.0,
    session: requests.Session | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> None:
    delay = 1.0
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            post_event(url, payload, secret=secret, timeout=timeout, session=session)
            return
        except WebhookError as exc:
            last_error = exc
            LOGGER.warning(
                "webhook attempt %s failed retryable=%s status=%s",
                attempt,
                exc.retryable,
                exc.status_code,
            )
            if not exc.retryable or attempt == attempts:
                raise
            sleeper(delay)
            delay = min(delay * 2, 30.0)
    raise WebhookError(str(last_error or "webhook_failed"), retryable=True)
