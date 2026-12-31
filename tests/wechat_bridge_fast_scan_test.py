"""Chat-list gating, direct row taps, screenshot reuse, and notification priority."""

from __future__ import annotations

import io
import logging
import subprocess
from datetime import UTC, datetime, timedelta

from PIL import Image, ImageDraw

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.reader import (
    AppiumChatSurface,
    IncomingMessage,
    chat_should_open,
    merge_notified_target_chats,
    parse_chat_list_rows,
    prioritize_notified_chats,
)
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings, load_settings
from wechat_bridge.visual_chat import (
    ChatListRow,
    OcrBox,
    chat_list_preview_digest,
    chat_list_row_has_unread,
    parse_visual_chat_bubbles,
    png_rgb_pixels,
    reset_white_bubble_ocr_cache,
)

SCREEN = (1080, 2340)
UNREAD_RED = (250, 81, 81)
TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


def _ocr_box(text: str, *, top: int, left: int = 180, height: int = 32, width: int = 220) -> OcrBox:
    return OcrBox(text=text, left=left, top=top, right=left + width, bottom=top + height)


def _png_with_unread_dot(*, unread: bool = True) -> bytes:
    image = Image.new("RGB", SCREEN, "white")
    if unread:
        draw = ImageDraw.Draw(image)
        draw.ellipse((128, 318, 156, 346), fill=UNREAD_RED)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _chat_list_lines() -> list[OcrBox]:
    return [
        _ocr_box("Tt", top=330),
        _ocr_box("下午3:21", top=332, left=860, width=90),
        _ocr_box("今晚打球吗", top=372),
        _ocr_box("Zacks视频测试", top=510),
        _ocr_box("昨天", top=512, left=900, width=70),
        _ocr_box("你: 帮我剪一下", top=552),
    ]


def test_chat_list_rows_detect_unread_dot_preview_digest_and_tap_bounds():
    png = _png_with_unread_dot()
    rows = parse_chat_list_rows(_chat_list_lines(), png=png, screen_size=SCREEN)
    assert [row.chat_name for row in rows] == ["Tt", "Zacks视频测试"]
    first = rows[0]
    assert first.has_unread is True
    assert first.preview_text == "今晚打球吗"
    assert first.preview_digest == chat_list_preview_digest("今晚打球吗", "下午3:21")
    assert first.left == 0
    assert first.right == SCREEN[0]
    assert first.top < 330 < first.bottom
    tap_x, tap_y = first.tap_point(SCREEN[0])
    assert tap_x == int(SCREEN[0] * 0.45)
    assert tap_y == (first.top + first.bottom) // 2
    pixels, width, height = png_rgb_pixels(png) or ([], 0, 0)
    assert chat_list_row_has_unread(
        pixels,
        width=width,
        height=height,
        row_bounds=first.row_bounds,
    )
    assert rows[1].has_unread is False
    changed = chat_list_preview_digest("新消息", "下午3:22")
    assert changed != first.preview_digest


def test_chat_should_open_covers_gating_reasons():
    now = datetime(2026, 12, 31, 7, 0, tzinfo=UTC)
    row = ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest="abc",
        preview_text="hello",
    )
    unread = ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=True,
        preview_digest="abc",
    )
    skip, reason = chat_should_open(
        visible_row=row,
        previous_digest="abc",
        last_scanned_at=now - timedelta(seconds=30),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=False,
        has_pending_video=False,
    )
    assert (skip, reason) == (False, "chat_list_unchanged")
    assert chat_should_open(
        visible_row=unread,
        previous_digest="abc",
        last_scanned_at=now - timedelta(seconds=30),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=False,
        has_pending_video=False,
    ) == (True, "unread")
    assert chat_should_open(
        visible_row=row,
        previous_digest="old",
        last_scanned_at=now - timedelta(seconds=30),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=False,
        has_pending_video=False,
    ) == (True, "preview_changed")
    assert (
        chat_should_open(
            visible_row=row,
            previous_digest=None,
            last_scanned_at=None,
            now=now,
            full_scan_interval_seconds=300,
            has_notification=False,
            has_pending_video=False,
        )[0]
        is True
    )
    assert chat_should_open(
        visible_row=row,
        previous_digest="abc",
        last_scanned_at=now - timedelta(seconds=30),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=True,
        has_pending_video=False,
    ) == (True, "notification")
    assert chat_should_open(
        visible_row=row,
        previous_digest="abc",
        last_scanned_at=now - timedelta(seconds=30),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=False,
        has_pending_video=True,
    ) == (True, "pending_video")
    assert chat_should_open(
        visible_row=row,
        previous_digest="abc",
        last_scanned_at=now - timedelta(seconds=301),
        now=now,
        full_scan_interval_seconds=300,
        has_notification=False,
        has_pending_video=False,
    ) == (True, "full_scan_interval")
    assert chat_should_open(
        visible_row=row,
        previous_digest="abc",
        last_scanned_at=now - timedelta(seconds=30),
        now=now,
        full_scan_interval_seconds=0,
        has_notification=False,
        has_pending_video=False,
    ) == (True, "full_scan_disabled")


