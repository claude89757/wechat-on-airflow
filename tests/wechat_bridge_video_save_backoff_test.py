"""WeChat 8.0.80 video save controls, OCR whitespace, and export retry backoff."""

from __future__ import annotations

import io
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image

from wechat_bridge.adb import AdbError
from wechat_bridge.ledger import (
    BridgeLedger,
    video_export_backoff_seconds,
    video_export_retry_at,
)
from wechat_bridge.reader import AppiumChatSurface, InboundReader
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import (
    find_ocr_label_in_word_lines,
    is_garbled_ocr_text,
    parse_tesseract_tsv,
    parse_tesseract_word_lines,
)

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
        webhook_max_attempts=3,
        drive_max_attempts=3,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
    )
    values.update(overrides)
    return BridgeSettings(**values)


def _png(width: int = 1080, height: int = 2340) -> bytes:
    image = Image.new("RGB", (width, height), (20, 20, 20))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _save_label_tsv(text: str = "保存 视频") -> str:
    # Live Huawei OCR box for 保存视频: (55, 2056)–(161, 2081), center (108, 2068).
    return (
        "\n".join(
            (
                TSV_HEADER,
                f"5\t1\t1\t1\t1\t1\t55\t2056\t106\t25\t92\t{text}",
            )
        )
        + "\n"
    )


def _merged_save_menu_tsv() -> str:
    # Live WeChat 8.0.80 bottom sheet: Tesseract splits the words, but the
    # line-level merge spans the whole icon row from x=55 to x=739.
    return (
        "\n".join(
            (
                TSV_HEADER,
                "5\t1\t1\t1\t1\t1\t55\t2056\t51\t25\t92\t保存",
                "5\t1\t1\t1\t1\t2\t108\t2056\t52\t25\t92\t视频",
                "5\t1\t1\t1\t1\t3\t220\t2056\t519\t25\t92\t定位到此聊天",
            )
        )
        + "\n"
    )


class _EmptyNotifications:
    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return []

    def save_latest_video(self, chat_name):
        raise AssertionError("notification surface cannot export video")

    def close(self):
        return None


class _ChatSurface:
    def __init__(self):
        self.calls: list[str] = []

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        self.calls.append("collect")
        return []

    def save_latest_video(self, chat_name):
        self.calls.append(f"save:{chat_name}")

    def close(self):
        self.calls.append("close")


class _FakeDriver:
    def __init__(self, png: bytes, *, width: int = 1080, height: int = 2340):
        self.png = png
        self.width = width
        self.height = height
        self.taps: list[tuple[int, int]] = []
        self.scripts: list[tuple[str, dict]] = []
        self.swipes: list[tuple[int, int, int, int, int]] = []
        self.backs = 0
        self.long_click_error: Exception | None = None

    def get_window_size(self):
        return {"width": self.width, "height": self.height}

    def get_screenshot_as_png(self):
        return self.png

    def tap(self, points):
        for point in points:
            self.taps.append((int(point[0]), int(point[1])))

    def find_elements(self, *_args, **_kwargs):
        return []

    def execute_script(self, name, params):
        if self.long_click_error is not None:
            raise self.long_click_error
        self.scripts.append((name, dict(params)))

    def swipe(self, start_x, start_y, end_x, end_y, duration):
        self.swipes.append((start_x, start_y, end_x, end_y, duration))

    def press_keycode(self, _code):
        self.backs += 1


class _FakeOperator:
    def __init__(self, driver: _FakeDriver):
        self.driver = driver
        self.returned = False

    def return_to_chats(self):
        self.returned = True


def _surface(driver: _FakeDriver) -> AppiumChatSurface:
    surface = AppiumChatSurface.__new__(AppiumChatSurface)
    surface.operator = _FakeOperator(driver)
    surface.device_name = "phone"
    surface.open_chat = lambda _chat_name: True  # type: ignore[method-assign]
    surface._latest_video_tap = lambda _size: (320, 1400)  # type: ignore[method-assign]
    return surface


