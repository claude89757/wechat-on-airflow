"""Zacks-prefix group chats require @mentions and pair nearby videos per sender."""

from __future__ import annotations

import ast
import os
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from wechat_bridge.ledger import BridgeLedger, event_payload
from wechat_bridge.matching import (
    chat_is_allowlisted,
    chat_is_group,
    default_mention_names,
    matches_group_prefix,
    mentions_bot,
)
from wechat_bridge.notifications import parse_wechat_notifications
from wechat_bridge.reader import (
    AppiumChatSurface,
    InboundReader,
    IncomingMessage,
    parse_chat_list_ocr_titles,
)
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings, load_settings
from wechat_bridge.visual_chat import OcrBox

BRIDGE_ROOT = Path(__file__).resolve().parents[1] / "wechat_bridge"


def _settings(tmp_path, **overrides) -> BridgeSettings:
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
        webhook_max_attempts=3,
        drive_max_attempts=3,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
    )
    values.update(overrides)
    return BridgeSettings(**values)


class FakeSurface:
    def __init__(self, messages):
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        raise AssertionError("video export should wait until a group video is paired")

    def close(self):
        return None


def _message(**overrides) -> IncomingMessage:
    values = dict(
        chat_name="Zacks网球交流",
        sender="Alice",
        message_type="text",
        text="今晚有空场吗",
        received_at="1710000000000",
        fingerprint="n1",
        is_group=True,
    )
    values.update(overrides)
    return IncomingMessage(**values)


def _reader(tmp_path, messages, *, clock=None, surface=None) -> tuple[InboundReader, BridgeLedger]:
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=surface or FakeSurface(messages),
        clock=clock,
    )
    return reader, ledger


def test_exact_allowlist_and_zacks_prefix_matching():
    assert chat_is_allowlisted("Tt", ("Tt",), ("Zacks",))
    assert chat_is_allowlisted("Zacks网球交流", ("Tt",), ("Zacks",))
    assert chat_is_allowlisted("Zacks_周末局(12)", ("Tt",), ("Zacks",))
    assert not chat_is_allowlisted("其他群", ("Tt",), ("Zacks",))
    assert not chat_is_allowlisted("网球Zacks", ("Tt",), ("Zacks",))
    assert chat_is_group("Zacks网球交流", group_prefixes=("Zacks",), allowlisted_chats=("Tt",))
    assert chat_is_group("周末局(12)", group_prefixes=(), title="周末局(12)")
    assert not chat_is_group("Tt", group_prefixes=("Zacks",), allowlisted_chats=("Tt",))


def test_group_prefix_allowlist_and_mentions_are_case_insensitive():
    assert matches_group_prefix("zacks视频测试", ("Zacks",))
    assert matches_group_prefix("ZACKS周末局(8)", ("Zacks",))
    assert chat_is_allowlisted("zacks视频测试", ("Tt",), ("Zacks",))
    assert chat_is_allowlisted("tt", ("Tt",), ("Zacks",))
    assert chat_is_group("zacks视频测试", group_prefixes=("Zacks",), allowlisted_chats=("Tt",))
    assert not chat_is_group("tt", group_prefixes=("Zacks",), allowlisted_chats=("Tt",))
    names = ("Zacks",)
    assert mentions_bot("@zacks 帮我剪一下", names)
    assert mentions_bot("@ZACKS 帮我剪一下", names)
    assert mentions_bot("＠zacks 帮我剪一下", names)
    assert mentions_bot("@zacks\u2005帮我剪一下", names)
    assert mentions_bot("＠ZACKS\u2005帮我剪一下", names)


def test_mention_detection_is_case_insensitive_and_accepts_wechat_separator():
    names = ("Zacks",)
    assert mentions_bot("@Zacks 看这个视频", names)
    assert mentions_bot("@zacks\u2005帮我看看", names)
    assert mentions_bot("请 @ZACKS\u2005处理", names)
    assert mentions_bot("@Zacks", names)
    assert not mentions_bot("Zacks 看这个视频", names)
    assert not mentions_bot("@ZacksBot 不是单独提及", ("Zacks",))
    assert mentions_bot("@ZacksBot\u2005在吗", ("Zacks", "ZacksBot"))


