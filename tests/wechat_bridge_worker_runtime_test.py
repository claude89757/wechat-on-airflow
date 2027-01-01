"""Runtime auto-enqueue wiring, default-off regression, and result closed loop."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.companion import CompanionAgent
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.outbound import COMPANION_FALLBACK_REPLY
from wechat_bridge.quota import QuotaService
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings, load_settings
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_send import NativeVideoSender
from wechat_bridge.worker_queue import (
    default_worker_queue_path,
    worker_claim_ttl_seconds,
    worker_dispatch_enabled,
)


class FakeSender:
    def __init__(self):
        self.calls = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "success": True,
            "sent_count": len(kwargs.get("messages") or [1]),
            "receiver": kwargs.get("receiver"),
        }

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


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt", "Ann"),
        group_prefixes=("Zacks",),
        self_display_names=("ZacksBot", "Zacks"),
        mention_names=("ZacksBot", "Zacks"),
        group_video_pair_window_seconds=180,
        ledger_path=tmp_path / "ledger.sqlite3",
        media_dir=tmp_path / "media",
        lock_dir=tmp_path,
        sender_url="http://127.0.0.1:7001/v1/wechat/send",
        reply_token="reply-token",
        webhook_url="https://example.invalid/hook",
        webhook_secret="secret",
        drive_credentials_path="",
        drive_folder_id="",
        video_media_paths=("/sdcard/Movies/WeiXin",),
        poll_interval_seconds=15.0,
        max_lock_seconds=20.0,
        video_export_timeout_seconds=10.0,
        webhook_max_attempts=1,
        drive_max_attempts=1,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
        companion_enabled=True,
        companion_api_key="",
        public_base_url="https://bridge.example.test",
        worker_queue_path=tmp_path / "worker_queue.sqlite3",
    )
    values.update(overrides)
    settings = BridgeSettings(**values)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


def _runtime(tmp_path: Path, **overrides):
    settings = _settings(tmp_path, **overrides)
    sender = FakeSender()
    drive = FakeDrive()
    surface = FakeVideoSurface()
    ledger = BridgeLedger(settings.ledger_path)
    replies = ReplyService(ledger, sender, "phone")
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=_native_sender(surface),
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
        quota=QuotaService(ledger, free_limit=2),
    )
    return runtime, sender, surface


def _record_video(
    runtime: BridgeRuntime,
    *,
    event_id: str,
    chat_name: str,
    sender: str,
    is_group: bool = False,
) -> str:
    runtime.ledger.record_inbound(
        {
            "event_id": event_id,
            "chat_name": chat_name,
            "sender": sender,
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T07:00:00Z",
            "google_drive_file_id": f"drive-{event_id}",
            "google_drive_web_view_link": f"https://drive.example.test/{event_id}",
            "delivery_status": "pending_webhook",
            "is_group": is_group,
            "mentioned_bot": is_group,
        }
    )
    runtime.ledger.issue_task_lease(
        chat_name=chat_name,
        sender=sender,
        event_id=event_id,
        ttl_seconds=1800,
        max_turns=2,
        state="awaiting_option",
    )
    return event_id


def _auth():
    return {"Authorization": "Bearer reply-token"}


def test_settings_default_worker_dispatch_off_and_helpers_stay_compatible(tmp_path, monkeypatch):
    monkeypatch.delenv("WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED", raising=False)
    monkeypatch.delenv("WECHAT_BRIDGE_WORKER_CLAIM_TTL_SECONDS", raising=False)
    monkeypatch.setenv("WECHAT_BRIDGE_LEDGER_PATH", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.delenv("WECHAT_BRIDGE_WORKER_QUEUE_PATH", raising=False)
    settings = load_settings()
    assert settings.worker_dispatch_enabled is False
    assert settings.worker_claim_ttl_seconds == 300
    assert settings.worker_queue_path == tmp_path / "worker_queue.sqlite3"
    assert worker_dispatch_enabled() is False
    assert worker_claim_ttl_seconds() == 300
    assert default_worker_queue_path(settings.ledger_path) == settings.worker_queue_path

    monkeypatch.setenv("WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("WECHAT_BRIDGE_WORKER_CLAIM_TTL_SECONDS", "90")
    monkeypatch.setenv("WECHAT_BRIDGE_WORKER_QUEUE_PATH", str(tmp_path / "custom-queue.sqlite3"))
    enabled = load_settings()
    assert enabled.worker_dispatch_enabled is True
    assert enabled.worker_claim_ttl_seconds == 90
    assert enabled.worker_queue_path == tmp_path / "custom-queue.sqlite3"
    assert worker_dispatch_enabled() is True
    assert worker_claim_ttl_seconds() == 90
    assert default_worker_queue_path() == tmp_path / "custom-queue.sqlite3"


def test_runtime_and_app_share_one_worker_queue(tmp_path):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_BRIDGE_WORKER_QUEUE_PATH": str(tmp_path / "worker_queue.sqlite3"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "false",
    }
    with patch.dict(os.environ, env, clear=False):
        settings = load_settings()
        ledger = BridgeLedger(settings.ledger_path)
        runtime = BridgeRuntime(
            settings,
            ledger=ledger,
            replies=ReplyService(ledger, FakeSender(), "phone"),
        )
        bridge_app.RUNTIME = runtime
        try:
            client = TestClient(bridge_app.app)
            health = client.get("/healthz").json()
            assert health["worker_dispatch_enabled"] is False
            assert health["worker_queue"] is True
            assert set(health["worker_queue_counts"]) == {
                "claimed",
                "done",
                "failed",
                "processing",
                "queued",
            }
            assert bridge_app.get_worker_queue() is runtime.worker_queue
            assert runtime.worker_queue.store.path == tmp_path / "worker_queue.sqlite3"
        finally:
            bridge_app.RUNTIME = None
            bridge_app.WORKER_QUEUE = None


def test_default_off_runtime_keeps_legacy_webhook_and_skips_queue(tmp_path):
    runtime, sender, _surface = _runtime(tmp_path, worker_dispatch_enabled=False)
    delivered = []

    def fake_deliver(*_args, **_kwargs):
        delivered.append(_args[1] if len(_args) > 1 else _kwargs.get("payload"))

    event_id = _record_video(runtime, event_id="video-off-1", chat_name="Tt", sender="Tt")
    wakes = []

    def fake_wake(*_args, **_kwargs):
        wakes.append(_args[1] if len(_args) > 1 else _kwargs.get("payload"))

    with (
        patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver),
        patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=fake_wake),
    ):
        runtime._deliver_webhooks()
    stored = runtime.ledger.get_inbound(event_id)
    assert stored is not None
    assert stored["delivery_status"] == "delivered"
    assert len(delivered) == 1
    assert delivered[0]["event_id"] == event_id
    assert delivered[0].get("event_type") != "worker_queue_wake"
    assert wakes == []
    assert runtime.worker_queue.store.get_by_event(event_id) is None
    assert sender.calls == []


def test_flag_on_enqueues_video_and_follow_up_without_webhook(tmp_path):
    runtime, sender, _surface = _runtime(tmp_path, worker_dispatch_enabled=True)
    delivered = []
    wakes = []

    def fake_deliver(*_args, **_kwargs):
        delivered.append(_args[1] if len(_args) > 1 else _kwargs.get("payload"))

    def fake_wake(*_args, **_kwargs):
        wakes.append(_args[1] if len(_args) > 1 else _kwargs.get("payload"))

    event_id = _record_video(runtime, event_id="video-on-1", chat_name="Tt", sender="Tt")
    task = runtime.ledger.get_task_lease_by_event(event_id)
    assert task is not None
    with (
        patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver),
        patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=fake_wake),
    ):
        runtime._deliver_webhooks()
    queued = runtime.worker_queue.store.get_by_event(event_id)
    assert queued is not None
    assert queued["status"] == "queued"
    assert queued["task_id"] == task["task_id"]
    assert queued["chat_name"] == "Tt"
    assert queued["google_drive_file_id"] == "drive-video-on-1"
    assert queued["callback_path"]
    assert queued["task_lease_expires_at"] == task["expires_at"]
    stored = runtime.ledger.get_inbound(event_id)
    assert stored is not None
    assert stored["delivery_status"] == "delivered"
    assert delivered == []
    assert len(wakes) == 1
    assert wakes[0]["event_type"] == "worker_queue_wake"
    assert wakes[0]["do_not_process_inline"] is True
    assert "google_drive_file_id" not in wakes[0]
    assert "callback_url" not in wakes[0]

    follow = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="再看一下步伐",
        received_at="2026-12-31T07:01:00Z",
        fingerprint="follow-on-1",
    )
    reader = InboundReader(
        runtime.settings,
        runtime.ledger,
        notification_surface=FakeSurface([follow]),
        quota=runtime.quota,
        reply_enqueue=runtime.replies.enqueue,
    )
    recorded = reader.sweep(deadline=10**9)
    with (
        patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver),
        patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=fake_wake),
    ):
        runtime._deliver_webhooks()
    follow_row = runtime.worker_queue.store.get_by_event(recorded[0])
    assert follow_row is not None
    assert follow_row["event_type"] == "video_follow_up"
    assert follow_row["task_id"] == task["task_id"]
    assert follow_row["chat_name"] == "Tt"
    assert delivered == []
    assert len(wakes) == 2
    assert wakes[1]["event_type"] == "worker_queue_wake"
    assert wakes[1]["source_event_type"] == "video_follow_up"
    assert sender.calls == []


def test_flag_on_plain_text_and_group_consultation_stay_on_presales(tmp_path):
    runtime, sender, _surface = _runtime(tmp_path, worker_dispatch_enabled=True)
    delivered = []

    def fake_deliver(*_args, **_kwargs):
        delivered.append(_args[1] if len(_args) > 1 else _kwargs.get("payload"))

    private = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="今晚有场吗",
        received_at="2026-12-31T07:02:00Z",
        fingerprint="plain-1",
    )
    group = IncomingMessage(
        chat_name="Zacks交流",
        sender="Alice",
        message_type="text",
        text="@Zacks 怎么收费",
        received_at="2026-12-31T07:03:00Z",
        fingerprint="group-consult-1",
        is_group=True,
        mentioned_bot=True,
    )
    reader = InboundReader(
        runtime.settings,
        runtime.ledger,
        notification_surface=FakeSurface([private, group]),
        quota=runtime.quota,
        reply_enqueue=runtime.replies.enqueue,
    )
    recorded = reader.sweep(deadline=10**9)
    wakes = []

    def fake_wake(*_args, **_kwargs):
        wakes.append(_args[1] if len(_args) > 1 else _kwargs.get("payload"))

    with (
        patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver),
        patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=fake_wake),
    ):
        runtime._deliver_webhooks()
    assert delivered == []
    assert wakes == []
    assert runtime.worker_queue.store.status_counts()["queued"] == 0
    receivers = [call["receiver"] for call in sender.calls]
    assert "Tt" in receivers
    assert "Zacks交流" not in receivers
    assert all(COMPANION_FALLBACK_REPLY in call["messages"][0] for call in sender.calls)
    for event_id in recorded:
        stored = runtime.ledger.get_inbound(event_id)
        assert stored is not None
        assert stored["delivery_status"] == "delivered"


def test_worker_result_closed_loop_routes_text_and_video_to_original_chat(tmp_path):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_BRIDGE_WORKER_QUEUE_PATH": str(tmp_path / "worker_queue.sqlite3"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt,Ann",
        "WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "true",
        "WECHAT_BRIDGE_PUBLIC_BASE_URL": "https://bridge.example.test",
        "GROK_BOT_WEBHOOK_URL": "https://example.invalid/hook",
    }
    with patch.dict(os.environ, env, clear=False):
        runtime, sender, surface = _runtime(
            tmp_path,
            worker_dispatch_enabled=True,
            ledger_path=tmp_path / "ledger.sqlite3",
            media_dir=tmp_path / "media",
            worker_queue_path=tmp_path / "worker_queue.sqlite3",
        )
        bridge_app.RUNTIME = runtime
        client = TestClient(bridge_app.app)
        try:
            first = _record_video(runtime, event_id="video-loop-1", chat_name="Tt", sender="Tt")
            second = _record_video(runtime, event_id="video-loop-2", chat_name="Ann", sender="Ann")
            with patch("wechat_bridge.worker_queue.deliver_with_retry"):
                runtime._deliver_webhooks()
            first_task = runtime.ledger.get_task_lease_by_event(first)
            second_task = runtime.ledger.get_task_lease_by_event(second)
            assert first_task is not None and second_task is not None

            claimed_first = client.post(
                "/v1/wechat/worker/claim",
                headers=_auth(),
                json={"worker_id": "Astra-处理1", "task_id": first_task["task_id"]},
            )
            claimed_second = client.post(
                "/v1/wechat/worker/claim",
                headers=_auth(),
                json={"worker_id": "Astra-处理2", "task_id": second_task["task_id"]},
            )
            assert claimed_first.status_code == 200
            assert claimed_second.status_code == 200
            promoted = runtime.ledger.get_task_lease(first_task["task_id"])
            other = runtime.ledger.get_task_lease(second_task["task_id"])
            assert promoted is not None and promoted["state"] == "processing"
            assert other is not None and other["state"] == "processing"

            text_result = client.post(
                "/v1/wechat/worker/result",
                headers=_auth(),
                json={
                    "worker_id": "Astra-处理1",
                    "task_id": first_task["task_id"],
                    "messages": ["先看动作"],
                    "idempotency_key": "loop-text-1",
                },
            )
            assert text_result.status_code == 200
            assert text_result.json()["receiver"] == "Tt"
            assert [call["receiver"] for call in sender.calls] == ["Tt"]
            still_open = runtime.ledger.get_task_lease(first_task["task_id"])
            untouched = runtime.ledger.get_task_lease(second_task["task_id"])
            assert still_open is not None and still_open["state"] == "processing"
            assert untouched is not None and untouched["state"] == "processing"

            video_result = client.post(
                "/v1/wechat/worker/result",
                headers=_auth(),
                json={
                    "worker_id": "Astra-处理2",
                    "task_id": second_task["task_id"],
                    "file_id": "drive-finished-2",
                    "caption": "看好了",
                    "idempotency_key": "loop-video-2",
                },
            )
            assert video_result.status_code == 200
            assert video_result.json()["receiver"] == "Ann"
            assert surface.opened == ["Ann"]
            consumed = runtime.ledger.get_task_lease(second_task["task_id"])
            remaining = runtime.ledger.get_task_lease(first_task["task_id"])
            assert consumed is not None and consumed["state"] == "completed"
            assert remaining is not None and remaining["state"] == "processing"

            replay = client.post(
                "/v1/wechat/worker/result",
                headers=_auth(),
                json={
                    "worker_id": "Astra-处理1",
                    "task_id": first_task["task_id"],
                    "messages": ["先看动作"],
                    "idempotency_key": "loop-text-1",
                },
            )
            assert replay.status_code == 200
            assert replay.json()["replayed"] is True
            assert [call["receiver"] for call in sender.calls] == ["Tt", "Ann"]
        finally:
            bridge_app.RUNTIME = None
            bridge_app.WORKER_QUEUE = None