def _record_pending_export(ledger: BridgeLedger) -> str:
    event_id = "pending-video-backoff-1"
    outcome, _row = ledger.record_inbound(
        {
            "event_id": event_id,
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "1710000000000",
            "delivery_status": "pending_export",
            "fingerprint": "video-pending-backoff-1",
        }
    )
    assert outcome == "inserted"
    return event_id


def test_tap_save_video_label_matches_spaced_ocr_and_taps_icon(monkeypatch):
    png = _png()
    driver = _FakeDriver(png)
    surface = _surface(driver)
    captured: dict[str, object] = {}

    def fake_ocr(png_bytes, *, crop_chat_viewport=True, **_kwargs):
        captured["crop"] = crop_chat_viewport
        captured["png"] = png_bytes
        return _save_label_tsv("保存 视频"), (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.reader.ocr_image_tsv", fake_ocr)
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)

    assert surface._tap_save_video_label() is True
    assert captured["crop"] is False
    expected_y = max(0, 2068 - int(2340 * 0.045))
    assert driver.taps == [(108, expected_y)]
    assert expected_y == 1963


def test_tap_save_video_label_uses_word_boxes_on_merged_menu_row(monkeypatch, caplog):
    png = _png()
    driver = _FakeDriver(png)
    surface = _surface(driver)
    tsv = _merged_save_menu_tsv()
    merged = parse_tesseract_tsv(tsv)
    assert len(merged) == 1
    assert merged[0].left == 55
    assert merged[0].right == 739
    assert int(merged[0].center_x) == 397
    word_lines = parse_tesseract_word_lines(tsv)
    found = find_ocr_label_in_word_lines(word_lines)
    assert found is not None
    match, label = found
    assert label == "保存视频"
    assert match.left == 55
    assert match.right == 160

    def fake_ocr(png_bytes, *, crop_chat_viewport=True, **_kwargs):
        return tsv, (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.reader.ocr_image_tsv", fake_ocr)
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)

    with caplog.at_level(logging.INFO, logger="wechat_bridge.reader"):
        assert surface._tap_save_video_label() is True
    tap_x, tap_y = driver.taps[0]
    expected_y = max(0, 2068 - int(2340 * 0.045))
    assert 55 <= tap_x <= 160
    assert tap_x == 108
    assert tap_x != 397
    assert tap_y == expected_y
    assert expected_y == 1963
    assert "visual save-video tap label=保存视频" in caplog.text
    assert f"tap=({tap_x}, {tap_y})" in caplog.text


def test_save_latest_video_taps_bottom_right_more_button(monkeypatch):
    png = _png()
    driver = _FakeDriver(png)
    surface = _surface(driver)
    ocr_calls = {"n": 0}

    def fake_ocr(png_bytes, *, crop_chat_viewport=True, **_kwargs):
        ocr_calls["n"] += 1
        return _save_label_tsv("保存 视频"), (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.reader.ocr_image_tsv", fake_ocr)
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)

    surface.save_latest_video("Tt")

    more = (int(1080 * 0.92), int(2340 * 0.962))
    assert more == (993, 2251)
    assert (972, 187) not in driver.taps
    assert driver.taps[0] == (320, 1400)
    assert more in driver.taps
    assert driver.taps.index(more) < driver.taps.index((108, 1963))
    assert driver.scripts == []
    assert driver.backs == 2
    assert surface.operator.returned is True
    assert ocr_calls["n"] == 1


def test_save_latest_video_falls_back_to_center_long_press(monkeypatch):
    png = _png()
    driver = _FakeDriver(png)
    surface = _surface(driver)
    ocr_calls = {"n": 0}

    def fake_ocr(png_bytes, *, crop_chat_viewport=True, **_kwargs):
        ocr_calls["n"] += 1
        if ocr_calls["n"] == 1:
            return TSV_HEADER + "\n", (0, 0, 1080, 2340), (1080, 2340)
        return _save_label_tsv("保存 视频"), (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.reader.ocr_image_tsv", fake_ocr)
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)

    surface.save_latest_video("Tt")

    assert driver.scripts == [("mobile: longClickGesture", {"x": 540, "y": 1170, "duration": 1000})]
    assert (108, 1963) in driver.taps
    assert ocr_calls["n"] == 2
    assert driver.backs == 2


