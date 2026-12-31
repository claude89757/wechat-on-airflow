"""Regression tests for visual reappearance dedup, 2-char CJK OCR fallback, and chat-list scan."""

from __future__ import annotations

import io
import subprocess

import pytest
from PIL import Image, ImageDraw

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import (
    OcrBox,
    chat_list_ocr_bounds,
    chat_list_row_has_unread,
    cluster_ocr_bubbles,
    is_suspicious_ascii_ocr_box,
    parse_visual_chat_bubbles,
    png_rgb_pixels,
    reset_white_bubble_ocr_cache,
)

SCREEN = (1080, 2340)
CHAT_BACKGROUND = (237, 237, 237)
INBOUND_WHITE = (255, 255, 255)
TEXT_INK = (20, 20, 20)
UNREAD_RED = (250, 81, 81)
TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


@pytest.fixture(autouse=True)
def _reset_fallback_cache():
    reset_white_bubble_ocr_cache()
    yield
    reset_white_bubble_ocr_cache()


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
    def __init__(self, messages: list[IncomingMessage]) -> None:
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        del allowlisted_chats, self_display_names, group_prefixes
        return list(self.messages)

    def save_latest_video(self, chat_name: str) -> None:
        del chat_name

    def close(self) -> None:
        return None


def _bubble(
    text: str,
    *,
    left: int = 206,
    top: int = 1944,
    right: int = 237,
    bottom: int = 1979,
    received_at: str = "2027-01-01T01:53:01Z",
) -> IncomingMessage:
    return IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text=text,
        received_at=received_at,
        fingerprint=f"ocr:Tt:{left},{top},{right},{bottom}:{text}",
        left=left,
        top=top,
        right=right,
        bottom=bottom,
    )


# ---------------------------------------------------------------------------
# 1. Repeated short messages at identical bottom coordinates across rounds
# ---------------------------------------------------------------------------


def test_repeated_short_messages_at_same_bottom_coords_are_not_swallowed(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_FakeSurface([]),
        chat_surface_factory=lambda: _FakeSurface(
            [
                _bubble("hi", received_at="2026-12-30T13:23:33Z"),
                _bubble(
                    "2",
                    left=204,
                    top=2080,
                    right=226,
                    bottom=2114,
                    received_at="2026-12-30T13:23:33Z",
                ),
            ]
        ),
    )

    first = reader.sweep(deadline=10**9)
    assert len(first) == 2

    # Same frame unchanged -> still deduplicated
    assert reader.sweep(deadline=10**9) == []

    # Vertical scroll shift -> still deduplicated
    reader.chat_surface_factory = lambda: _FakeSurface(
        [
            _bubble("hi", top=1600, bottom=1635, received_at="2026-12-30T13:24:00Z"),
            _bubble(
                "2",
                left=204,
                top=1736,
                right=226,
                bottom=1770,
                received_at="2026-12-30T13:24:00Z",
            ),
        ]
    )
    assert reader.sweep(deadline=10**9) == []

    # Later conversation pushes those messages off screen
    reader.chat_surface_factory = lambda: _FakeSurface(
        [
            _bubble(
                "视频已剪好",
                left=204,
                top=1800,
                right=420,
                bottom=1842,
                received_at="2026-12-31T17:39:00Z",
            )
        ]
    )
    middle = reader.sweep(deadline=10**9)
    assert len(middle) == 1

    # User sends "hi" and "2" again at the EXACT same bottom coordinates
    reader.chat_surface_factory = lambda: _FakeSurface(
        [
            _bubble("hi", received_at="2027-01-01T01:53:01Z"),
            _bubble(
                "2",
                left=204,
                top=2080,
                right=226,
                bottom=2114,
                received_at="2027-01-01T01:53:01Z",
            ),
        ]
    )
    reappeared = reader.sweep(deadline=10**9)
    assert len(reappeared) == 2
    assert set(reappeared).isdisjoint(set(first))
    texts = [ledger.get_inbound(eid)["text"] for eid in reappeared]
    assert texts == ["hi", "2"]

    # Immediate next sweep with the same screen does NOT re-record them
    assert reader.sweep(deadline=10**9) == []


# ---------------------------------------------------------------------------
# 2. 2-char CJK bubble ("在么") misread as "TEA" triggers chi_sim fallback
# ---------------------------------------------------------------------------


def test_short_all_caps_tea_box_is_suspicious_while_real_short_replies_stay_valid():
    tea_box = OcrBox(text="TEA", left=203, top=2080, right=291, bottom=2122, conf=72.0)
    tea_no_conf = OcrBox(text="TEA", left=203, top=2080, right=291, bottom=2122)
    assert is_suspicious_ascii_ocr_box(tea_box) is True
    assert is_suspicious_ascii_ocr_box(tea_no_conf) is True

    # Real short replies and high-confidence English MUST remain valid
    valid_boxes = (
        OcrBox(text="hi", left=206, top=1944, right=237, bottom=1979, conf=91.0),
        OcrBox(text="HI", left=206, top=1944, right=246, bottom=1979, conf=80.0),
        OcrBox(text="ok", left=204, top=600, right=256, bottom=642, conf=88.0),
        OcrBox(text="OK", left=204, top=600, right=260, bottom=642, conf=90.0),
        OcrBox(text="2", left=204, top=2080, right=226, bottom=2114, conf=95.0),
        OcrBox(text="HELLO", left=204, top=700, right=344, bottom=742, conf=93.0),
        OcrBox(text="LOL", left=204, top=700, right=290, bottom=742, conf=92.0),
        OcrBox(text="在么", left=203, top=2080, right=291, bottom=2122, conf=86.0),
    )
    for box in valid_boxes:
        assert is_suspicious_ascii_ocr_box(box) is False, f"should not reject {box}"

    bubbles = cluster_ocr_bubbles([valid_boxes[0], tea_box], screen_width=1080)
    assert [b.text for b in bubbles] == ["hi"]


