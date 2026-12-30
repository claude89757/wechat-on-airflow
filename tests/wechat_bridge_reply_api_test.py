"""Authenticated generic replies stay idempotent and never replay unknown sends."""

import os
from unittest.mock import patch

from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings


class FakeSender:
    def __init__(self):
        self.calls = []
        self.status_calls = []
        self.result = {
            "success": True,
            "sent_count": 1,
            "receiver": "Zacks",
            "device_name": "phone",
        }
        self.status_result = {"status": "not_found"}

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return dict(self.result)

    def status(self, idempotency_key, payload_hash_value):
        self.status_calls.append((idempotency_key, payload_hash_value))
        return dict(self.status_result)


def _client(tmp_path, sender):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Zacks",
    }
    patcher = patch.dict(os.environ, env, clear=False)
    patcher.start()
    settings = load_settings()
    ledger = BridgeLedger(settings.ledger_path)
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=ReplyService(ledger, sender, "phone"),
    )
    bridge_app.RUNTIME = runtime
    client = TestClient(bridge_app.app)
    return client, patcher, sender


def test_reply_requires_bearer_token(tmp_path):
    client, patcher, sender = _client(tmp_path, FakeSender())
    try:
        denied = client.post(
            "/v1/wechat/reply",
            json={
                "receiver": "Zacks",
                "messages": ["hello"],
                "idempotency_key": "k1",
            },
        )
        assert denied.status_code == 401
        assert sender.calls == []
        allowed = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json={
                "receiver": "Zacks",
                "messages": ["hello"],
                "idempotency_key": "k1",
            },
        )
        assert allowed.status_code == 200
        assert allowed.json()["success"] is True
        assert len(sender.calls) == 1
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_reply_idempotency_replays_success_and_rejects_conflict(tmp_path):
    sender = FakeSender()
    client, patcher, sender = _client(tmp_path, sender)
    payload = {
        "receiver": "Zacks",
        "messages": ["hello"],
        "device_name": "phone",
        "idempotency_key": "stable-key",
    }
    try:
        first = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json=payload,
        )
        second = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json=payload,
        )
        conflict = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json={**payload, "messages": ["different"]},
        )
        assert first.status_code == 200
        assert second.status_code == 200
        assert second.json()["replayed"] is True
        assert conflict.status_code == 409
        assert conflict.json()["error"] == "idempotency_conflict"
        assert len(sender.calls) == 1
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_unknown_sender_outcome_is_not_resent(tmp_path):
    sender = FakeSender()
    sender.result = {
        "success": False,
        "error": "submission_unknown",
        "safe_to_retry": False,
        "submission_state": "submission_unknown",
    }
    client, patcher, sender = _client(tmp_path, sender)
    payload = {
        "receiver": "Zacks",
        "messages": ["hello"],
        "idempotency_key": "unknown-key",
    }
    try:
        first = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json=payload,
        )
        second = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json=payload,
        )
        assert first.status_code == 409
        assert first.json()["error"] == "submission_unknown"
        assert second.status_code == 409
        assert len(sender.calls) == 1
        assert len(sender.status_calls) == 1
        assert bridge_app.RUNTIME.ledger.get_reply("unknown-key")["status"] == "submission_unknown"
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_unknown_outcome_reconciles_to_sent_when_sender_confirms(tmp_path):
    sender = FakeSender()
    sender.result = {
        "success": False,
        "error": "submission_unknown",
        "safe_to_retry": False,
        "submission_state": "submission_unknown",
    }
    client, patcher, sender = _client(tmp_path, sender)
    payload = {
        "receiver": "Zacks",
        "messages": ["hello"],
        "idempotency_key": "reconcile-key",
    }
    try:
        first = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json=payload,
        )
        assert first.status_code == 409
        sender.status_result = {"status": "sent", "confirmed": True, "sent_count": 1}
        second = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json=payload,
        )
        assert second.status_code == 200
        assert second.json()["success"] is True
        assert second.json().get("reconciled") is True
        assert len(sender.calls) == 1
        assert len(sender.status_calls) >= 1
        stored = bridge_app.RUNTIME.ledger.get_reply("reconcile-key")
        assert stored is not None
        assert stored["status"] == "sent"
        third = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json=payload,
        )
        assert third.status_code == 200
        assert third.json().get("replayed") is True
        assert len(sender.calls) == 1
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_in_flight_dispatch_is_not_started_again(tmp_path):
    from wechat_bridge.replies import reply_request_hash

    sender = FakeSender()
    client, patcher, sender = _client(tmp_path, sender)
    payload = {
        "receiver": "Zacks",
        "messages": ["hello"],
        "idempotency_key": "inflight-key",
    }
    try:
        digest = reply_request_hash("Zacks", ["hello"], "phone")
        bridge_app.RUNTIME.ledger.claim_reply(
            idempotency_key="inflight-key",
            payload_hash_value=digest,
            receiver="Zacks",
            messages=["hello"],
            device_name="phone",
        )
        bridge_app.RUNTIME.ledger.begin_reply_dispatch("inflight-key")
        response = client.post(
            "/v1/wechat/reply",
            headers={"Authorization": "Bearer reply-token"},
            json=payload,
        )
        assert response.status_code == 202
        assert response.json()["error"] == "dispatching"
        assert sender.calls == []
        assert bridge_app.RUNTIME.ledger.get_reply("inflight-key")["status"] == "dispatching"
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_existing_sender_send_route_is_untouched():
    from sender_agent.app import app as sender_app

    paths = {getattr(route, "path", "") for route in sender_app.routes}
    assert "/v1/wechat/send" in paths
    assert "/v1/wechat/reply" not in paths
