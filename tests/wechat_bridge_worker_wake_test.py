"""Wake webhook after a new Astra worker-queue enqueue."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.companion import CompanionAgent
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.quota import QuotaService
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings, load_settings
from wechat_bridge.webhook import WebhookError
from wechat_bridge.worker_queue import (
    WAKE_PAYLOAD_FORBIDDEN_FIELDS,
    build_worker_queue_wake_payload,
    wake_event_id,
)

FORBIDDEN_WAKE_FIELDS = WAKE_PAYLOAD_FORBIDDEN_FIELDS | {
    "google_drive_file_id",
    "google_drive_web_view_link",
    "drive_filename",
    "callback_url",
    "text",
    "paired_text",
    "chat_name",
    "sender",
}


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


class FakeSurface:
    def __init__(self, messages):
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        raise AssertionError("video export should not run in this test")

    def close(self):
        return None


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
        worker_dispatch_enabled=True,
    )
    values.update(overrides)
    settings = BridgeSettings(**values)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


def _runtime(tmp_path: Path, **overrides):
    settings = _settings(tmp_path, **overrides)
    sender = FakeSender()
    ledger = BridgeLedger(settings.ledger_path)
    replies = ReplyService(ledger, sender, "phone")
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
        companion=CompanionAgent(
            enabled=True,
            api_key="",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
            timeout_seconds=2,
        ),
        quota=QuotaService(ledger, free_limit=2),
    )
    return runtime, sender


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


def _video_payload(**overrides):
    payload = {
        "event_id": "event-video-1",
        "task_id": "task-video-1",
        "chat_name": "Tt",
        "sender": "Tt",
        "is_group": False,
        "message_type": "video",
        "event_type": "video_task_created",
        "text": "[视频]",
        "google_drive_file_id": "drive-file-1",
        "google_drive_web_view_link": "https://drive.example.test/file-1",
        "drive_filename": "私聊-Tt_eventvideo1.mp4",
        "callback_path": "/v1/wechat/video-callback/lease-token",
        "callback_url": "https://bridge.example.test/v1/wechat/video-callback/lease-token",
        "task_lease_expires_at": "2026-12-31T08:00:00Z",
    }
    payload.update(overrides)
    return payload


def _assert_wake_payload(payload: dict, *, event_id: str, task_id: str, source_event_type: str):
    assert payload["event_type"] == "worker_queue_wake"
    assert payload["event_id"] == wake_event_id(event_id)
    assert payload["task_id"] == task_id
    assert payload["queued_count"] >= 1
    assert payload["dispatch_mode"] == "worker_queue"
    assert payload["action"] == "wake_workers"
    assert payload["do_not_process_inline"] is True
    assert payload["source_event_type"] == source_event_type
    assert payload["message_type"] == "system_wake"
    assert payload["created_at"]
    assert payload["emitted_at"]
    assert "worker_queue_counts" in payload
    assert payload["worker_queue_counts"]["queued"] == payload["queued_count"]
    leaked = FORBIDDEN_WAKE_FIELDS.intersection(payload)
    assert leaked == set()


def _capture_wake(bucket: list):
    def fake_deliver(url, payload, **_kwargs):
        bucket.append({"url": url, "payload": payload, "kwargs": _kwargs})

    return fake_deliver


def test_wake_payload_builder_strips_legacy_video_fields():
    payload = build_worker_queue_wake_payload(
        {
            "event_id": "video-1",
            "task_id": "task-1",
            "event_type": "video_task_created",
            "chat_name": "Tt",
            "sender": "Tt",
            "google_drive_file_id": "drive-1",
            "callback_url": "https://bridge.example.test/callback",
            "text": "[视频]",
        },
        queued_count=2,
        worker_queue_counts={"queued": 2, "claimed": 0},
        emitted_at="2026-12-31T07:00:00Z",
    )
    _assert_wake_payload(
        payload,
        event_id="video-1",
        task_id="task-1",
        source_event_type="video_task_created",
    )
    assert payload["queued_count"] == 2


def test_new_video_and_follow_up_enqueue_sends_one_wake_each(tmp_path):
    runtime, sender = _runtime(tmp_path)
    wakes = []
    event_id = _record_video(runtime, event_id="video-wake-1", chat_name="Tt", sender="Tt")
    task = runtime.ledger.get_task_lease_by_event(event_id)
    assert task is not None
    with patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=_capture_wake(wakes)):
        runtime._deliver_webhooks()
    queued = runtime.worker_queue.store.get_by_event(event_id)
    assert queued is not None
    assert queued["status"] == "queued"
    stored = runtime.ledger.get_inbound(event_id)
    assert stored is not None
    assert stored["delivery_status"] == "delivered"
    assert len(wakes) == 1
    _assert_wake_payload(
        wakes[0]["payload"],
        event_id=event_id,
        task_id=task["task_id"],
        source_event_type="video_task_created",
    )
    assert wakes[0]["kwargs"]["attempts"] == 1
    assert wakes[0]["kwargs"]["timeout"] <= 3.0
    assert wakes[0]["kwargs"]["secret"] == "secret"

    follow = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="再看一下步伐",
        received_at="2026-12-31T07:01:00Z",
        fingerprint="follow-wake-1",
    )
    reader = InboundReader(
        runtime.settings,
        runtime.ledger,
        notification_surface=FakeSurface([follow]),
        quota=runtime.quota,
        reply_enqueue=runtime.replies.enqueue,
    )
    recorded = reader.sweep(deadline=10**9)
    with patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=_capture_wake(wakes)):
        runtime._deliver_webhooks()
    follow_row = runtime.worker_queue.store.get_by_event(recorded[0])
    assert follow_row is not None
    assert follow_row["event_type"] == "video_follow_up"
    assert len(wakes) == 2
    _assert_wake_payload(
        wakes[1]["payload"],
        event_id=recorded[0],
        task_id=task["task_id"],
        source_event_type="video_follow_up",
    )
    assert sender.calls == []


def test_duplicate_event_id_does_not_send_second_wake(tmp_path):
    runtime, _sender = _runtime(tmp_path)
    wakes = []
    event_id = _record_video(runtime, event_id="video-dup-1", chat_name="Tt", sender="Tt")
    with patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=_capture_wake(wakes)):
        runtime._deliver_webhooks()
        runtime.ledger.update_inbound(event_id, delivery_status="pending_webhook")
        runtime._deliver_webhooks()
    assert len(wakes) == 1
    queued = runtime.worker_queue.store.get_by_event(event_id)
    assert queued is not None
    assert queued["status"] == "queued"


def test_wake_webhook_failure_keeps_task_queued(tmp_path, caplog):
    runtime, _sender = _runtime(tmp_path)
    event_id = _record_video(runtime, event_id="video-fail-1", chat_name="Tt", sender="Tt")

    def boom(*_args, **_kwargs):
        raise WebhookError("webhook_unavailable", retryable=True, status_code=503)

    with caplog.at_level(logging.WARNING, logger="wechat_bridge.worker_queue"):
        with patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=boom):
            runtime._deliver_webhooks()
    queued = runtime.worker_queue.store.get_by_event(event_id)
    stored = runtime.ledger.get_inbound(event_id)
    assert queued is not None
    assert queued["status"] == "queued"
    assert stored is not None
    assert stored["delivery_status"] == "delivered"
    assert "worker queue wake webhook failed" in caplog.text

    runtime.ledger.update_inbound(event_id, delivery_status="pending_webhook")
    with patch(
        "wechat_bridge.worker_queue.deliver_with_retry",
        side_effect=RuntimeError("socket exploded"),
    ):
        runtime._deliver_webhooks()
    still = runtime.worker_queue.store.get_by_event(event_id)
    assert still is not None
    assert still["status"] == "queued"


def test_flag_off_sends_legacy_webhook_and_never_wakes(tmp_path):
    runtime, sender = _runtime(tmp_path, worker_dispatch_enabled=False)
    delivered = []
    wakes = []

    def fake_legacy(*_args, **_kwargs):
        delivered.append(_args[1] if len(_args) > 1 else _kwargs.get("payload"))

    event_id = _record_video(runtime, event_id="video-off-wake", chat_name="Tt", sender="Tt")
    with (
        patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_legacy),
        patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=_capture_wake(wakes)),
    ):
        runtime._deliver_webhooks()
    stored = runtime.ledger.get_inbound(event_id)
    assert stored is not None
    assert stored["delivery_status"] == "delivered"
    assert len(delivered) == 1
    assert delivered[0]["event_id"] == event_id
    assert delivered[0]["event_type"] == "video_task_created"
    assert delivered[0]["google_drive_file_id"] == "drive-video-off-wake"
    assert wakes == []
    assert runtime.worker_queue.store.get_by_event(event_id) is None
    assert sender.calls == []


def test_plain_text_and_group_consultation_never_wake(tmp_path):
    runtime, sender = _runtime(tmp_path, worker_dispatch_enabled=True)
    wakes = []
    private = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="今晚有场吗",
        received_at="2026-12-31T07:02:00Z",
        fingerprint="plain-wake-1",
    )
    group = IncomingMessage(
        chat_name="Zacks交流",
        sender="Alice",
        message_type="text",
        text="@Zacks 怎么收费",
        received_at="2026-12-31T07:03:00Z",
        fingerprint="group-consult-wake-1",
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
    with patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=_capture_wake(wakes)):
        runtime._deliver_webhooks()
    assert wakes == []
    assert runtime.worker_queue.store.status_counts()["queued"] == 0
    receivers = [call["receiver"] for call in sender.calls]
    assert "Tt" in receivers
    assert "Zacks交流" not in receivers
    for event_id in recorded:
        stored = runtime.ledger.get_inbound(event_id)
        assert stored is not None
        assert stored["delivery_status"] == "delivered"


def test_http_enqueue_wakes_once_and_runtime_does_not_double_wake(tmp_path):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_BRIDGE_WORKER_QUEUE_PATH": str(tmp_path / "worker_queue.sqlite3"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "true",
        "GROK_BOT_WEBHOOK_URL": "https://example.invalid/hook",
        "GROK_BOT_WEBHOOK_SECRET": "secret",
    }
    wakes = []
    with patch.dict(os.environ, env, clear=False):
        settings = load_settings()
        settings.media_dir.mkdir(parents=True, exist_ok=True)
        ledger = BridgeLedger(settings.ledger_path)
        runtime = BridgeRuntime(
            settings,
            ledger=ledger,
            replies=ReplyService(ledger, FakeSender(), "phone"),
        )
        bridge_app.RUNTIME = runtime
        client = TestClient(bridge_app.app)
        try:
            with patch(
                "wechat_bridge.worker_queue.deliver_with_retry",
                side_effect=_capture_wake(wakes),
            ):
                first = client.post(
                    "/v1/wechat/worker/enqueue",
                    headers=_auth(),
                    json=_video_payload(),
                )
                second = client.post(
                    "/v1/wechat/worker/enqueue",
                    headers=_auth(),
                    json=_video_payload(),
                )
            assert first.status_code == 200
            assert first.json()["duplicate"] is False
            assert second.status_code == 200
            assert second.json()["duplicate"] is True
            assert len(wakes) == 1
            _assert_wake_payload(
                wakes[0]["payload"],
                event_id="event-video-1",
                task_id="task-video-1",
                source_event_type="video_task_created",
            )

            event_id = _record_video(
                runtime, event_id="video-runtime-once", chat_name="Tt", sender="Tt"
            )
            task = runtime.ledger.get_task_lease_by_event(event_id)
            assert task is not None
            with patch(
                "wechat_bridge.worker_queue.deliver_with_retry",
                side_effect=_capture_wake(wakes),
            ):
                runtime._deliver_webhooks()
            runtime_wakes = [
                item for item in wakes if item["payload"]["event_id"] == wake_event_id(event_id)
            ]
            assert len(runtime_wakes) == 1
            _assert_wake_payload(
                runtime_wakes[0]["payload"],
                event_id=event_id,
                task_id=task["task_id"],
                source_event_type="video_task_created",
            )
        finally:
            bridge_app.RUNTIME = None
            bridge_app.WORKER_QUEUE = None


def test_missing_webhook_url_skips_wake_but_keeps_queue(tmp_path):
    runtime, _sender = _runtime(tmp_path, webhook_url="")
    wakes = []
    event_id = _record_video(runtime, event_id="video-no-hook", chat_name="Tt", sender="Tt")
    with patch("wechat_bridge.worker_queue.deliver_with_retry", side_effect=_capture_wake(wakes)):
        runtime._deliver_webhooks()
    queued = runtime.worker_queue.store.get_by_event(event_id)
    assert queued is not None
    assert queued["status"] == "queued"
    assert wakes == []