def test_white_bubble_fallback_retries_chi_sim_when_mixed_ocr_misreads_tea():
    image = Image.new("RGB", SCREEN, CHAT_BACKGROUND)
    draw = ImageDraw.Draw(image)
    bubble_box = (172, 2040, 326, 2164)
    draw.rounded_rectangle(bubble_box, radius=16, fill=INBOUND_WHITE)
    draw.rectangle((196, 2080, 292, 2122), fill=TEXT_INK)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    png = buf.getvalue()

    langs_seen: list[str] = []

    def fake_run(command, **kwargs):
        del kwargs
        lang = command[command.index("-l") + 1]
        langs_seen.append(lang)
        with Image.open(command[1]) as cropped:
            is_full = cropped.size[0] >= 600 and cropped.size[1] >= 1200
        if is_full:
            # Full chat OCR misreads "在么" as "TEA" at (203,2080,291,2122)
            # Crop origin_x = round(1080 * 0.145) = 157, origin_y = round(2340 * 0.105) = 246
            tsv = "\n".join(
                [
                    TSV_HEADER,
                    "5\t1\t1\t1\t1\t1\t46\t1834\t88\t42\t72\tTEA",
                    "",
                ]
            )
            return subprocess.CompletedProcess(command, 0, tsv, "")
        if lang == "chi_sim+eng":
            # First padded-bubble pass still misreads "TEA"
            tsv = "\n".join(
                [
                    TSV_HEADER,
                    "5\t1\t1\t1\t1\t1\t24\t40\t88\t42\t72\tTEA",
                    "",
                ]
            )
            return subprocess.CompletedProcess(command, 0, tsv, "")
        # Second pass (chi_sim) reads the Chinese text accurately
        tsv = "\n".join(
            [
                TSV_HEADER,
                "5\t1\t1\t1\t1\t1\t24\t40\t88\t42\t88\t在么",
                "",
            ]
        )
        return subprocess.CompletedProcess(command, 0, tsv, "")

    bubbles, _size = parse_visual_chat_bubbles(png, runner=fake_run, media_regions=[])
    inbound = [b for b in bubbles if b.side == "left" and b.message_type == "text"]
    assert [b.text for b in inbound] == ["在么"]
    assert "chi_sim" in langs_seen


# ---------------------------------------------------------------------------
# 3. Chat-list unread red-pixel detection & title OCR crop left edge
# ---------------------------------------------------------------------------


def test_chat_list_unread_ignores_avatar_red_art_and_detects_real_badges():
    image = Image.new("RGB", SCREEN, "white")
    draw = ImageDraw.Draw(image)
    # Row 0 (y=594..789): red art inside left of group avatar (x=54..57, y=670..676 -> 28px)
    draw.rectangle((54, 670, 57, 676), fill=UNREAD_RED)
    # Row 1 (y=789..983): tiny 16px red speckle inside upper-right of avatar
    draw.rectangle((140, 820, 143, 823), fill=UNREAD_RED)
    # Row 2 (y=983..1160): real WeChat red unread dot at top-right corner of avatar (x=156..182)
    draw.ellipse((156, 1014, 182, 1040), fill=UNREAD_RED)
    # Row 3 (y=1160..1359): real numeric unread badge pill (x=107..184)
    draw.rounded_rectangle((107, 1218, 184, 1265), radius=16, fill=UNREAD_RED)

    buf = io.BytesIO()
    image.save(buf, format="PNG")
    pixels, width, height = png_rgb_pixels(buf.getvalue()) or ([], 0, 0)

    assert (
        chat_list_row_has_unread(pixels, width=width, height=height, row_bounds=(0, 594, 1080, 789))
        is False
    )
    assert (
        chat_list_row_has_unread(pixels, width=width, height=height, row_bounds=(0, 789, 1080, 983))
        is False
    )
    assert (
        chat_list_row_has_unread(
            pixels, width=width, height=height, row_bounds=(0, 983, 1080, 1160)
        )
        is True
    )
    assert (
        chat_list_row_has_unread(
            pixels, width=width, height=height, row_bounds=(0, 1160, 1080, 1359)
        )
        is True
    )


def test_chat_list_ocr_bounds_clears_unread_badge_column():
    left, _top, _right, _bottom = chat_list_ocr_bounds(*SCREEN)
    # Real unread badges extend up to x=184 on 1080px; titles begin around x=204.
    assert 185 <= left <= 200
