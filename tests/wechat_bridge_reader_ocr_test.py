"""Huawei empty-hierarchy OCR, bubble splitting, and video classification."""

from __future__ import annotations

import ast
import logging
import subprocess
from pathlib import Path

from wechat_bridge.notifications import classify_message_type
from wechat_bridge.reader import parse_chat_page_source, visual_bubbles_to_messages
from wechat_bridge.visual_chat import (
    VISUAL_OCR_OMP_THREAD_LIMIT,
    VISUAL_OCR_TIMEOUT_SECONDS,
    ChatBubble,
    MediaRegion,
    OcrBox,
    chat_viewport_bounds,
    cluster_ocr_bubbles,
    detect_left_media_regions,
    is_time_divider,
    ocr_image_tsv,
    ocr_subprocess_env,
    parse_tesseract_tsv,
    run_tesseract_tsv,
)

ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = ROOT / "wechat_bridge/requirements.txt"
TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


def _tsv_line(
    text: str,
    *,
    left: int,
    top: int,
    width: int,
    height: int,
    line_num: int,
    block_num: int = 1,
) -> str:
    return f"5\t1\t{block_num}\t1\t{line_num}\t1\t{left}\t{top}\t{width}\t{height}\t92\t{text}"


def _chat_tsv() -> str:
    rows = [
        TSV_HEADER,
        _tsv_line("下午5:30", left=470, top=40, width=140, height=28, line_num=1, block_num=1),
        _tsv_line("0:32", left=210, top=180, width=54, height=24, line_num=2, block_num=2),
        _tsv_line(
            "这个视频换背景音乐",
            left=160,
            top=360,
            width=280,
            height=36,
            line_num=3,
            block_num=3,
        ),
        _tsv_line("收到", left=820, top=500, width=80, height=32, line_num=4, block_num=4),
    ]
    return "\n".join(rows) + "\n"


class _FakeCroppedImage:
    def __init__(self, parent: _FakeScreenshot, bounds: tuple[int, int, int, int]):
        self.parent = parent
        self.bounds = bounds

    def save(self, path: Path | str) -> None:
        Path(path).write_bytes(b"cropped-chat")
        self.parent.saved_bounds = self.bounds


class _FakeScreenshot:
    size = (1080, 2340)

    def __init__(self) -> None:
        self.saved_bounds: tuple[int, int, int, int] | None = None

    def crop(self, bounds: tuple[int, int, int, int]) -> _FakeCroppedImage:
        return _FakeCroppedImage(self, bounds)


def test_ocr_subprocess_env_defaults_omp_thread_limit(monkeypatch):
    monkeypatch.delenv("OMP_THREAD_LIMIT", raising=False)
    env = ocr_subprocess_env()
    assert env["OMP_THREAD_LIMIT"] == VISUAL_OCR_OMP_THREAD_LIMIT


