"""Regression tests for short video detection, visual snapshot dedup, chat-list visual digest, and generic copy."""

from __future__ import annotations

import io
import json
import subprocess
from datetime import UTC, datetime, timedelta

from PIL import Image, ImageDraw

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.outbound import (
    COMPANION_FALLBACK_REPLY,
    MAX_OUTBOUND_CHARS,
    MEDIA_HINT_REPLIES,
)
from wechat_bridge.reader import (
    InboundReader,
    IncomingMessage,
    chat_should_open,
    parse_chat_list_rows,
)
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import (
    EMPTY_CHAT_LIST_PREVIEW_DIGEST,
    ChatListRow,
    OcrBox,
    chat_list_preview_digest,
    media_regions_from_png,
    parse_visual_chat_bubbles,
    video_duration_seconds_from_text,
)

EMPTY_TSV = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
    "left\ttop\twidth\theight\tconf\ttext\n"
)


def _png_bytes(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _draw_wechat_play_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, min_dim: int) -> None:
    ring_r = max(int(min_dim * 0.145), 14)
    draw.ellipse(
        (cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r),
        outline=(235, 235, 235),
        width=3,
    )
    tri_h = max(int(min_dim * 0.065), 7)
    tri_w = max(int(min_dim * 0.06), 7)
    draw.polygon(
        [
            (cx - tri_w // 2, cy - tri_h),
            (cx - tri_w // 2, cy + tri_h),
            (cx + tri_w, cy),
        ],
        fill=(242, 242, 242),
    )


def test_hollow_circle_play_button_on_dark_and_blue_videos_is_detected():
    image = Image.new("RGB", (1080, 2340), (237, 237, 237))
    draw = ImageDraw.Draw(image)
    dark_box = (172, 420, 472, 960)
    draw.rectangle(dark_box, fill=(18, 18, 22))
    _draw_wechat_play_icon(draw, (172 + 472) // 2, (420 + 960) // 2, 300)

    blue_box = (172, 1326, 712, 1630)
    draw.rectangle(blue_box, fill=(38, 102, 178))
    _draw_wechat_play_icon(draw, (172 + 712) // 2, (1326 + 1630) // 2, 304)

    png = _png_bytes(image)
    regions = media_regions_from_png(png)
    assert len(regions) == 2
    assert all(region.has_play_button for region in regions)

    bubbles, _ = parse_visual_chat_bubbles(png, tsv=EMPTY_TSV)
    videos = [bubble for bubble in bubbles if bubble.message_type == "video"]
    assert len(videos) == 2


def test_plain_dark_or_blue_photo_without_play_button_stays_image():
    image = Image.new("RGB", (1080, 2340), (237, 237, 237))
    draw = ImageDraw.Draw(image)
    draw.rectangle((172, 420, 472, 960), fill=(24, 28, 36))
    draw.rectangle((172, 1326, 712, 1630), fill=(38, 102, 178))
    draw.rectangle((220, 460, 260, 500), fill=(245, 245, 245))

    png = _png_bytes(image)
    regions = media_regions_from_png(png)
    assert len(regions) == 2
    assert all(not region.has_play_button for region in regions)


def test_bottom_right_duration_badge_fallback_upgrades_clipped_video_to_video():
    image = Image.new("RGB", (1080, 2340), (237, 237, 237))
    draw = ImageDraw.Draw(image)
    draw.rectangle((172, 260, 472, 480), fill=(20, 20, 24))
    draw.rectangle((390, 442, 456, 466), fill=(245, 245, 245))
    png = _png_bytes(image)

    def fake_runner(cmd, **kwargs):
        del kwargs
        if "--psm" in cmd and "7" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"0:03\n", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=EMPTY_TSV, stderr="")

    bubbles, _ = parse_visual_chat_bubbles(png, runner=fake_runner)
    videos = [bubble for bubble in bubbles if bubble.message_type == "video"]
    assert len(videos) == 1
    assert videos[0].text == "0:03"
    assert video_duration_seconds_from_text(videos[0].text) == 3


def _settings(tmp_path) -> BridgeSettings:
    settings = BridgeSettings(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
        group_prefixes=(),
        self_display_names=("ZacksBot",),
        mention_names=("ZacksBot",),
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
        companion_enabled=False,
    )
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


class _FakeSurface:
    def __init__(self, messages):
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        del allowlisted_chats, self_display_names, group_prefixes
        return list(self.messages)

    def save_latest_video(self, chat_name):
        del chat_name
        return None

    def close(self):
        return None


def _msg(message_type: str, text: str, top: int, bottom: int) -> IncomingMessage:
    return IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type=message_type,
        text=text,
        received_at="2026-12-31T13:00:57Z",
        fingerprint=f"ocr:Tt:172,{top},472,{bottom}:{text}",
        left=172,
        top=top,
        right=472,
        bottom=bottom,
    )


def test_legacy_mixed_case_visual_snapshot_does_not_shadow_updated_snapshot(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    with ledger.connection() as db:
        db.execute(
            "INSERT INTO chat_visual_snapshots(chat_name, bubbles_json, updated_at) VALUES (?,?,?)",
            (
                "Tt",
                json.dumps(
                    [
                        {
                            "text": "[视频]",
                            "message_type": "video",
                            "left": 372,
                            "right": 628,
                            "top": 1558,
                            "bottom": 1862,
                        }
                    ]
                ),
                "2026-12-30T16:23:43Z",
            ),
        )

    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_FakeSurface([]),
        chat_surface_factory=lambda: _FakeSurface(
            [
                _msg("image", "[图片]", 1478, 2018),
                _msg("text", "这个是什么音乐", 2054, 2150),
            ]
        ),
    )
    first = reader.sweep(deadline=10**9)
    assert len(first) == 2

    reader.chat_surface_factory = lambda: _FakeSurface(
        [
            _msg("image", "[图片]", 782, 1322),
            _msg("text", "这个是什么音乐", 1360, 1456),
        ]
    )
    second = reader.sweep(deadline=10**9)
    assert second == []

    reader.chat_surface_factory = lambda: _FakeSurface(
        [
            _msg("image", "[图片]", 246, 462),
            _msg("text", "这个是什么音乐", 517, 578),
            _msg("video", "[视频] 0:03", 1326, 1630),
            _msg("text", "这个视频剪辑成炫酷的动漫风", 1685, 1746),
        ]
    )
    third = reader.sweep(deadline=10**9)
    assert len(third) == 2
    texts = [ledger.get_inbound(eid)["text"] for eid in third]
    assert texts == ["[视频] 0:03", "这个视频剪辑成炫酷的动漫风"]


def test_chat_list_empty_ocr_preview_uses_visual_digest_and_detects_new_message():
    lines = [OcrBox(text="Tt", left=206, top=469, right=245, bottom=503)]

    img1 = Image.new("RGB", (1080, 2340), (255, 255, 255))
    d1 = ImageDraw.Draw(img1)
    d1.rectangle((210, 540, 620, 575), fill=(175, 175, 175))
    d1.rectangle((910, 470, 1020, 500), fill=(175, 175, 175))

    img2 = Image.new("RGB", (1080, 2340), (255, 255, 255))
    d2 = ImageDraw.Draw(img2)
    d2.rectangle((210, 540, 880, 575), fill=(150, 150, 150))
    d2.rectangle((910, 470, 1020, 500), fill=(175, 175, 175))

    rows1 = parse_chat_list_rows(lines, png=_png_bytes(img1), screen_size=(1080, 2340))
    rows1_again = parse_chat_list_rows(lines, png=_png_bytes(img1), screen_size=(1080, 2340))
    rows2 = parse_chat_list_rows(lines, png=_png_bytes(img2), screen_size=(1080, 2340))

    assert len(rows1) == 1
    assert len(rows2) == 1
    assert rows1[0].preview_digest.startswith("visual:")
    assert rows1[0].preview_digest == rows1_again[0].preview_digest
    assert rows2[0].preview_digest != rows1[0].preview_digest


def test_chat_should_open_never_skips_empty_or_legacy_empty_preview_digest():
    assert chat_list_preview_digest("", "") == ""
    now = datetime(2026, 12, 31, 13, 10, tzinfo=UTC)
    empty_row = ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest="",
    )
    legacy_row = ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest=EMPTY_CHAT_LIST_PREVIEW_DIGEST,
    )
    visual_row = ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest="visual:1234567890abcdef",
    )
    assert chat_should_open(
        visible_row=empty_row,
        previous_digest="",
        last_scanned_at=now - timedelta(seconds=10),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=False,
        has_pending_video=False,
    ) == (True, "preview_unreadable")
    assert chat_should_open(
        visible_row=legacy_row,
        previous_digest=EMPTY_CHAT_LIST_PREVIEW_DIGEST,
        last_scanned_at=now - timedelta(seconds=10),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=False,
        has_pending_video=False,
    ) == (True, "preview_unreadable")
    assert chat_should_open(
        visible_row=visual_row,
        previous_digest=EMPTY_CHAT_LIST_PREVIEW_DIGEST,
        last_scanned_at=now - timedelta(seconds=10),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=False,
        has_pending_video=False,
    ) == (True, "preview_changed")


def test_outbound_copy_has_no_tennis_only_restriction():
    all_replies = [COMPANION_FALLBACK_REPLY, *MEDIA_HINT_REPLIES.values()]
    for text in all_replies:
        assert "网球" not in text
        assert "打球" not in text
        assert len(text) <= MAX_OUTBOUND_CHARS
