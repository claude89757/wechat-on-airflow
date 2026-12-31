"""Webhook signing, payload delivery, and exponential backoff retries."""

import hashlib
import hmac

import pytest
import requests

from wechat_bridge.webhook import (
    WebhookError,
    deliver_with_retry,
    encode_payload,
    sign_body,
    webhook_headers,
)


class FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


class FakeSession:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def post(self, url, data, headers, timeout):
        self.calls.append({"url": url, "data": data, "headers": headers, "timeout": timeout})
        status = self.statuses.pop(0)
        if isinstance(status, Exception):
            raise status
        return FakeResponse(status)


def test_webhook_headers_include_bearer_and_hmac():
    payload = {
        "event_id": "abc",
        "chat_name": "Zacks",
        "sender": "Zacks",
        "message_type": "text",
        "text": "hi",
        "received_at": "2026-12-30T06:00:00Z",
        "local_file_path": None,
        "google_drive_file_id": None,
        "google_drive_web_view_link": None,
        "delivery_status": "delivered",
    }
    body = encode_payload(payload)
    headers = webhook_headers("secret", body, timestamp="1710000000")
    expected = hmac.new(b"secret", b"1710000000." + body, hashlib.sha256).hexdigest()
    assert headers["Authorization"] == "Bearer secret"
    assert headers["X-Wechat-Bridge-Signature"] == f"sha256={expected}"
    assert headers["X-Wechat-Bridge-Signature"] == sign_body("secret", "1710000000", body)
    keyed = webhook_headers("secret", body, timestamp="1710000000", idempotency_key="abc")
    assert keyed["X-Idempotency-Key"] == "abc"
    assert b'"message_type":"text"' in body


def test_webhook_retries_transient_failures_then_succeeds():
    session = FakeSession([503, requests.ConnectTimeout(), 200])
    sleeps = []
    deliver_with_retry(
        "https://example.invalid/hook",
        {"event_id": "abc", "message_type": "video"},
        secret="secret",
        attempts=4,
        session=session,
        sleeper=sleeps.append,
    )
    assert len(session.calls) == 3
    assert sleeps == [1.0, 2.0]
    assert session.calls[0]["headers"]["Authorization"] == "Bearer secret"
    assert session.calls[0]["headers"]["X-Idempotency-Key"] == "abc"


def test_webhook_does_not_retry_permanent_rejection():
    session = FakeSession([401])
    with pytest.raises(WebhookError) as raised:
        deliver_with_retry(
            "https://example.invalid/hook",
            {"event_id": "abc"},
            secret="secret",
            attempts=4,
            session=session,
            sleeper=lambda _delay: None,
        )
    assert raised.value.retryable is False
    assert len(session.calls) == 1
