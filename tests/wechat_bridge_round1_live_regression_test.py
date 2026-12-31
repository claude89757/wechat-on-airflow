"""Round-1 live WeChat 8.0.80 regressions: dedup, mentions, media, sweep, tone."""

from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

from wechat_bridge.companion import SYSTEM_PROMPT
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.matching import extract_user_reply_text, mentions_bot
from wechat_bridge.reader import (
    AppiumChatSurface,
    InboundReader,
    IncomingMessage,
    visual_bubbles_to_messages,
)
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import (
    OcrBox,
    cluster_ocr_bubbles,
    detect_left_media_regions,
    parse_visual_chat_bubbles,
)

CHAT_BACKGROUND = (237, 237, 237)
INBOUND_WHITE = (255, 255, 255)
SCREEN = (1080, 2340)
TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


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
        companion_enabled=False,
    )
    values.update(overrides)
    settings = BridgeSettings(**values)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


class FakeSurface:
    def __init__(self, messages):
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        return None

    def close(self):
        return None


def _mention_bubble(
    *,
    left: int,
    right: int,
    top: int,
    bottom: int,
    sender: str = "Tt",
) -> IncomingMessage:
    text = "@Zacks hi"
    return IncomingMessage(
        chat_name="Zacks视频测试",
        sender=sender,
        message_type="text",
        text=text,
        received_at="1710000000000",
        fingerprint=f"ocr:Zacks视频测试:{left},{top},{right},{bottom}:{text}",
        is_group=True,
        left=left,
        top=top,
        right=right,
        bottom=bottom,
    )


def test_alternating_text_and_bubble_bounds_do_not_duplicate_replies(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    text_bounds = _mention_bubble(left=204, right=412, top=1116, bottom=1158, sender="Tt")
    bubble_bounds = _mention_bubble(left=156, right=447, top=1116, bottom=1224, sender="unknown")
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([]),
        chat_surface_factory=lambda: FakeSurface([text_bounds]),
    )
    recorded: list[str] = []
    recorded.extend(reader.sweep(deadline=10**9))
    reader.chat_surface_factory = lambda: FakeSurface([bubble_bounds])
    recorded.extend(reader.sweep(deadline=10**9))
    reader.chat_surface_factory = lambda: FakeSurface([text_bounds])
    recorded.extend(reader.sweep(deadline=10**9))
    reader.chat_surface_factory = lambda: FakeSurface([bubble_bounds])
    recorded.extend(reader.sweep(deadline=10**9))
    assert len(recorded) == 1
    stored = ledger.get_inbound(recorded[0])
    assert stored is not None
    assert stored["text"] == "@Zacks hi"


def test_second_identical_mention_is_recorded_when_screen_count_increases(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    first = _mention_bubble(left=204, right=412, top=1116, bottom=1158)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([]),
        chat_surface_factory=lambda: FakeSurface([first]),
    )
    assert len(reader.sweep(deadline=10**9)) == 1
    second = _mention_bubble(left=156, right=447, top=1280, bottom=1388)
    reader.chat_surface_factory = lambda: FakeSurface([first, second])
    again = reader.sweep(deadline=10**9)
    assert len(again) == 1


def test_extract_user_reply_text_keeps_multiline_mention_body():
    text = "@zacks你能帮我做什么\n帮我看看发球"
    extracted = extract_user_reply_text(text)
    assert extracted == text
    assert mentions_bot(extracted, ("Zacks",))
    quoted = extract_user_reply_text("引用 昨天的视频\n帮我看看发球")
    assert quoted == "帮我看看发球"
    wrapped = extract_user_reply_text("「先看这段」\n帮我剪辑")
    assert wrapped == "帮我剪辑"


def _tsv_line(text: str, *, left: int, top: int, width: int, height: int, line_num: int) -> str:
    return f"5\t1\t1\t1\t{line_num}\t1\t{left}\t{top}\t{width}\t{height}\t92\t{text}"