class _FakeDriver:
    current_package = "com.tencent.mm"

    def __init__(self, png: bytes):
        self.png = png
        self.screenshots = 0
        self.taps: list[tuple[int, int]] = []

    def get_screenshot_as_png(self) -> bytes:
        self.screenshots += 1
        return self.png

    def tap(self, points):
        self.taps.append(tuple(points[0]))

    def get_window_size(self):
        return {"width": SCREEN[0], "height": SCREEN[1]}


class _FakeOperator:
    def __init__(self, png: bytes):
        self.driver = _FakeDriver(png)
        self.search_calls: list[str] = []
        self.recent_calls: list[str] = []
        self.returned = 0

    def is_target_chat_open(self, chat_name):
        return False

    def is_at_main_page(self):
        return True

    def return_to_chats(self):
        self.returned += 1

    def is_contact_in_recent_chats(self, chat_name):
        self.recent_calls.append(chat_name)
        return False

    def _search_and_open_chat(self, chat_name):
        self.search_calls.append(chat_name)

    def close(self):
        return None


def _surface(png: bytes) -> AppiumChatSurface:
    surface = AppiumChatSurface.__new__(AppiumChatSurface)
    surface.operator = _FakeOperator(png)
    surface.device_name = "phone"
    surface.ledger = None
    surface.allowlisted_chats = ("Tt",)
    surface.clock = lambda: datetime(2026, 12, 31, 7, 0, tzinfo=UTC)
    surface.full_scan_interval_seconds = 300
    surface._ensure_scan_state()
    surface._chat_list_scanned = True
    surface._chat_list_readable = True
    surface._chat_list_dirty = False
    return surface


def test_collect_chat_skips_unchanged_visible_chat(caplog):
    surface = _surface(_png_with_unread_dot(unread=False))
    row = ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest="same",
        preview_text="hello",
    )
    surface._chat_list_rows = [row]
    surface._preview_digests = {"tt": "same"}
    surface._last_scanned_at = {"tt": datetime(2026, 12, 31, 6, 59, 40, tzinfo=UTC)}
    opened = {"count": 0}

    def fail_open(chat_name: str) -> bool:
        opened["count"] += 1
        raise AssertionError(f"unchanged chat should not open: {chat_name}")

    surface.open_chat = fail_open  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="wechat_bridge.reader"):
        messages = surface.collect_chat("Tt", ("Tt",), ("Zacks",), ())
    assert messages == []
    assert opened["count"] == 0
    assert "skipping unchanged chat=Tt reason=chat_list_unchanged" in caplog.text


