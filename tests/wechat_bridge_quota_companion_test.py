"""Quota allow/block/paid stub, companion routing, and missing API key fallback."""

from __future__ import annotations

from wechat_bridge.companion import CompanionAgent
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.outbound import COMPANION_FALLBACK_REPLY, QUOTA_EXHAUSTED_REPLY
from wechat_bridge.quota import QuotaService, StubPaidUnlockProvider, normalize_user_key
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings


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
        companion_cooldown_seconds=5,
        free_video_limit=1,
    )
    values.update(overrides)
    settings = BridgeSettings(**values)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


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
        raise AssertionError("quota-blocked videos must not export")

    def close(self):
        return None


def test_quota_allows_first_video_and_blocks_the_second(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    replies = ReplyService(ledger, sender, "phone")
    quota = QuotaService(ledger, free_limit=1, paid_unlock=StubPaidUnlockProvider())
    first = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="1",
        fingerprint="video-1",
    )
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([first]),
        quota=quota,
        reply_enqueue=replies.enqueue,
    )
    recorded = reader.sweep(deadline=10**9)
    stored = ledger.get_inbound(recorded[0])
    assert stored is not None
    assert stored["delivery_status"] == "pending_export"
    assert ledger.has_active_video_session(chat_name="Tt", sender="Tt")
    second = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="2",
        fingerprint="video-2",
    )
    reader.notification_surface = FakeSurface([second])
    blocked = reader.sweep(deadline=10**9)
    blocked_row = ledger.get_inbound(blocked[0])
    assert blocked_row is not None
    assert blocked_row["delivery_status"] == "quota_blocked"
    assert any(QUOTA_EXHAUSTED_REPLY in call["messages"][0] for call in sender.calls)


def test_quota_consume_is_idempotent_and_paid_stub_can_grant(tmp_path):
    ledger = BridgeLedger(tmp_path / "ledger.sqlite3")
    quota = QuotaService(ledger, free_limit=1)
    user_key = normalize_user_key(chat_name="Tt", sender="Tt", is_group=False)
    first = quota.consume(user_key, "event-1")
    replay = quota.consume(user_key, "event-1")
    blocked = quota.consume(user_key, "event-2")
    assert first.allowed is True and first.replayed is False
    assert replay.allowed is True and replay.replayed is True
    assert blocked.allowed is False
    assert quota.paid_unlock.available() is False
    granted = quota.grant_paid(user_key, 1, reason="test")
    assert granted.paid_credits == 1
    allowed = quota.consume(user_key, "event-3")
    assert allowed.allowed is True
    assert allowed.source == "paid"
    reset = quota.reset(user_key)
    assert reset.free_used_count == 0
    assert reset.paid_credits == 0


def test_companion_replies_to_text_only_users_without_api_key(tmp_path):
    settings = _settings(tmp_path, companion_api_key="")
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=ReplyService(ledger, sender, "phone"),
        companion=CompanionAgent(
            enabled=True,
            api_key="",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
            timeout_seconds=2,
        ),
    )
    inbound = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="今天练什么",
        received_at="1",
        fingerprint="text-1",
    )
    runtime.reader.notification_surface = FakeSurface([inbound])
    recorded = runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    stored = ledger.get_inbound(recorded[0])
    assert stored is not None
    assert stored["delivery_status"] == "delivered"
    assert sender.calls
    assert sender.calls[0]["messages"] == [COMPANION_FALLBACK_REPLY]
    assert runtime.companion.status() == {
        "enabled": True,
        "configured": False,
        "model": "deepseek-flash",
    }


def test_active_video_session_routes_follow_up_text_away_from_companion(tmp_path):
    settings = _settings(tmp_path, webhook_url="")
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=ReplyService(ledger, sender, "phone"),
        companion=CompanionAgent(
            enabled=True,
            api_key="",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
            timeout_seconds=2,
        ),
    )
    ledger.open_video_session(
        chat_name="Tt",
        sender="Tt",
        event_id="video-session",
        ttl_seconds=600,
    )
    inbound = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="4 轻松松弛",
        received_at="1",
        fingerprint="follow-up-1",
    )
    runtime.reader.notification_surface = FakeSurface([inbound])
    recorded = runtime.reader.sweep(deadline=10**9)
    delivered = []

    def fake_deliver(*_args, **_kwargs):
        delivered.append(True)

    runtime._deliver_webhooks()
    stored = ledger.get_inbound(recorded[0])
    assert stored is not None
    assert stored["delivery_status"] == "pending_webhook"
    assert sender.calls == []
    assert runtime._maybe_companion_reply(stored) is False
