"""Round-2 live WeChat 8.0.80 regressions: voice OCR, backoff case, lease pairing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

from wechat_bridge.ledger import CHAT_OPEN_BACKOFF_SECONDS, BridgeLedger
from wechat_bridge.reader import InboundReader, IncomingMessage, visual_bubbles_to_messages
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import OcrBox, cluster_ocr_bubbles, parse_visual_chat_bubbles

CHAT_BACKGROUND = (237, 237, 237)
INBOUND_WHITE = (255, 255, 255)
SCREEN = (1080, 2340)
TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)
GARBLED_VOICE_OCR = '*))2"@#x='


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


def _voice_screenshot() -> Image.Image:
    image = Image.new("RGB", SCREEN, CHAT_BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.ellipse((28, 860, 132, 964), fill=(80, 80, 80))
    draw.rounded_rectangle((168, 925, 375, 1035), radius=16, fill=INBOUND_WHITE)
    draw.polygon([(196, 960), (196, 1000), (228, 980)], fill=(20, 20, 20))
    draw.rectangle((236, 968, 268, 992), fill=(20, 20, 20))
    draw.ellipse((392, 968, 414, 990), fill=(220, 40, 40))
    draw.rounded_rectangle((424, 958, 530, 1002), radius=12, fill=(210, 210, 210))
    return image


def _tsv_line(text: str, *, left: int, top: int, width: int, height: int, line_num: int) -> str:
    return f"5\t1\t1\t1\t{line_num}\t1\t{left}\t{top}\t{width}\t{height}\t92\t{text}"


def test_garbled_wechat_voice_ocr_below_sender_label_is_kept():
    image = _voice_screenshot()
    lines = [
        OcrBox(text="Tt", left=176, top=878, right=203, bottom=901),
        OcrBox(text=GARBLED_VOICE_OCR, left=188, top=952, right=340, bottom=1008),
    ]
    bubbles = cluster_ocr_bubbles(
        lines,
        screen_width=SCREEN[0],
        image=image,
    )
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks视频测试(4)",
        received_at="1710000000000",
        is_group=True,
        screen_width=SCREEN[0],
    )
    sender_labels = [bubble for bubble in bubbles if bubble.role == "sender_label"]
    assert sender_labels
    assert sender_labels[0].text == "Tt"
    assert [(item.sender, item.message_type, item.text) for item in messages] == [
        ("Tt", "voice", '[语音] 2"'),
    ]
    assert not any(item.text == GARBLED_VOICE_OCR for item in messages)


def test_parse_visual_chat_keeps_garbled_voice_ocr_from_tsv():
    image = _voice_screenshot()
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    tsv = "\n".join(
        [
            TSV_HEADER,
            _tsv_line("Tt", left=176, top=878, width=27, height=23, line_num=1),
            _tsv_line(GARBLED_VOICE_OCR, left=188, top=952, width=152, height=56, line_num=2),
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
    assert [(item.sender, item.message_type, item.text) for item in messages] == [
        ("Tt", "voice", '[语音] 2"'),
    ]


def test_visual_voice_fallback_uses_unread_dot_when_ocr_has_no_duration():
    image = _voice_screenshot()
    lines = [
        OcrBox(text="Tt", left=176, top=878, right=203, bottom=901),
        OcrBox(text="*))@#x=", left=188, top=952, right=340, bottom=1008),
    ]
    bubbles = cluster_ocr_bubbles(
        lines,
        screen_width=SCREEN[0],
        image=image,
    )
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks视频测试(4)",
        received_at="1",
        is_group=True,
        screen_width=SCREEN[0],
    )
    assert [(item.sender, item.message_type, item.text) for item in messages] == [
        ("Tt", "voice", "[语音]"),
    ]


def _fail_count(ledger: BridgeLedger, chat_name: str) -> int:
    with ledger.connection() as database:
        rows = database.execute("SELECT chat_name, fail_count FROM chat_open_failures").fetchall()
    matched = [
        int(row["fail_count"] or 0)
        for row in rows
        if str(row["chat_name"]).strip().casefold() == chat_name.strip().casefold()
    ]
    return max(matched) if matched else 0


def test_chat_open_backoff_is_case_insensitive_and_caps_at_sixty_minutes(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    now = datetime(2026, 12, 31, 3, 0, tzinfo=UTC)
    with ledger.connection() as database:
        database.execute(
            """
            INSERT INTO chat_open_failures(
                chat_name, fail_count, next_attempt_at, last_error, updated_at
            ) VALUES (?,?,?,?,?)
            """,
            (
                "Zacks深圳湾",
                1,
                (now - timedelta(seconds=1))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
                "open_failed",
                now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            ),
        )
    expected_counts = (2, 3, 4)
    expected_backoff = CHAT_OPEN_BACKOFF_SECONDS[1:]
    for count, backoff in zip(expected_counts, expected_backoff, strict=True):
        retry_at = ledger.record_chat_open_failure("zacks深圳湾", reason="open_failed", now=now)
        assert _fail_count(ledger, "Zacks深圳湾") == count
        retry = datetime.fromisoformat(retry_at.replace("Z", "+00:00"))
        assert int((retry - now).total_seconds()) == backoff
        now = now + timedelta(seconds=backoff + 1)
    assert _fail_count(ledger, "zacks深圳湾") == 4
    assert ledger.chat_open_allowed("Zacks深圳湾", now=now - timedelta(seconds=2)) is False
    with ledger.connection() as database:
        stored = [
            str(row["chat_name"])
            for row in database.execute("SELECT chat_name FROM chat_open_failures")
        ]
    assert stored == ["zacks深圳湾"]
    ledger.record_chat_open_success("Zacks深圳湾")
    assert ledger.chat_open_allowed("zacks深圳湾", now=now) is True


def test_private_pre_video_text_sets_processing_lease(tmp_path):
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
    reader.sweep(deadline=10**9)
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
    video_row = ledger.get_inbound(video_ids[0])
    assert video_row is not None
    assert video_row["paired_text"] == "帮忙剪成竖屏"
    lease = ledger.get_task_lease_by_event(video_ids[0])
    assert lease is not None
    assert lease["state"] == "processing"


def test_private_video_without_pre_text_stays_awaiting_option(tmp_path):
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
                    message_type="video",
                    text="[视频]",
                    received_at="2026-12-30T13:26:40Z",
                    fingerprint="solo-video",
                )
            ]
        ),
        quota=None,
    )
    video_ids = reader.sweep(deadline=10**9)
    lease = ledger.get_task_lease_by_event(video_ids[0])
    assert lease is not None
    assert lease["state"] == "awaiting_option"
