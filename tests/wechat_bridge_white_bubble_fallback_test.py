"""Incoming white-bubble fallback OCR and distinct visual-bubble merging."""

from __future__ import annotations

import io
import subprocess

import pytest
from PIL import Image, ImageDraw

from wechat_bridge.reader import (
    IncomingMessage,
    _merge_messages,
    visual_messages_without_notification_duplicates,
)
from wechat_bridge.visual_chat import (
    WHITE_BUBBLE_FALLBACK_MAX,
    detect_left_white_text_bubbles,
    parse_visual_chat_bubbles,
    reset_white_bubble_ocr_cache,
)

CHAT_BACKGROUND = (237, 237, 237)
OUTGOING_GREEN = (149, 236, 105)
INBOUND_WHITE = (255, 255, 255)
TEXT_INK = (20, 20, 20)
SCREEN = (1080, 2340)
TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)
GREEN_BUBBLE = (560, 1497, 1000, 1692)
WHITE_BUBBLES = (
    (172, 1754, 451, 1862),
    (172, 2047, 451, 2155),
)


@pytest.fixture(autouse=True)
def _reset_fallback_cache():
    reset_white_bubble_ocr_cache()
    yield
    reset_white_bubble_ocr_cache()


def _tsv_line(
    text: str,
    *,
    left: int,
    top: int,
    width: int,
    height: int,
    line_num: int,
) -> str:
    return f"5\t1\t1\t1\t{line_num}\t1\t{left}\t{top}\t{width}\t{height}\t92\t{text}"


def _draw_text_bar(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    *,
    inset: int = 36,
) -> None:
    left, top, right, _bottom = box
    draw.rectangle((left + 24, top + 36, right - inset, top + 68), fill=TEXT_INK)