def test_private_chat_still_triggers_without_mention(tmp_path):
    inbound = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="场地怎么样",
        received_at="1710000000000",
        fingerprint="private-1",
        is_group=False,
    )
    reader, ledger = _reader(tmp_path, [inbound])
    recorded = reader.sweep(deadline=10**9)
    assert len(recorded) == 1
    stored = ledger.get_inbound(recorded[0])
    assert stored is not None
    payload = event_payload(stored)
    assert payload["is_group"] is False
    assert payload["mentioned_bot"] is False
    assert payload["sender"] == "Tt"
    assert stored["delivery_status"] == "pending_webhook"


def test_group_chatter_without_mention_is_ignored(tmp_path):
    reader, ledger = _reader(tmp_path, [_message()])
    recorded = reader.sweep(deadline=10**9)
    assert recorded == []
    assert ledger.due_inbound(("pending_webhook", "pending_pair", "pending_export")) == []


def test_group_mention_triggers_and_sets_webhook_metadata(tmp_path):
    inbound = _message(text="@zacks\u2005帮我看下这场", fingerprint="mention-1")
    reader, ledger = _reader(tmp_path, [inbound])
    recorded = reader.sweep(deadline=10**9)
    assert len(recorded) == 1
    stored = ledger.get_inbound(recorded[0])
    assert stored is not None
    payload = event_payload(stored)
    assert payload["is_group"] is True
    assert payload["mentioned_bot"] is True
    assert payload["sender"] == "Alice"
    assert payload["chat_name"] == "Zacks网球交流"
    assert stored["delivery_status"] == "pending_webhook"


def test_self_and_court_alert_messages_in_zacks_groups_are_ignored(tmp_path):
    alert = _message(
        sender="Zacks",
        text="【空场提醒】今晚 20:00 有场",
        fingerprint="court-1",
    )
    bot = _message(
        sender="ZacksBot",
        text="@Zacks\u2005自动回复",
        fingerprint="self-1",
        outgoing=True,
    )
    reader, ledger = _reader(tmp_path, [alert, bot])
    assert reader.sweep(deadline=10**9) == []
    assert ledger.due_inbound(("pending_webhook",)) == []


def test_group_video_then_mention_pairs_and_keeps_instruction(tmp_path):
    video = _message(
        message_type="video",
        text="[视频]",
        fingerprint="video-1",
        received_at="1710000000000",
    )
    mention = _message(
        text="@Zacks\u2005请分析这个动作",
        fingerprint="mention-2",
        received_at="1710000001000",
    )
    reader, ledger = _reader(tmp_path, [video])
    first = reader.sweep(deadline=10**9)
    assert len(first) == 1
    pending = ledger.get_inbound(first[0])
    assert pending is not None
    assert pending["delivery_status"] == "pending_pair"
    reader.notification_surface = FakeSurface([mention])
    second = reader.sweep(deadline=10**9)
    assert len(second) == 1
    paired = ledger.get_inbound(first[0])
    mention_row = ledger.get_inbound(second[0])
    assert paired is not None and mention_row is not None
    assert paired["delivery_status"] == "pending_export"
    assert paired["paired_text"] == "@Zacks\u2005请分析这个动作"
    assert paired["mentioned_bot"] == 1
    payload = event_payload(paired)
    assert payload["paired_text"] == "@Zacks\u2005请分析这个动作"
    assert payload["mentioned_bot"] is True
    assert mention_row["delivery_status"] == "consumed"


def test_group_mention_then_video_pairs(tmp_path):
    mention = _message(text="@Zacks 这段怎么打", fingerprint="mention-3")
    video = _message(message_type="video", text="[视频]", fingerprint="video-2")
    reader, ledger = _reader(tmp_path, [mention])
    first = reader.sweep(deadline=10**9)
    reader.notification_surface = FakeSurface([video])
    second = reader.sweep(deadline=10**9)
    paired = ledger.get_inbound(second[0])
    mention_row = ledger.get_inbound(first[0])
    assert paired is not None and mention_row is not None
    assert paired["delivery_status"] == "pending_export"
    assert paired["paired_text"] == "@Zacks 这段怎么打"
    assert mention_row["paired_event_id"] == paired["event_id"]