def test_save_latest_video_long_press_falls_back_to_swipe(monkeypatch):
    png = _png()
    driver = _FakeDriver(png)
    driver.long_click_error = RuntimeError("gesture unsupported")
    surface = _surface(driver)
    ocr_calls = {"n": 0}

    def fake_ocr(png_bytes, *, crop_chat_viewport=True, **_kwargs):
        ocr_calls["n"] += 1
        if ocr_calls["n"] == 1:
            return TSV_HEADER + "\n", (0, 0, 1080, 2340), (1080, 2340)
        return _save_label_tsv("保存视频"), (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.reader.ocr_image_tsv", fake_ocr)
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)

    surface.save_latest_video("Tt")

    assert driver.swipes == [(540, 1170, 540, 1170, 1000)]
    assert (108, 1963) in driver.taps


def test_video_export_backoff_schedule():
    assert video_export_backoff_seconds(1) == 30
    assert video_export_backoff_seconds(2) == 60
    assert video_export_backoff_seconds(3) == 120
    assert video_export_backoff_seconds(4) == 300
    assert video_export_backoff_seconds(9) == 300
    now = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    assert video_export_retry_at(1, now=now) == "2026-12-30T10:00:30Z"
    assert video_export_retry_at(2, now=now) == "2026-12-30T10:01:00Z"


def test_failed_video_export_backs_off_instead_of_hot_loop(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    ledger = BridgeLedger(settings.ledger_path)
    event_id = _record_pending_export(ledger)
    surface = _ChatSurface()
    export_calls = {"n": 0}

    def boom(**_kwargs):
        export_calls["n"] += 1
        raise AdbError("save video control was not found")

    monkeypatch.setattr("wechat_bridge.reader.export_video", boom)
    monkeypatch.setattr("wechat_bridge.reader.time.monotonic", lambda: 10.0)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_EmptyNotifications(),
        chat_surface_factory=lambda: surface,
    )

    reader.sweep(deadline=40.0)
    stored = ledger.get_inbound(event_id)
    assert stored is not None
    assert stored["delivery_status"] == "pending_export"
    assert stored["attempt_count"] == 1
    assert stored["last_error"] == "AdbError"
    assert stored["next_attempt_at"]
    retry_at = datetime.fromisoformat(stored["next_attempt_at"].replace("Z", "+00:00"))
    remaining = (retry_at - datetime.now(UTC)).total_seconds()
    assert 20 <= remaining <= 35
    assert ledger.due_inbound(("pending_export",), limit=1) == []
    assert export_calls["n"] == 1
    assert "collect" in surface.calls

    surface.calls.clear()
    reader.sweep(deadline=40.0)
    assert export_calls["n"] == 1
    assert surface.calls[0] == "collect"
    assert "save:Tt" not in surface.calls
    stored = ledger.get_inbound(event_id)
    assert stored is not None
    assert stored["attempt_count"] == 1

    past = (datetime.now(UTC) - timedelta(seconds=1)).replace(microsecond=0)
    ledger.update_inbound(
        event_id,
        next_attempt_at=past.isoformat().replace("+00:00", "Z"),
    )
    reader.sweep(deadline=40.0)
    stored = ledger.get_inbound(event_id)
    assert stored is not None
    assert stored["attempt_count"] == 2
    retry_at = datetime.fromisoformat(stored["next_attempt_at"].replace("Z", "+00:00"))
    remaining = (retry_at - datetime.now(UTC)).total_seconds()
    assert 50 <= remaining <= 65
    assert export_calls["n"] == 2


def test_short_symbol_ocr_noise_is_rejected_without_losing_replies():
    assert is_garbled_ocr_text("a ——EE")
    assert is_garbled_ocr_text(">‘")
    assert not is_garbled_ocr_text("1")
    assert not is_garbled_ocr_text("ok")
    assert not is_garbled_ocr_text("换BGM")
    assert not is_garbled_ocr_text("这个视频换背景音乐")
