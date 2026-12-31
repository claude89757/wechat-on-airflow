"""Burst coalescing, stale pre-video text supersede, and desk prompt tone."""

from __future__ import annotations

from unittest.mock import patch

from wechat_bridge.companion import SYSTEM_PROMPT, CompanionAgent
from wechat_bridge.ledger import BridgeLedger, coalesce_pending_text_rows
from wechat_bridge.outbound import COMPANION_FALLBACK_REPLY
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings


class FakeSender:
    def __init__(self):
        self.calls = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": True, "sent_count": len(kwargs["messages"])}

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


class RecordingCompanion(CompanionAgent):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.seen: list[str] = []

    def reply(self, user_text: str, **kwargs) -> str | None:
        self.seen.append(user_text)
        return super().reply(user_text, **kwargs)


def _settings(tmp_path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
        group_prefixes=("Zacks",),
        self_display_names=("ZacksBot",),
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
        companion_cooldown_seconds=20,
        free_video_limit=1,
        task_max_turns=2,
    )
    values.update(overrides)
    settings = BridgeSettings(**values)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


def _text(text: str, *, received_at: str, fingerprint: str) -> IncomingMessage:
    return IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text=text,
        received_at=received_at,
        fingerprint=fingerprint,
    )


def _video(*, received_at: str, fingerprint: str) -> IncomingMessage:
    return IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at=received_at,
        fingerprint=fingerprint,
    )


def _runtime(tmp_path, **overrides):
    settings = _settings(tmp_path, **overrides)
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    companion = RecordingCompanion(
        enabled=True,
        api_key="",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-flash",
        timeout_seconds=2,
    )
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=ReplyService(ledger, sender, "phone"),
        companion=companion,
    )
    return runtime, ledger, sender, companion


def test_burst_of_three_texts_coalesces_into_one_companion_reply(tmp_path):
    runtime, ledger, sender, companion = _runtime(tmp_path)
    burst = [
        _text("ji", received_at="2026-12-30T13:23:00Z", fingerprint="burst-ji"),
        _text("hi", received_at="2026-12-30T13:23:01Z", fingerprint="burst-hi"),
        _text("在么", received_at="2026-12-30T13:23:02Z", fingerprint="burst-zaima"),
        _text("hi", received_at="2026-12-30T13:23:03Z", fingerprint="burst-hi-dup"),
    ]
    runtime.reader.notification_surface = FakeSurface(burst)
    recorded = runtime.reader.sweep(deadline=10**9)
    assert len(recorded) == 4
    runtime._deliver_webhooks()
    stored = [ledger.get_inbound(event_id) for event_id in recorded]
    assert all(row is not None and row["delivery_status"] == "delivered" for row in stored)
    companion_sends = [
        call for call in sender.calls if call["messages"] == [COMPANION_FALLBACK_REPLY]
    ]
    assert len(companion_sends) == 1
    assert companion.seen == ["ji\nhi\n在么"]
    runtime._deliver_webhooks()
    companion_sends_again = [
        call for call in sender.calls if call["messages"] == [COMPANION_FALLBACK_REPLY]
    ]
    assert len(companion_sends_again) == 1
    assert companion.seen == ["ji\nhi\n在么"]