def test_collect_chat_opens_for_unread_preview_notification_pending_and_interval(tmp_path):
    now = datetime(2026, 12, 31, 7, 0, tzinfo=UTC)
    ledger = BridgeLedger(tmp_path / "ledger.sqlite3")
    ledger.record_inbound(
        {
            "event_id": "video-1",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T07:00:00Z",
            "delivery_status": "pending_export",
        }
    )
    cases = [
        {"has_unread": True, "digest": "same", "notify": False, "pending": False, "age": 30},
        {"has_unread": False, "digest": "new", "notify": False, "pending": False, "age": 30},
        {"has_unread": False, "digest": "same", "notify": True, "pending": False, "age": 30},
        {"has_unread": False, "digest": "same", "notify": False, "pending": True, "age": 30},
        {"has_unread": False, "digest": "same", "notify": False, "pending": False, "age": 301},
    ]
    for case in cases:
        surface = _surface(_png_with_unread_dot(unread=False))
        surface.ledger = ledger if case["pending"] else None
        surface.clock = lambda: now
        surface._chat_list_rows = [
            ChatListRow(
                chat_name="Tt",
                left=0,
                top=300,
                right=1080,
                bottom=480,
                has_unread=bool(case["has_unread"]),
                preview_digest=str(case["digest"]),
            )
        ]
        surface._preview_digests = {"tt": "same"}
        surface._last_scanned_at = {"tt": now - timedelta(seconds=int(case["age"]))}
        if case["notify"]:
            surface.note_tick_notifications(["Tt"])
        opened: list[str] = []
        surface.open_chat = lambda chat_name, bucket=opened: bucket.append(chat_name) or True  # type: ignore[method-assign]
        surface._read_open_chat = lambda *args, **kwargs: []  # type: ignore[method-assign]
        surface.collect_chat("Tt", ("Tt",), ("Zacks",), ())
        assert opened == ["Tt"]


def test_open_chat_taps_visible_row_then_falls_back_to_search(monkeypatch):
    png = _png_with_unread_dot(unread=False)
    surface = _surface(png)
    row = ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest="same",
    )
    surface._chat_list_rows = [row]
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)
    headers = {"value": "Tt"}

    def fake_verify(png_bytes, chat_name, header_text=None, runner=None):
        return headers["value"] == chat_name, headers["value"]

    monkeypatch.setattr("wechat_bridge.reader.verify_chat_header", fake_verify)
    assert surface.open_chat("Tt") is True
    assert surface._open_via == "direct_tap"
    assert surface.operator.driver.taps == [row.tap_point(SCREEN[0])]
    assert surface.operator.search_calls == []

    headers["value"] = "订场列表"
    surface.operator.driver.taps.clear()
    surface.operator.search_calls.clear()
    surface.operator.recent_calls.clear()
    assert surface.open_chat("Tt") is False
    assert surface.operator.driver.taps == [row.tap_point(SCREEN[0])]
    assert surface.operator.search_calls == ["Tt"]

    surface._chat_list_rows = []
    headers["value"] = "Tt"
    surface.operator.search_calls.clear()
    surface.operator.driver.taps.clear()
    assert surface.open_chat("Tt") is True
    assert surface._open_via == "search"
    assert surface.operator.driver.taps == []
    assert surface.operator.search_calls == ["Tt"]


def test_open_chat_reuses_one_screenshot_for_header_and_bubbles(monkeypatch):
    png = _png_with_unread_dot(unread=False)
    surface = _surface(png)
    surface._chat_list_rows = [
        ChatListRow(
            chat_name="Tt",
            left=0,
            top=300,
            right=1080,
            bottom=480,
            has_unread=True,
            preview_digest="fresh",
        )
    ]
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "wechat_bridge.reader.verify_chat_header",
        lambda png_bytes, chat_name, header_text=None, runner=None: (True, chat_name),
    )
    seen: dict[str, bytes] = {}

    def fake_visual(png_bytes, **kwargs):
        seen["png"] = png_bytes
        seen["header_verified"] = kwargs.get("header_verified")
        return []

    monkeypatch.setattr("wechat_bridge.reader.verified_visual_messages", fake_visual)
    surface.collect_chat("Tt", ("Tt",), ("Zacks",), ())
    assert surface.operator.driver.screenshots == 1
    assert seen["png"] == png
    assert seen["header_verified"] is True


def test_notification_priority_puts_active_chats_first():
    assert prioritize_notified_chats(["Tt", "Zacks视频测试", "闲聊"], ["Zacks视频测试"]) == [
        "Zacks视频测试",
        "Tt",
        "闲聊",
    ]
    merged = merge_notified_target_chats(
        ["Tt"],
        ["zacks视频测试"],
        ("Tt",),
        ("Zacks",),
    )
    assert merged == ["zacks视频测试", "Tt"]