def test_tesseract_receives_omp_thread_limit_and_safe_timeout(tmp_path, monkeypatch):
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs.get("env")
        captured["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(command, 0, TSV_HEADER + "\n", "")

    monkeypatch.delenv("OMP_THREAD_LIMIT", raising=False)
    image = tmp_path / "chat.png"
    image.write_bytes(b"png")
    run_tesseract_tsv(image, runner=fake_run)
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["OMP_THREAD_LIMIT"] == "1"
    assert captured["timeout"] == VISUAL_OCR_TIMEOUT_SECONDS
    assert captured["timeout"] > 8
    command = captured["command"]
    assert isinstance(command, list)
    assert command[0] == "tesseract"
    assert "tsv" in command


def test_ocr_timeout_logs_warning_instead_of_silent_empty(tmp_path, caplog):
    def fake_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout", 20))

    image = tmp_path / "chat.png"
    image.write_bytes(b"png")
    with caplog.at_level(logging.WARNING, logger="wechat_bridge.visual_chat"):
        result = run_tesseract_tsv(image, runner=fake_run)
    assert result == ""
    assert "chat OCR timed out" in caplog.text


def test_ocr_crops_chat_viewport_before_tesseract(monkeypatch):
    screenshot = _FakeScreenshot()
    captured: dict[str, object] = {}

    def fake_load(_png: bytes):
        return screenshot

    def fake_run(command, **kwargs):
        captured["env"] = kwargs.get("env")
        captured["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(command, 0, TSV_HEADER + "\n", "")

    monkeypatch.setattr("wechat_bridge.visual_chat._load_rgb_image", fake_load)
    monkeypatch.delenv("OMP_THREAD_LIMIT", raising=False)
    tsv, bounds, size = ocr_image_tsv(b"fake-png", runner=fake_run)
    assert size == (1080, 2340)
    assert bounds == chat_viewport_bounds(1080, 2340)
    assert screenshot.saved_bounds == bounds
    assert bounds[1] > 0
    assert bounds[3] < 2340
    assert bounds[3] >= 2150
    assert bounds[3] < 2180
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["OMP_THREAD_LIMIT"] == "1"
    assert tsv.startswith("level")


def test_inbound_text_containing_video_word_stays_text():
    assert classify_message_type("这个视频换背景音乐") == "text"
    source = """
    <hierarchy>
      <node bounds="[0,0][1080,2340]" text="">
        <node bounds="[160,700][520,760]" text="这个视频换背景音乐" />
      </node>
    </hierarchy>
    """
    parsed = parse_chat_page_source(source, chat_name="Tt")
    inbound = [item for item in parsed if not item.outgoing]
    assert [(item.message_type, item.text) for item in inbound] == [("text", "这个视频换背景音乐")]


def test_visual_parser_splits_left_video_and_text_and_ignores_outgoing():
    lines = parse_tesseract_tsv(_chat_tsv())
    bubbles = cluster_ocr_bubbles(lines, screen_width=1080)
    inbound = [item for item in bubbles if item.side == "left"]
    assert [(item.message_type, item.text) for item in inbound] == [
        ("video", "[视频]"),
        ("text", "这个视频换背景音乐"),
    ]
    assert all(item.side != "right" or item.text == "收到" for item in bubbles)
    assert not any(item.text == "下午5:30" for item in bubbles)
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Tt",
        received_at="1710000000000",
        is_group=False,
        screen_width=1080,
    )
    assert [(item.message_type, item.text) for item in messages] == [
        ("video", "[视频]"),
        ("text", "这个视频换背景音乐"),
    ]
    assert is_time_divider("下午5:30", centered=True)


def test_left_media_thumbnail_is_detected_as_video_region():
    width, height = 240, 420
    background = (237, 237, 237)
    pixels = [background] * (width * height)
    for y in range(80, 200):
        for x in range(36, 150):
            pixels[y * width + x] = (40 + (x % 30), 70, 90 + (y % 40))
    for y in range(128, 152):
        for x in range(82, 106):
            pixels[y * width + x] = (245, 245, 245)
    regions = detect_left_media_regions(
        pixels,
        width=width,
        height=height,
        viewport=(0, 40, 240, 380),
    )
    assert regions
    region = regions[0]
    assert region.left < width * 0.48
    bubbles = cluster_ocr_bubbles(
        [
            OcrBox(text="这个视频换背景音乐", left=40, top=230, right=180, bottom=260),
        ],
        screen_width=width,
        media_regions=[
            MediaRegion(
                left=region.left,
                top=region.top,
                right=region.right,
                bottom=region.bottom,
                has_play_button=region.has_play_button,
            )
        ],
    )
    inbound = [item for item in bubbles if item.side == "left"]
    assert any(item.message_type == "video" for item in inbound)
    assert any(
        item.message_type == "text" and item.text == "这个视频换背景音乐" for item in inbound
    )


def test_pillow_requirement_and_python_311_syntax():
    requirements = REQUIREMENTS.read_text(encoding="utf-8")
    assert "Pillow==13.0.0" in requirements
    for path in sorted((ROOT / "wechat_bridge").glob("*.py")):
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 11))


def test_visual_bubbles_keep_separate_fingerprints():
    bubbles = [
        ChatBubble(
            text="[视频]",
            left=80,
            top=120,
            right=260,
            bottom=280,
            side="left",
            message_type="video",
        ),
        ChatBubble(
            text="这个视频换背景音乐",
            left=90,
            top=320,
            right=400,
            bottom=360,
            side="left",
            message_type="text",
        ),
        ChatBubble(
            text="收到",
            left=800,
            top=400,
            right=980,
            bottom=440,
            side="right",
            message_type="text",
        ),
    ]
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Tt",
        received_at="1",
        is_group=False,
        screen_width=1080,
    )
    assert len(messages) == 2
    assert messages[0].fingerprint != messages[1].fingerprint