def test_stale_pre_video_text_is_superseded_and_does_not_consume_turns(tmp_path):
    runtime, ledger, sender, companion = _runtime(tmp_path)
    reader = InboundReader(
        runtime.settings,
        ledger,
        notification_surface=FakeSurface(
            [_text("TEA", received_at="2026-12-30T13:23:00Z", fingerprint="stale-tea")]
        ),
        quota=runtime.quota,
        reply_enqueue=runtime.replies.enqueue,
    )
    stale_ids = reader.sweep(deadline=10**9)
    reader.notification_surface = FakeSurface(
        [_video(received_at="2026-12-30T13:26:17Z", fingerprint="video-142")]
    )
    video_ids = reader.sweep(deadline=10**9)
    reader.notification_surface = FakeSurface(
        [
            _text(
                "帮忙剪辑网球视频",
                received_at="2026-12-30T13:26:17Z",
                fingerprint="pair-edit",
            )
        ]
    )
    follow_ids = reader.sweep(deadline=10**9)
    stale = ledger.get_inbound(stale_ids[0])
    video = ledger.get_inbound(video_ids[0])
    follow = ledger.get_inbound(follow_ids[0])
    assert stale is not None and video is not None and follow is not None
    assert stale["delivery_status"] == "superseded"
    task = ledger.get_task_lease_by_event(video_ids[0])
    assert task is not None
    assert task["turn_count"] == 0
    delivered = []

    def fake_deliver(*_args, **kwargs):
        delivered.append(kwargs.get("payload") or (_args[1] if len(_args) > 1 else {}))

    ledger.update_inbound(video_ids[0], delivery_status="pending_webhook")
    with patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver):
        runtime._deliver_webhooks()
    follow_after = ledger.get_inbound(follow_ids[0])
    stale_after = ledger.get_inbound(stale_ids[0])
    task_after = ledger.get_task_lease(task["task_id"])
    assert follow_after is not None and stale_after is not None and task_after is not None
    assert stale_after["delivery_status"] == "superseded"
    assert follow_after["delivery_status"] == "delivered"
    assert task_after["turn_count"] == 1
    follow_payloads = [item for item in delivered if item.get("message_type") == "text"]
    assert len(follow_payloads) == 1
    assert follow_payloads[0]["text"] == "帮忙剪辑网球视频"
    assert companion.seen == []
    assert not any(COMPANION_FALLBACK_REPLY in call["messages"][0] for call in sender.calls)
    runtime._deliver_webhooks()
    assert companion.seen == []
    assert ledger.get_inbound(stale_ids[0])["delivery_status"] == "superseded"


def test_webhook_path_coalesces_pending_texts_into_one_turn(tmp_path):
    runtime, ledger, sender, companion = _runtime(tmp_path, companion_enabled=False)
    runtime.reader.notification_surface = FakeSurface(
        [
            _text("ji", received_at="2026-12-30T13:23:00Z", fingerprint="hook-ji"),
            _text("hi", received_at="2026-12-30T13:23:01Z", fingerprint="hook-hi"),
            _text("在么", received_at="2026-12-30T13:23:02Z", fingerprint="hook-zaima"),
        ]
    )
    recorded = runtime.reader.sweep(deadline=10**9)
    delivered = []

    def fake_deliver(*_args, **kwargs):
        delivered.append(kwargs.get("payload") or (_args[1] if len(_args) > 1 else {}))

    with patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver):
        runtime._deliver_webhooks()
    stored = [ledger.get_inbound(event_id) for event_id in recorded]
    assert all(row is not None and row["delivery_status"] == "delivered" for row in stored)
    assert delivered == []
    assert companion.seen == []
    assert sender.calls
    assert sender.calls[0]["messages"] == [COMPANION_FALLBACK_REPLY]
    with patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver):
        runtime._deliver_webhooks()
    assert delivered == []


def test_desk_prompt_forbids_call_center_openings_and_stays_concise():
    for banned in ("您好", "请问有什么可以帮您", "想了解哪方面", "很高兴为您服务"):
        assert banned in SYSTEM_PROMPT
    assert "禁止" in SYSTEM_PROMPT
    assert "一句" in SYSTEM_PROMPT
    assert "最多两句" in SYSTEM_PROMPT
    combined = coalesce_pending_text_rows(
        [
            {"event_id": "b", "text": "hi", "received_at": "2", "created_at": "2"},
            {"event_id": "a", "text": "ji", "received_at": "1", "created_at": "1"},
            {"event_id": "c", "text": "hi", "received_at": "3", "created_at": "3"},
        ]
    )
    assert combined["text"] == "ji\nhi"
    assert combined["event_id"] == "a"