def test_unpaired_group_video_expires_without_webhook(tmp_path):
    video = _message(message_type="video", text="[视频]", fingerprint="video-expire")
    reader, ledger = _reader(tmp_path, [video])
    recorded = reader.sweep(deadline=10**9)
    stored = ledger.get_inbound(recorded[0])
    assert stored is not None
    old = (datetime.now(UTC) - timedelta(seconds=181)).replace(microsecond=0)
    with ledger.connection() as database:
        database.execute(
            "UPDATE inbound_events SET created_at=? WHERE event_id=?",
            (old.isoformat().replace("+00:00", "Z"), stored["event_id"]),
        )
    expired = reader.expire_unpaired_group_videos()
    assert expired == [stored["event_id"]]
    ignored = ledger.get_inbound(stored["event_id"])
    assert ignored is not None
    assert ignored["delivery_status"] == "ignored"
    assert ignored["last_error"] == "unpaired_group_video"
    assert ledger.due_inbound(("pending_webhook", "pending_export", "pending_upload")) == []


def test_pairing_is_isolated_per_sender(tmp_path):
    video = _message(
        sender="Alice",
        message_type="video",
        text="[视频]",
        fingerprint="video-alice",
    )
    mention = _message(
        sender="Bob",
        text="@Zacks\u2005这是我的视频吗",
        fingerprint="mention-bob",
    )
    reader, ledger = _reader(tmp_path, [video, mention])
    recorded = reader.sweep(deadline=10**9)
    assert len(recorded) == 2
    video_row = ledger.get_inbound(recorded[0])
    mention_row = ledger.get_inbound(recorded[1])
    assert video_row is not None and mention_row is not None
    assert video_row["delivery_status"] == "pending_pair"
    assert mention_row["delivery_status"] == "pending_webhook"
    assert not video_row["paired_event_id"]


def test_notification_parser_matches_zacks_prefix_and_member_count():
    dumpsys = """
    NotificationRecord(pkg=com.tencent.mm
      android.title=Zacks网球交流(8)
      android.text=Alice: @Zacks\u2005看视频
      when=1710000000000
    )
    NotificationRecord(pkg=com.tencent.mm
      android.title=Tt
      android.text=私聊不用艾特
      when=1710000001000
    )
    NotificationRecord(pkg=com.tencent.mm
      android.title=其他群
      android.text=Bob: 忽略
      when=1710000002000
    )
    NotificationRecord(pkg=com.tencent.mm
      android.title=Zacks周末局
      android.text=Zacks: 【空场提醒】有场
      when=1710000003000
    )
    """
    found = parse_wechat_notifications(
        dumpsys,
        allowlisted_chats=("Tt",),
        self_display_names=("Zacks",),
        group_prefixes=("Zacks",),
    )
    assert [(item.chat_name, item.sender, item.is_group, item.text) for item in found] == [
        ("Zacks网球交流", "Alice", True, "@Zacks\u2005看视频"),
        ("Tt", "Tt", False, "私聊不用艾特"),
        ("Zacks周末局", "Zacks", True, "【空场提醒】有场"),
    ]


def test_notification_parser_matches_lowercase_zacks_prefix():
    dumpsys = """
    NotificationRecord(pkg=com.tencent.mm
      android.title=zacks视频测试
      android.text=Alice: @zacks\u2005帮我剪一下
      when=1710000000000
    )
    """
    found = parse_wechat_notifications(
        dumpsys,
        allowlisted_chats=("Tt",),
        self_display_names=("Zacks",),
        group_prefixes=("Zacks",),
    )
    assert [(item.chat_name, item.sender, item.is_group, item.text) for item in found] == [
        ("zacks视频测试", "Alice", True, "@zacks\u2005帮我剪一下"),
    ]


def _ocr_box(text: str, *, top: int, left: int = 180, height: int = 32) -> OcrBox:
    return OcrBox(text=text, left=left, top=top, right=left + 220, bottom=top + height)


def test_chat_list_ocr_titles_ignore_badges_timestamps_and_previews():
    lines = [
        _ocr_box("3", top=300, left=40),
        _ocr_box("zacks视频测试", top=304),
        _ocr_box("下午3:21", top=306, left=860),
        _ocr_box("你: @zacks 帮我剪一下", top=346),
        _ocr_box("其他群", top=430),
        _ocr_box("今晚打球吗", top=472),
        _ocr_box("[2条]", top=520, left=48),
        _ocr_box("Zacks周末局 昨天", top=524),
        _ocr_box("收到", top=566),
    ]
    assert parse_chat_list_ocr_titles(lines, ("Zacks",)) == ["zacks视频测试", "Zacks周末局"]


