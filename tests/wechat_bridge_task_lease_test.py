"""One-time task leases, hash-only storage, callback auth, and turn caps."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.companion import CompanionAgent
from wechat_bridge.device_lock import DeviceLock
from wechat_bridge.ledger import BridgeLedger, hash_lease_token
from wechat_bridge.outbound import COMPANION_FALLBACK_REPLY
from wechat_bridge.quota import QuotaService
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_send import NativeVideoSender


class FakeSender:
    def __init__(self):
        self.calls = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": True, "sent_count": len(kwargs.get("messages") or [1])}

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


class FakeDrive:
    def __init__(self, payload: bytes = b"video-bytes"):
        self.payload = payload
        self.downloads = []

    def download(self, file_id, destination: Path, *, max_bytes: int):
        self.downloads.append(file_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.payload)
        return destination


class FakeVideoSurface:
    def __init__(self):
        self.opened = []
        self.sent = 0

    def open_chat(self, chat_name: str) -> bool:
        self.opened.append(chat_name)
        return True

    def send_album_video(self, expected_duration_seconds=None) -> None:
        self.sent += 1

    def close(self) -> None:
        return None


class FakeSurface:
    def __init__(self, messages):
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        raise AssertionError("video export should not run in this test")

    def close(self):
        return None


def _native_sender(surface: FakeVideoSurface) -> NativeVideoSender:
    return NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=lambda device, path, remote: remote,
        scanner=lambda device, remote: None,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
    )


def _runtime(tmp_path, drive, sender_impl, **env_overrides):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_VIDEO_CALLBACK_TOKEN": "callback-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_COMPANION_ENABLED": "true",
        "WECHAT_BRIDGE_PUBLIC_BASE_URL": "https://bridge.example.test",
        "WECHAT_BRIDGE_TASK_LEASE_TTL_SECONDS": "1800",
        "WECHAT_BRIDGE_TASK_MAX_TURNS": "2",
        "GROK_BOT_WEBHOOK_URL": "https://example.invalid/hook",
    }
    env.update(env_overrides)
    patcher = patch.dict(os.environ, env, clear=False)
    patcher.start()
    settings = load_settings()
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    ledger = BridgeLedger(settings.ledger_path)
    replies = ReplyService(ledger, FakeSender(), "phone")
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=sender_impl,
        replies=replies,
    )
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
        drive=drive,
        callbacks=callbacks,
        companion=CompanionAgent(
            enabled=True,
            api_key="",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
            timeout_seconds=2,
        ),
        quota=QuotaService(ledger, free_limit=1),
    )
    bridge_app.RUNTIME = runtime
    return runtime, patcher, TestClient(bridge_app.app)


def _admit_private_video(runtime: BridgeRuntime, fingerprint: str = "video-lease-1") -> str:
    inbound = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="1",
        fingerprint=fingerprint,
    )
    reader = InboundReader(
        runtime.settings,
        runtime.ledger,
        notification_surface=FakeSurface([inbound]),
        quota=runtime.quota,
        reply_enqueue=runtime.replies.enqueue,
    )
    recorded = reader.sweep(deadline=10**9)
    assert recorded
    return recorded[0]


def _sqlite_dump(path: Path) -> str:
    connection = sqlite3.connect(str(path))
    try:
        rows = connection.execute("SELECT * FROM task_leases").fetchall()
    finally:
        connection.close()
    return repr(rows)


def test_admitted_video_issues_hashed_lease_and_webhook_fields(tmp_path):
    drive = FakeDrive()
    surface = FakeVideoSurface()
    runtime, patcher, _client = _runtime(tmp_path, drive, _native_sender(surface))
    try:
        event_id = _admit_private_video(runtime)
        task = runtime.ledger.get_task_lease_by_event(event_id)
        assert task is not None
        assert task["state"] == "awaiting_option"
        assert task["turn_count"] == 0
        assert task["max_uses"] == 1
        token = runtime.ledger.issued_lease_token(task["task_id"])
        assert token
        assert task["token_hash"] == hash_lease_token(token)
        dumped = _sqlite_dump(runtime.settings.ledger_path)
        assert token not in dumped
        row = runtime.ledger.get_inbound(event_id)
        assert row is not None
        fields = runtime.leases.webhook_fields_for_event(row)
        assert fields["task_id"] == task["task_id"]
        assert fields["task_lease_token"] == token
        assert fields["callback_path"] == f"/v1/wechat/video-callback/{token}"
        assert fields["callback_url"] == (
            f"https://bridge.example.test/v1/wechat/video-callback/{token}"
        )
        assert fields["task_lease_expires_at"] == task["expires_at"]
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_lease_callback_sends_once_then_gone(tmp_path):
    drive = FakeDrive()
    surface = FakeVideoSurface()
    runtime, patcher, client = _runtime(tmp_path, drive, _native_sender(surface))
    try:
        event_id = _admit_private_video(runtime)
        task = runtime.ledger.get_task_lease_by_event(event_id)
        assert task is not None
        token = runtime.ledger.issued_lease_token(task["task_id"])
        first = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-lease-1", "caption": "看好了"},
        )
        assert first.status_code == 200
        assert first.json()["native_video"] is True
        assert surface.sent == 1
        stored = runtime.ledger.get_task_lease(task["task_id"])
        assert stored is not None
        assert stored["state"] == "completed"
        assert stored["uses_count"] == 1
        assert stored["consumed_at"]
        second = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-lease-2"},
        )
        assert second.status_code == 410
        assert surface.sent == 1
        replay = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-lease-1", "caption": "看好了"},
        )
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        bearer = client.post(
            "/v1/wechat/video-callback",
            headers={"Authorization": "Bearer callback-token"},
            json={"receiver": "Tt", "file_id": "file-admin", "idempotency_key": "admin-cb"},
        )
        assert bearer.status_code == 200
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_lease_callback_rejects_unknown_mismatch_and_expiry(tmp_path):
    drive = FakeDrive()
    surface = FakeVideoSurface()
    runtime, patcher, client = _runtime(tmp_path, drive, _native_sender(surface))
    try:
        unknown = client.post(
            "/v1/wechat/video-callback/not-a-real-token",
            json={"file_id": "file-x"},
        )
        assert unknown.status_code == 404
        event_id = _admit_private_video(runtime)
        task = runtime.ledger.get_task_lease_by_event(event_id)
        assert task is not None
        token = runtime.ledger.issued_lease_token(task["task_id"])
        mismatch = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-x", "receiver": "OtherUser"},
        )
        assert mismatch.status_code == 403
        assert surface.sent == 0
        with runtime.ledger.connection() as database:
            database.execute(
                "UPDATE task_leases SET expires_at=? WHERE task_id=?",
                ("2000-01-01T00:00:00Z", task["task_id"]),
            )
        expired = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-x"},
        )
        assert expired.status_code == 410
        assert surface.sent == 0
        stored = runtime.ledger.get_task_lease(task["task_id"])
        assert stored is not None
        assert stored["state"] == "expired"
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_busy_phone_does_not_burn_lease(tmp_path):
    drive = FakeDrive()
    surface = FakeVideoSurface()
    runtime, patcher, client = _runtime(tmp_path, drive, _native_sender(surface))
    lock = DeviceLock("phone", tmp_path, owner="test-holder")
    try:
        event_id = _admit_private_video(runtime)
        task = runtime.ledger.get_task_lease_by_event(event_id)
        assert task is not None
        token = runtime.ledger.issued_lease_token(task["task_id"])
        assert lock.acquire(timeout=0)
        busy = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-busy", "idempotency_key": "busy-1"},
        )
        assert busy.status_code == 202
        stored = runtime.ledger.get_task_lease(task["task_id"])
        assert stored is not None
        assert stored["uses_count"] == 0
        assert stored["state"] == "awaiting_option"
        assert stored["reserved"] == 0
        lock.release()
        retry = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-busy", "idempotency_key": "busy-1"},
        )
        assert retry.status_code == 200
        assert surface.sent == 1
        burned = runtime.ledger.get_task_lease(task["task_id"])
        assert burned is not None
        assert burned["state"] == "completed"
    finally:
        if lock.fd is not None:
            lock.release()
        patcher.stop()
        bridge_app.RUNTIME = None


def test_follow_up_turns_then_companion_fallback(tmp_path):
    drive = FakeDrive()
    surface = FakeVideoSurface()
    runtime, patcher, _client = _runtime(tmp_path, drive, _native_sender(surface))
    delivered = []

    def fake_deliver(*_args, **_kwargs):
        delivered.append(_kwargs.get("payload") or (_args[1] if len(_args) > 1 else {}))

    try:
        event_id = _admit_private_video(runtime)
        task = runtime.ledger.get_task_lease_by_event(event_id)
        assert task is not None
        token = runtime.ledger.issued_lease_token(task["task_id"])
        with patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver):
            runtime.ledger.update_inbound(event_id, delivery_status="pending_webhook")
            runtime._deliver_webhooks()
        video_payload = delivered[-1]
        assert video_payload["task_lease_token"] == token
        first = IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="4 轻松松弛",
            received_at="2",
            fingerprint="follow-1",
        )
        reader = InboundReader(
            runtime.settings,
            runtime.ledger,
            notification_surface=FakeSurface([first]),
            quota=runtime.quota,
            reply_enqueue=runtime.replies.enqueue,
        )
        recorded = reader.sweep(deadline=10**9)
        with patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver):
            runtime._deliver_webhooks()
        follow = runtime.ledger.get_inbound(recorded[0])
        assert follow is not None
        assert follow["delivery_status"] == "delivered"
        updated = runtime.ledger.get_task_lease(task["task_id"])
        assert updated is not None
        assert updated["state"] == "processing"
        assert updated["turn_count"] == 1
        second = IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="再看一下步伐",
            received_at="3",
            fingerprint="follow-2",
        )
        reader.notification_surface = FakeSurface([second])
        reader.sweep(deadline=10**9)
        with patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver):
            runtime._deliver_webhooks()
        capped = runtime.ledger.get_task_lease(task["task_id"])
        assert capped is not None
        assert capped["turn_count"] == 2
        third = IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="今天练什么",
            received_at="4",
            fingerprint="follow-3",
        )
        reader.notification_surface = FakeSurface([third])
        recorded_third = reader.sweep(deadline=10**9)
        before = len(delivered)
        with patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver):
            runtime._deliver_webhooks()
        assert len(delivered) == before
        expired = runtime.ledger.get_task_lease(task["task_id"])
        assert expired is not None
        assert expired["state"] == "expired"
        stored_third = runtime.ledger.get_inbound(recorded_third[0])
        assert stored_third is not None
        assert stored_third["delivery_status"] == "delivered"
        sender = runtime.replies.sender
        assert any(COMPANION_FALLBACK_REPLY in call["messages"][0] for call in sender.calls)
        assert runtime.ledger.has_active_video_session(chat_name="Tt", sender="Tt") is False
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_healthz_and_admin_mint_task_lease(tmp_path):
    drive = FakeDrive()
    surface = FakeVideoSurface()
    _runtime_obj, patcher, client = _runtime(tmp_path, drive, _native_sender(surface))
    try:
        health = client.get("/healthz").json()
        assert health["public_base_url_configured"] is True
        assert health["task_lease_ttl_seconds"] == 1800
        assert health["task_max_turns"] == 2
        denied = client.post("/v1/wechat/task-lease", json={"chat_name": "Tt"})
        assert denied.status_code == 401
        minted = client.post(
            "/v1/wechat/task-lease",
            headers={"Authorization": "Bearer reply-token"},
            json={"chat_name": "Tt", "sender": "Tt"},
        )
        assert minted.status_code == 200
        body = minted.json()
        assert body["success"] is True
        assert body["task_lease_token"]
        assert body["callback_url"].endswith(body["task_lease_token"])
        dumped = _sqlite_dump(tmp_path / "ledger.sqlite3")
        assert body["task_lease_token"] not in dumped
        unauth_callback = client.post(
            "/v1/wechat/video-callback",
            json={"receiver": "Tt", "file_id": "file-1"},
        )
        assert unauth_callback.status_code == 401
        reply = client.post(
            "/v1/wechat/reply",
            json={"receiver": "Tt", "messages": ["hi"], "idempotency_key": "keep-reply"},
        )
        assert reply.status_code == 401
        quota = client.get("/v1/wechat/quota", params={"user": "Tt"})
        assert quota.status_code == 401
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_group_paired_video_starts_in_processing(tmp_path):
    drive = FakeDrive()
    surface = FakeVideoSurface()
    runtime, patcher, _client = _runtime(tmp_path, drive, _native_sender(surface))
    try:
        runtime.ledger.record_inbound(
            {
                "event_id": "group-video-2",
                "chat_name": "Zacks网球交流",
                "sender": "Alice",
                "message_type": "video",
                "text": "[视频]",
                "received_at": "1",
                "delivery_status": "pending_export",
                "is_group": True,
                "paired_text": "@Zacks 看正手",
            }
        )
        row = runtime.ledger.get_inbound("group-video-2")
        assert row is not None
        assert runtime.reader._admit_video(row) is True
        issued = runtime.ledger.get_task_lease_by_event("group-video-2")
        assert issued is not None
        assert issued["state"] == "processing"
        token = runtime.ledger.issued_lease_token(issued["task_id"])
        assert token
        assert token not in _sqlite_dump(tmp_path / "ledger.sqlite3")
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