def _screenshot_with_white_bubbles(
    white_boxes: tuple[tuple[int, int, int, int], ...] = WHITE_BUBBLES,
) -> tuple[Image.Image, bytes]:
    image = Image.new("RGB", SCREEN, CHAT_BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(GREEN_BUBBLE, radius=16, fill=OUTGOING_GREEN)
    for index, box in enumerate(white_boxes):
        draw.rounded_rectangle(box, radius=16, fill=INBOUND_WHITE)
        _draw_text_bar(draw, box, inset=36 + index * 8)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return image, buffer.getvalue()


def _is_full_chat_crop(size: tuple[int, int]) -> bool:
    return size[0] >= 600 and size[1] >= 1200


def test_detect_left_white_text_bubbles_finds_isolated_inbound_bubbles():
    image, _png = _screenshot_with_white_bubbles()
    detected = detect_left_white_text_bubbles(image)
    assert len(detected) == 2
    for found, expected in zip(detected, WHITE_BUBBLES, strict=True):
        assert abs(found[0] - expected[0]) <= 8
        assert abs(found[1] - expected[1]) <= 4
        assert abs(found[2] - expected[2]) <= 8
        assert abs(found[3] - expected[3]) <= 4


def test_fallback_ocr_recovers_missed_white_bubbles_and_caches():
    _image, png = _screenshot_with_white_bubbles()
    calls: list[tuple[int, int]] = []

    def fake_run(command, **kwargs):
        with Image.open(command[1]) as cropped:
            calls.append(cropped.size)
        if _is_full_chat_crop(calls[-1]):
            tsv = "\n".join(
                [
                    TSV_HEADER,
                    _tsv_line("晚上7:33", left=470, top=1680, width=140, height=28, line_num=1),
                    "",
                ]
            )
            return subprocess.CompletedProcess(command, 0, tsv, "")
        tsv = "\n".join(
            [
                TSV_HEADER,
                _tsv_line("4轻松松弛", left=16, top=20, width=180, height=36, line_num=1),
                "",
            ]
        )
        return subprocess.CompletedProcess(command, 0, tsv, "")

    bubbles, size = parse_visual_chat_bubbles(png, runner=fake_run, media_regions=[])
    assert size == SCREEN
    inbound = [item for item in bubbles if item.side == "left" and item.message_type == "text"]
    assert [item.text for item in inbound] == ["4轻松松弛", "4轻松松弛"]
    assert inbound[0].top < inbound[1].top
    fallback_calls = [item for item in calls if not _is_full_chat_crop(item)]
    assert len(fallback_calls) == 2

    calls.clear()
    cached, _size = parse_visual_chat_bubbles(png, runner=fake_run, media_regions=[])
    cached_inbound = [
        item for item in cached if item.side == "left" and item.message_type == "text"
    ]
    assert [item.text for item in cached_inbound] == ["4轻松松弛", "4轻松松弛"]
    assert [item for item in calls if not _is_full_chat_crop(item)] == []


def test_fallback_respects_per_sweep_cap_and_prefers_newest_bubbles():
    boxes = tuple((172, 400 + index * 160, 451, 508 + index * 160) for index in range(5))
    _image, png = _screenshot_with_white_bubbles(boxes)
    fallback_tops: list[int] = []

    def fake_run(command, **kwargs):
        with Image.open(command[1]) as cropped:
            size = cropped.size
        if _is_full_chat_crop(size):
            return subprocess.CompletedProcess(command, 0, TSV_HEADER + "\n", "")
        fallback_tops.append(size[1])
        tsv = "\n".join(
            [
                TSV_HEADER,
                _tsv_line("4轻松松弛", left=16, top=20, width=180, height=36, line_num=1),
                "",
            ]
        )
        return subprocess.CompletedProcess(command, 0, tsv, "")

    bubbles, _size = parse_visual_chat_bubbles(png, runner=fake_run, media_regions=[])
    inbound = [item for item in bubbles if item.side == "left" and item.message_type == "text"]
    assert len(fallback_tops) == WHITE_BUBBLE_FALLBACK_MAX
    assert len(inbound) == WHITE_BUBBLE_FALLBACK_MAX
    recovered_tops = sorted(item.top for item in inbound)
    expected_newest = sorted(box[1] for box in boxes[-WHITE_BUBBLE_FALLBACK_MAX:])
    for found, expected in zip(recovered_tops, expected_newest, strict=True):
        assert abs(found - expected) <= 4
    assert all(item.top > boxes[0][1] + 20 for item in inbound)


def test_fallback_skips_when_disabled_or_tsv_is_explicit():
    _image, png = _screenshot_with_white_bubbles()
    calls: list[tuple[int, int]] = []

    def fake_run(command, **kwargs):
        with Image.open(command[1]) as cropped:
            calls.append(cropped.size)
        return subprocess.CompletedProcess(command, 0, TSV_HEADER + "\n", "")

    disabled, _size = parse_visual_chat_bubbles(
        png,
        runner=fake_run,
        media_regions=[],
        enable_bubble_fallback=False,
    )
    assert [item for item in disabled if item.side == "left"] == []
    assert len(calls) == 1
    assert _is_full_chat_crop(calls[0])

    calls.clear()
    explicit, _size = parse_visual_chat_bubbles(
        png,
        tsv=TSV_HEADER + "\n",
        runner=fake_run,
        media_regions=[],
    )
    assert explicit == []
    assert calls == []


def _visual_message(*, text: str, top: int, fingerprint: str | None = None) -> IncomingMessage:
    return IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text=text,
        received_at="1710000000000",
        fingerprint=fingerprint or f"ocr:Tt:172,{top},451,{top + 108}:{text}",
    )


def test_merge_messages_keeps_identical_visual_bubbles_and_dedupes_notification():
    first = _visual_message(text="4轻松松弛", top=1754)
    second = _visual_message(text="4轻松松弛", top=2047)
    merged_visual = _merge_messages([], [first, second])
    assert [item.fingerprint for item in merged_visual] == [first.fingerprint, second.fingerprint]

    notification = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="4轻松松弛",
        received_at="1710000000000",
        fingerprint="notification:Tt:Tt:4轻松松弛:1710000000000",
    )
    merged_cross = _merge_messages([notification], [first])
    assert merged_cross == [notification]

    kept = visual_messages_without_notification_duplicates([notification], [first])
    assert kept == []
    unique_ocr = _visual_message(text="另一条", top=1200)
    kept_unique = visual_messages_without_notification_duplicates(
        [notification],
        [first, unique_ocr],
        chat_name="Tt",
    )
    assert kept_unique == [unique_ocr]