def _blank_png(width: int = 1080, height: int = 2340) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


class _EmptyTreeDriver:
    page_source = ""

    def __init__(self, png: bytes):
        self.png = png

    def get_screenshot_as_png(self) -> bytes:
        return self.png


class _EmptyTreeOperator:
    def __init__(self, png: bytes):
        self.driver = _EmptyTreeDriver(png)

    def is_at_main_page(self) -> bool:
        return True

    def return_to_chats(self) -> None:
        return None


def test_recent_chat_names_ocr_fallback_discovers_lowercase_zacks_group(monkeypatch):
    png = _blank_png()
    surface = AppiumChatSurface.__new__(AppiumChatSurface)
    surface.operator = _EmptyTreeOperator(png)
    surface.device_name = "phone"
    tsv = "\n".join(
        [
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
            "5\t1\t1\t1\t1\t1\t20\t20\t40\t28\t90\t3",
            "5\t1\t1\t1\t2\t1\t20\t24\t220\t32\t92\tzacks视频测试",
            "5\t1\t1\t1\t3\t1\t680\t24\t90\t24\t88\t下午3:21",
            "5\t1\t1\t1\t4\t1\t20\t66\t260\t28\t90\t你:帮我剪一下",
            "5\t1\t2\t1\t1\t1\t20\t160\t120\t32\t91\t其他群",
            "5\t1\t2\t1\t2\t1\t20\t202\t160\t28\t90\t今晚打球吗",
        ]
    )

    def fake_ocr(image, **kwargs):
        assert image == png
        assert kwargs["crop_chat_viewport"] is False
        assert kwargs["crop_bounds"] is not None
        return tsv, kwargs["crop_bounds"], (1080, 2340)

    monkeypatch.setattr("wechat_bridge.reader.ocr_image_tsv", fake_ocr)
    names = surface._recent_chat_names(("Zacks",))
    assert names == ["zacks视频测试"]
    targets = surface._target_chats(("Tt",), ("Zacks",))
    assert targets == ["Tt", "zacks视频测试"]


def test_load_settings_reads_group_env(tmp_path, monkeypatch):
    monkeypatch.setenv("WECHAT_BRIDGE_ALLOWLIST", "Tt")
    monkeypatch.setenv("WECHAT_BRIDGE_GROUP_PREFIXES", "Zacks")
    monkeypatch.setenv("WECHAT_BRIDGE_SELF_NAMES", "ZacksBot")
    monkeypatch.setenv("WECHAT_BRIDGE_GROUP_VIDEO_PAIR_WINDOW_SECONDS", "180")
    monkeypatch.delenv("WECHAT_BRIDGE_MENTION_NAMES", raising=False)
    monkeypatch.setenv("WECHAT_BRIDGE_LEDGER_PATH", str(tmp_path / "ledger.sqlite3"))
    settings = load_settings()
    assert settings.allowlisted_chats == ("Tt",)
    assert settings.group_prefixes == ("Zacks",)
    assert settings.mention_names == default_mention_names(("ZacksBot",))
    assert settings.group_video_pair_window_seconds == 180
    assert settings.chats_configured is True


def test_wechat_bridge_sources_parse_on_python_311():
    for path in sorted(BRIDGE_ROOT.glob("*.py")):
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 11))


def test_runtime_sweeps_when_only_group_prefixes_are_configured(tmp_path):
    env = {
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_ALLOWLIST": "",
        "WECHAT_BRIDGE_GROUP_PREFIXES": "Zacks",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
    }
    with patch.dict(os.environ, env, clear=False):
        runtime = BridgeRuntime(load_settings())
        called = {"sweep": False}

        def mark_notifications():
            called["sweep"] = True
            return []

        runtime.reader.collect_notifications = mark_notifications  # type: ignore[method-assign]
        runtime.reader.chat_surface_factory = None
        runtime._sweep_phone()
        assert called["sweep"] is True