def _group_media_screenshot() -> Image.Image:
    image = Image.new("RGB", SCREEN, CHAT_BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.ellipse((28, 360, 132, 464), fill=(80, 80, 80))
    draw.rectangle((176, 400, 620, 980), fill=(36, 48, 62))
    draw.rectangle((210, 470, 300, 510), fill=(220, 220, 220))
    draw.rectangle((240, 620, 420, 670), fill=(200, 80, 80))
    draw.rectangle((260, 800, 500, 850), fill=(90, 140, 90))
    draw.ellipse((28, 1080, 132, 1184), fill=(80, 80, 80))
    draw.rounded_rectangle((176, 1120, 360, 1210), radius=16, fill=INBOUND_WHITE)
    draw.rectangle((196, 1148, 230, 1182), fill=(40, 40, 40))
    draw.ellipse((372, 1148, 392, 1168), fill=(220, 40, 40))
    draw.rounded_rectangle((408, 1136, 520, 1194), radius=12, fill=(210, 210, 210))
    return image


def test_group_image_and_voice_attach_sender_and_collapse_media():
    image = _group_media_screenshot()
    getter = getattr(image, "get_flattened_data", None) or image.getdata
    pixels = list(getter())
    regions = detect_left_media_regions(pixels, width=SCREEN[0], height=SCREEN[1])
    assert regions
    lines = [
        OcrBox(text="Tt", left=175, top=368, right=203, bottom=392),
        OcrBox(text="发球", left=220, top=478, right=290, bottom=508),
        OcrBox(text="动作", left=250, top=628, right=400, bottom=662),
        OcrBox(text="截图", left=270, top=808, right=480, bottom=842),
        OcrBox(text="Tt", left=175, top=1088, right=203, bottom=1112),
        OcrBox(text='2"', left=236, top=1148, right=268, bottom=1178),
        OcrBox(text="转文字", left=420, top=1148, right=500, bottom=1178),
    ]
    bubbles = cluster_ocr_bubbles(
        lines,
        screen_width=SCREEN[0],
        media_regions=regions,
        image=image,
    )
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks视频测试",
        received_at="1710000000000",
        is_group=True,
        screen_width=SCREEN[0],
    )
    assert [(item.sender, item.message_type, item.text) for item in messages] == [
        ("Tt", "image", "[图片]"),
        ("Tt", "voice", '[语音] 2"'),
    ]
    assert not any(item.text == "Tt" for item in messages)
    assert not any(item.text == "转文字" for item in messages)
    image_messages = [item for item in messages if item.message_type == "image"]
    assert len(image_messages) == 1


def test_parse_visual_chat_collapses_embedded_image_ocr_fragments():
    image = _group_media_screenshot()
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    tsv = "\n".join(
        [
            TSV_HEADER,
            _tsv_line("Tt", left=175, top=368, width=28, height=24, line_num=1),
            _tsv_line("发球", left=220, top=478, width=70, height=30, line_num=2),
            _tsv_line("动作", left=250, top=628, width=150, height=34, line_num=3),
            _tsv_line("截图", left=270, top=808, width=210, height=34, line_num=4),
            _tsv_line("Tt", left=175, top=1088, width=28, height=24, line_num=5),
            _tsv_line('2"', left=236, top=1148, width=32, height=30, line_num=6),
            _tsv_line("转文字", left=420, top=1148, width=80, height=30, line_num=7),
        ]
    )
    bubbles, size = parse_visual_chat_bubbles(
        buffer.getvalue(),
        tsv=tsv,
        enable_bubble_fallback=False,
    )
    assert size == SCREEN
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks视频测试(4)",
        received_at="1",
        is_group=True,
        screen_width=SCREEN[0],
    )
    types = [item.message_type for item in messages]
    assert types.count("image") == 1
    assert types.count("voice") == 1
    assert all(item.sender == "Tt" for item in messages)


def test_target_chats_dedupe_allowlist_and_ocr_case_insensitively():
    surface = AppiumChatSurface.__new__(AppiumChatSurface)
    surface.ledger = None
    surface._recent_chat_names = lambda group_prefixes=(): ["Zacks视频测试(4)"]  # type: ignore[method-assign]
    targets = surface._target_chats(("Tt", "zacks视频测试"), ("Zacks",))
    assert targets == ["Tt", "zacks视频测试"]


def test_backed_off_prefix_group_is_skipped_before_open(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    ledger.record_chat_open_failure("Zacks深圳湾", reason="open_failed")
    surface = AppiumChatSurface.__new__(AppiumChatSurface)
    surface.ledger = ledger
    surface.clock = lambda: datetime.now(UTC)
    surface._recent_chat_names = lambda group_prefixes=(): ["Zacks深圳湾", "Zacks视频测试"]  # type: ignore[method-assign]
    targets = surface._target_chats(("Tt",), ("Zacks",))
    assert "Zacks深圳湾" not in targets
    assert "Zacks视频测试" in targets
    assert surface._should_skip_backed_off_chat("zacks深圳湾", ("Tt",)) is True


def test_companion_prompt_is_friendly_and_concise():
    assert "一句" in SYSTEM_PROMPT
    assert "最多两句" in SYSTEM_PROMPT
    assert "友好、礼貌、自然" in SYSTEM_PROMPT
    assert "在的，发视频或者直接说需求就行" in SYSTEM_PROMPT
    assert "说事就行" not in SYSTEM_PROMPT