def test_runtime_sweeps_notified_chats_before_others(tmp_path, monkeypatch):
    settings = BridgeSettings(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt", "Zacks视频测试"),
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

    class Surface:
        def __init__(self):
            self.reads: list[str] = []
            self.notified: list[str] = []

        def note_tick_notifications(self, chat_names):
            self.notified = list(chat_names)

        def target_chats(self, allowlisted_chats, group_prefixes=()):
            return ["Tt", "Zacks视频测试"]

        def collect_chat(self, chat_name, *args, **kwargs):
            self.reads.append(chat_name)
            return []

        def close(self):
            return None

    surface = Surface()
    runtime = BridgeRuntime(settings, reader=None)
    runtime.reader.chat_surface_factory = lambda: surface
    runtime.reader.collect_notifications = lambda: [  # type: ignore[method-assign]
        IncomingMessage(
            chat_name="Zacks视频测试",
            sender="Alice",
            message_type="text",
            text="@Zacks 看看",
            received_at="2026-12-31T07:00:00Z",
            is_group=True,
        )
    ]
    runtime._sweep_phone()
    assert surface.notified == ["Zacks视频测试"]
    assert surface.reads == ["Zacks视频测试", "Tt"]


def test_load_settings_reads_full_scan_interval(tmp_path, monkeypatch):
    monkeypatch.setenv("WECHAT_BRIDGE_LEDGER_PATH", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setenv("WECHAT_BRIDGE_FULL_SCAN_INTERVAL_SECONDS", "0")
    settings = load_settings()
    assert settings.full_scan_interval_seconds == 0
    monkeypatch.delenv("WECHAT_BRIDGE_FULL_SCAN_INTERVAL_SECONDS", raising=False)
    assert load_settings().full_scan_interval_seconds == 300


def test_ledger_reports_pending_export_and_pair_chats(tmp_path):
    ledger = BridgeLedger(tmp_path / "ledger.sqlite3")
    ledger.record_inbound(
        {
            "event_id": "pair-1",
            "chat_name": "Zacks视频测试",
            "sender": "Alice",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T07:00:00Z",
            "delivery_status": "pending_pair",
            "is_group": True,
        }
    )
    assert ledger.chat_has_pending_video("zacks视频测试") is True
    assert ledger.chat_has_pending_video("Tt") is False


def test_white_bubble_fallback_skips_bubbles_primary_ocr_already_read():
    reset_white_bubble_ocr_cache()
    image = Image.new("RGB", SCREEN, (237, 237, 237))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((172, 1754, 451, 1862), radius=12, fill=(255, 255, 255))
    draw.rectangle((190, 1788, 360, 1824), fill=(20, 20, 20))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    png = buffer.getvalue()
    calls: list[tuple[int, int]] = []

    def fake_run(command, **kwargs):
        with Image.open(command[1]) as cropped:
            calls.append(cropped.size)
        tsv = "\n".join(
            [
                TSV_HEADER,
                "5\t1\t1\t1\t1\t1\t20\t1510\t180\t36\t92\t今晚打球吗",
                "",
            ]
        )
        return subprocess.CompletedProcess(command, 0, tsv, "")

    bubbles, _size = parse_visual_chat_bubbles(png, runner=fake_run, media_regions=[])
    inbound = [item.text for item in bubbles if item.side == "left" and item.message_type == "text"]
    assert inbound == ["今晚打球吗"]
    assert len(calls) == 1
    reset_white_bubble_ocr_cache()


def test_ocr_uses_lstm_oem(tmp_path):
    from wechat_bridge.visual_chat import run_tesseract_tsv

    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        return subprocess.CompletedProcess(command, 0, TSV_HEADER + "\n", "")

    image = tmp_path / "chat.png"
    image.write_bytes(b"png")
    run_tesseract_tsv(image, runner=fake_run)
    command = captured["command"]
    assert isinstance(command, list)
    assert command[command.index("--oem") + 1] == "1"


def _unchanged_row() -> ChatListRow:
    return ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest="same",
        preview_text="hello",
    )


def _install_list_scan(surface: AppiumChatSurface, rows: list[ChatListRow]) -> None:
    def fake_scan() -> list[ChatListRow]:
        surface._ensure_scan_state()
        surface._chat_list_rows = list(rows)
        surface._chat_list_scanned = True
        surface._chat_list_readable = bool(rows)
        surface._chat_list_dirty = False
        return list(rows)

    surface._scan_chat_list = fake_scan  # type: ignore[method-assign]


def test_second_sweep_skips_unchanged_chat_with_fresh_surface(tmp_path, caplog):
    ledger = BridgeLedger(tmp_path / "ledger.sqlite3")
    now = datetime(2026, 12, 31, 7, 0, tzinfo=UTC)
    opened: list[str] = []

    def run_sweep() -> AppiumChatSurface:
        surface = _surface(_png_with_unread_dot(unread=False))
        surface.ledger = ledger
        surface.clock = lambda: now
        surface._chat_list_scanned = False
        surface._chat_list_dirty = True
        _install_list_scan(surface, [_unchanged_row()])
        surface.open_chat = lambda chat_name: opened.append(chat_name) or True  # type: ignore[method-assign]
        surface._read_open_chat = lambda *args, **kwargs: []  # type: ignore[method-assign]
        surface.collect_chat("Tt", ("Tt",), ("Zacks",), ())
        return surface

    run_sweep()
    assert opened == ["Tt"]
    stored = ledger.get_chat_list_scan_state("tt")
    assert stored is not None
    assert stored["preview_digest"] == "same"

    opened.clear()
    with caplog.at_level(logging.INFO, logger="wechat_bridge.reader"):
        run_sweep()
    assert opened == []
    assert "skipping unchanged chat=Tt reason=chat_list_unchanged" in caplog.text


def test_chat_list_scan_returns_to_chats_first():
    surface = _surface(_png_with_unread_dot(unread=False))
    surface._chat_list_scanned = False
    surface._chat_list_dirty = True
    surface._ensure_fresh_chat_list()
    assert surface.operator.returned >= 1


def test_unreadable_chat_list_does_not_skip_recently_scanned_chat(tmp_path):
    ledger = BridgeLedger(tmp_path / "ledger.sqlite3")
    now = datetime(2026, 12, 31, 7, 0, tzinfo=UTC)
    ledger.record_chat_list_scan(
        "Tt",
        preview_digest="same",
        last_scanned_at=now - timedelta(seconds=30),
    )
    surface = _surface(_png_with_unread_dot(unread=False))
    surface.ledger = ledger
    surface.clock = lambda: now
    surface._chat_list_scanned = False
    surface._chat_list_dirty = True
    _install_list_scan(surface, [])
    opened: list[str] = []
    surface.open_chat = lambda chat_name: opened.append(chat_name) or True  # type: ignore[method-assign]
    surface._read_open_chat = lambda *args, **kwargs: []  # type: ignore[method-assign]
    surface.collect_chat("Tt", ("Tt",), ("Zacks",), ())
    assert opened == ["Tt"]


def test_open_chat_refreshes_stale_row_before_tap(monkeypatch):
    png = _png_with_unread_dot(unread=False)
    surface = _surface(png)
    stale = ChatListRow(
        chat_name="Tt",
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest="same",
    )
    fresh = ChatListRow(
        chat_name="Tt",
        left=0,
        top=520,
        right=1080,
        bottom=700,
        has_unread=False,
        preview_digest="same",
    )
    surface._chat_list_rows = [stale]
    surface._chat_list_dirty = True
    surface._chat_list_scanned = True
    _install_list_scan(surface, [fresh])
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "wechat_bridge.reader.verify_chat_header",
        lambda png_bytes, chat_name, header_text=None, runner=None: (True, chat_name),
    )
    assert surface.open_chat("Tt") is True
    assert surface.operator.driver.taps == [fresh.tap_point(SCREEN[0])]
    assert stale.tap_point(SCREEN[0]) not in surface.operator.driver.taps
