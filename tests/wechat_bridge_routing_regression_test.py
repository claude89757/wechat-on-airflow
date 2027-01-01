"""Group OCR geometry, mention matching, routing, backoff, and echo regressions."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.matching import mentions_bot
from wechat_bridge.outbound import MEDIA_HINT_REPLIES
from wechat_bridge.reader import (
    AppiumChatSurface,
    InboundReader,
    IncomingMessage,
    visual_bubbles_to_messages,
)
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import OcrBox, cluster_ocr_bubbles, header_matches_chat_name

CHAT_BACKGROUND = (237, 237, 237)
INBOUND_WHITE = (255, 255, 255)
SCREEN = (1080, 2340)
WIDE_TEXT = "这个视频帮忙剪辑成适合社交媒体发布的竖屏版本并加上字幕"


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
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
        poll_interval_seconds=4.0,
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
        raise AssertionError("video export should not run in this test")

    def close(self):
        return None


def _message(**overrides) -> IncomingMessage:
    values = dict(
        chat_name="Zacks视频测试",
        sender="Tt",
        message_type="text",
        text="@Zacks hi",
        received_at="1710000000000",
        fingerprint="n1",
        is_group=True,
    )
    values.update(overrides)
    return IncomingMessage(**values)


def _group_screenshot() -> Image.Image:
    image = Image.new("RGB", SCREEN, CHAT_BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.ellipse((28, 2040, 132, 2144), fill=(80, 80, 80))
    draw.rounded_rectangle((196, 2068, 430, 2140), radius=16, fill=INBOUND_WHITE)
    draw.rounded_rectangle((196, 1680, 980, 1788), radius=16, fill=INBOUND_WHITE)
    return image


def test_zacks_video_test_group_ocr_keeps_short_mention_and_sender():
    image = _group_screenshot()
    lines = [
        OcrBox(text="Tt", left=175, top=2006, right=203, bottom=2029),
        OcrBox(text="@Zacks hi", left=204, top=2083, right=412, bottom=2125),
    ]
    bubbles = cluster_ocr_bubbles(lines, screen_width=SCREEN[0], image=image)
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks视频测试(4)",
        received_at="1710000000000",
        is_group=True,
        screen_width=SCREEN[0],
    )
    assert [(item.sender, item.text) for item in messages] == [("Tt", "@Zacks hi")]
    assert mentions_bot(messages[0].text, ("Zacks",))


def test_wide_left_group_message_is_not_dropped_as_center_notice():
    image = _group_screenshot()
    line = OcrBox(text=WIDE_TEXT, left=204, top=1700, right=960, bottom=1768)
    bubbles = cluster_ocr_bubbles([line], screen_width=SCREEN[0], image=image)
    assert bubbles[0].side == "left"
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks视频测试",
        received_at="1710000000000",
        is_group=True,
        screen_width=SCREEN[0],
    )
    assert [(item.sender, item.text, item.message_type) for item in messages] == [
        ("unknown", WIDE_TEXT, "text")
    ]


def test_mention_detection_accepts_ocr_variants_and_rejects_false_positives():
    names = ("Zacks",)
    assert mentions_bot("@Zacks请帮我", names)
    assert mentions_bot("@Zacks请帮我剪辑", names)
    assert mentions_bot("@ Zacks", names)
    assert mentions_bot("＠zacks", names)
    assert mentions_bot("@zacks", names)
    assert mentions_bot("@ZACKS", names)
    assert not mentions_bot("@Zacks123", names)
    assert not mentions_bot("@Zacks_bot", names)
    assert not mentions_bot("foo@zacks.com", names)
    assert not mentions_bot("@所有人", names)
    assert not mentions_bot("@All", names)
    assert not mentions_bot("@all 大家看一下", names)


def test_group_video_pairing_consumes_mention_once(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    mention = _message(text="@Zacks 这段怎么打", fingerprint="mention-pair")
    video = _message(message_type="video", text="[视频]", fingerprint="video-pair")
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([mention]),
    )
    first = reader.sweep(deadline=10**9)
    reader.notification_surface = FakeSurface([video])
    second = reader.sweep(deadline=10**9)
    mention_row = ledger.get_inbound(first[0])
    video_row = ledger.get_inbound(second[0])
    assert mention_row is not None and video_row is not None
    assert video_row["paired_text"] == "@Zacks 这段怎么打"
    assert mention_row["delivery_status"] == "consumed"
    runtime = BridgeRuntime(
        settings, ledger=ledger, replies=ReplyService(ledger, FakeSender(), "phone")
    )
    runtime.reader.notification_surface = FakeSurface([])
    runtime._deliver_webhooks()
    mention_after = ledger.get_inbound(first[0])
    assert mention_after is not None
    assert mention_after["delivery_status"] == "consumed"


def test_private_pre_video_text_is_attached_and_consumed(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface(
            [
                IncomingMessage(
                    chat_name="Tt",
                    sender="Tt",
                    message_type="text",
                    text="帮忙剪成竖屏",
                    received_at="2026-12-30T13:26:00Z",
                    fingerprint="pre-video-text",
                )
            ]
        ),
        quota=None,
    )
    text_ids = reader.sweep(deadline=10**9)
    reader.notification_surface = FakeSurface(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="video",
                text="[视频]",
                received_at="2026-12-30T13:26:40Z",
                fingerprint="pre-video-clip",
            )
        ]
    )
    video_ids = reader.sweep(deadline=10**9)
    text_row = ledger.get_inbound(text_ids[0])
    video_row = ledger.get_inbound(video_ids[0])
    assert text_row is not None and video_row is not None
    assert text_row["delivery_status"] == "consumed"
    assert video_row["paired_text"] == "帮忙剪成竖屏"


def test_non_video_media_private_gets_hint_group_ignored_unless_mentioned(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=ReplyService(ledger, sender, "phone"),
    )
    private_voice = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="voice",
        text='3"',
        received_at="1",
        fingerprint="voice-private",
    )
    group_image = IncomingMessage(
        chat_name="Zacks视频测试",
        sender="Tt",
        message_type="image",
        text="[图片]",
        received_at="2",
        fingerprint="image-group",
        is_group=True,
    )
    group_image_mention = IncomingMessage(
        chat_name="Zacks视频测试",
        sender="Tt",
        message_type="image",
        text="[图片] @Zacks",
        received_at="3",
        fingerprint="image-group-mention",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = FakeSurface(
        [private_voice, group_image, group_image_mention]
    )
    recorded = runtime.reader.sweep(deadline=10**9)
    stored = [ledger.get_inbound(event_id) for event_id in recorded]
    types = {row["message_type"] for row in stored if row is not None}
    assert "video" not in types
    runtime._deliver_webhooks()
    replies = [call["messages"][0] for call in sender.calls]
    assert MEDIA_HINT_REPLIES["voice"] in replies
    assert f"@Tt {MEDIA_HINT_REPLIES['image']}" in replies
    texts = [ledger.get_inbound(event_id)["text"] for event_id in recorded]
    assert "[图片]" not in texts
    assert "[图片] @Zacks" in texts


def test_video_callback_closes_only_target_task(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    ledger.record_inbound(
        {
            "event_id": "alice-video",
            "chat_name": "Zacks视频测试",
            "sender": "Alice",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "1",
            "delivery_status": "pending_export",
            "is_group": True,
        }
    )
    ledger.record_inbound(
        {
            "event_id": "bob-video",
            "chat_name": "Zacks视频测试",
            "sender": "Bob",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2",
            "delivery_status": "pending_export",
            "is_group": True,
        }
    )
    alice, _token = ledger.issue_task_lease(
        chat_name="Zacks视频测试",
        sender="Alice",
        event_id="alice-video",
        ttl_seconds=1800,
        max_turns=2,
        state="processing",
    )
    bob, _bob_token = ledger.issue_task_lease(
        chat_name="Zacks视频测试",
        sender="Bob",
        event_id="bob-video",
        ttl_seconds=1800,
        max_turns=2,
        state="processing",
    )
    ledger.open_video_session(
        chat_name="Zacks视频测试", sender="Alice", event_id="alice-video", ttl_seconds=600
    )
    ledger.open_video_session(
        chat_name="Zacks视频测试", sender="Bob", event_id="bob-video", ttl_seconds=600
    )
    ledger.consume_task_lease(alice["task_id"], idempotency_key="cb-alice")
    ledger.close_video_session_for_task(alice["task_id"])
    alice_after = ledger.get_task_lease(alice["task_id"])
    bob_after = ledger.get_task_lease(bob["task_id"])
    assert alice_after is not None and bob_after is not None
    assert alice_after["state"] == "completed"
    assert bob_after["state"] == "processing"
    assert ledger.has_active_video_session(chat_name="Zacks视频测试", sender="Alice") is False
    assert ledger.has_active_video_session(chat_name="Zacks视频测试", sender="Bob") is True


def test_chat_open_backoff_skips_repeated_discovered_failures(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    now = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)
    retry_at = ledger.record_chat_open_failure("Zacks深圳湾", reason="open_failed", now=now)
    assert ledger.chat_open_allowed("Zacks深圳湾", now=now) is False
    later = now + timedelta(minutes=3)
    assert ledger.chat_open_allowed("Zacks深圳湾", now=later) is True
    surface = AppiumChatSurface.__new__(AppiumChatSurface)
    surface.ledger = ledger
    surface.clock = lambda: now
    assert surface._should_skip_backed_off_chat("Zacks深圳湾", ("Tt",)) is True
    assert surface._should_skip_backed_off_chat("Tt", ("Tt",)) is False
    ledger.record_chat_open_success("Zacks深圳湾")
    assert ledger.chat_open_allowed("Zacks深圳湾", now=now) is True
    assert retry_at


def test_truncated_chat_title_matches_full_header():
    assert header_matches_chat_name("Zacks网球场预定小助手", "Zacks网球场预定小助手_2群")
    assert header_matches_chat_name("Zacks网球场预定小助手_2群", "Zacks网球场预定小助手")
    assert not header_matches_chat_name("Zacks", "Zacks深圳湾")


def test_substring_echo_does_not_drop_incoming_short_replies(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    status, _row = ledger.claim_reply(
        idempotency_key="echo-short",
        payload_hash_value="hash",
        receiver="Tt",
        messages=["收到，hi，好的，我先看一下。"],
        device_name="phone",
    )
    assert status == "queued"
    ledger.mark_reply("echo-short", "sent", result={"success": True})
    inbound = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="好的",
        received_at="1710000000000",
        fingerprint="ocr:Tt:1:好的",
        left=180,
        top=400,
        right=260,
        bottom=440,
    )
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([inbound]),
    )
    recorded = reader.sweep(deadline=10**9)
    assert len(recorded) == 1
    stored = ledger.get_inbound(recorded[0])
    assert stored is not None
    assert stored["text"] == "好的"
    hi = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="hi",
        received_at="1710000000001",
        fingerprint="ocr:Tt:2:hi",
        left=180,
        top=460,
        right=230,
        bottom=500,
    )
    reader.notification_surface = FakeSurface([hi])
    recorded_hi = reader.sweep(deadline=10**9)
    assert ledger.get_inbound(recorded_hi[0])["text"] == "hi"


def test_notification_text_does_not_skip_ui_scan(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    scanned = {"ui": False}

    class UiSurface(FakeSurface):
        def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
            scanned["ui"] = True
            return []

    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface(
            [
                IncomingMessage(
                    chat_name="Tt",
                    sender="Tt",
                    message_type="text",
                    text="在吗",
                    received_at="1",
                    fingerprint="notice-1",
                )
            ]
        ),
        chat_surface_factory=lambda: UiSurface([]),
    )
    reader.sweep(deadline=10**9)
    assert scanned["ui"] is True


def test_image_without_play_button_is_not_classified_as_video():
    image = Image.new("RGB", SCREEN, CHAT_BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.rectangle((176, 430, 500, 760), fill=(36, 48, 62))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    bubbles = cluster_ocr_bubbles(
        [OcrBox(text="[图片]", left=196, top=450, right=280, bottom=482)],
        screen_width=SCREEN[0],
        image=image,
    )
    assert bubbles[0].message_type == "image"
