"""Chat-list OCR crop must keep the pinned first row and exclude the app bar."""

from __future__ import annotations

import io

from PIL import Image, ImageDraw

from wechat_bridge.matching import is_noise_chat_title, matches_group_prefix
from wechat_bridge.reader import parse_chat_list_rows
from wechat_bridge.visual_chat import OcrBox, chat_list_ocr_bounds

SCREEN = (1080, 2340)
# Measured on the 2027-01-01 14:53 1080x2340 chat-list screenshot.
APP_BAR_TEXT_BOTTOM = 188
APP_BAR_ICON_BOTTOM = 192
PINNED_ROW1_TITLE_TOP = 280
PINNED_ROW1_TITLE_BOTTOM = 320
PINNED_ROW1_PREVIEW_TOP = 345
PINNED_ROW1_PREVIEW_BOTTOM = 377
ROW2_TITLE_TOP = 474
UNREAD_RED = (250, 81, 81)


def _box(
    text: str,
    *,
    top: int,
    bottom: int,
    left: int = 206,
    right: int = 688,
) -> OcrBox:
    return OcrBox(text=text, left=left, top=top, right=right, bottom=bottom)


def _png_with_pinned_unread_badge() -> bytes:
    image = Image.new("RGB", SCREEN, (237, 237, 237))
    draw = ImageDraw.Draw(image)
    # Unread badge on pinned row #1, measured at x=156..182, y=255..281.
    draw.ellipse((156, 255, 182, 281), fill=UNREAD_RED)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_chat_list_ocr_top_stays_below_app_bar_and_above_pinned_first_title():
    left, top, right, bottom = chat_list_ocr_bounds(*SCREEN)
    assert left == round(SCREEN[0] * 0.175)
    assert right == round(SCREEN[0] * 0.96)
    assert bottom == round(SCREEN[1] * 0.91)
    # Below 微信(11) and its header icons, above the pinned first-row title.
    assert APP_BAR_ICON_BOTTOM < top < PINNED_ROW1_TITLE_TOP
    assert top > APP_BAR_TEXT_BOTTOM
    # The old top, y=304, sliced through the title ink at y=280..320.
    assert top < 304
    assert not (PINNED_ROW1_TITLE_TOP <= top <= PINNED_ROW1_TITLE_BOTTOM)


def test_pinned_first_row_with_mention_preview_is_parsed_as_zacks_group():
    lines = [
        _box(
            "Zacks网球场预定小助手",
            top=PINNED_ROW1_TITLE_TOP,
            bottom=PINNED_ROW1_TITLE_BOTTOM,
        ),
        _box("下午1:23", top=278, bottom=304, left=913, right=1034),
        _box(
            "[有人@我] Tt: 私聊小程序给我看下",
            top=PINNED_ROW1_PREVIEW_TOP,
            bottom=PINNED_ROW1_PREVIEW_BOTTOM,
            left=208,
            right=760,
        ),
        _box("Zacks网球场预定小助手_2群", top=ROW2_TITLE_TOP, bottom=514),
        _box("中午12:20", top=476, bottom=512, left=900, right=1030),
        _box("@所有人 1. Zacks 放假升级", top=540, bottom=575, left=206, right=820),
        _box("Zacks 大沙河限定免费", top=667, bottom=708),
    ]
    rows = parse_chat_list_rows(
        lines,
        png=_png_with_pinned_unread_badge(),
        screen_size=SCREEN,
    )
    names = [row.chat_name for row in rows]
    assert names[0] == "Zacks网球场预定小助手"
    assert matches_group_prefix(rows[0].chat_name, ("Zacks", "zacks"))
    assert rows[0].has_unread is True
    assert "[有人@我]" in rows[0].preview_text
    assert "微信" not in names
    assert "微信(11)" not in names
    assert names[1:] == ["Zacks网球场预定小助手_2群", "Zacks 大沙河限定免费"]


def test_clipped_pinned_title_garbage_is_noise_and_app_bar_is_not_a_chat():
    assert is_noise_chat_title("LB AGING ENS AINA SANS OSI ST")
    # Crop top must exclude the app bar so 微信(11) never becomes the first OCR line.
    _left, top, _right, _bottom = chat_list_ocr_bounds(*SCREEN)
    assert top > APP_BAR_TEXT_BOTTOM
