"""Recover WeChat to LauncherUI when the bridge is stuck off the chat list."""

from __future__ import annotations

import io
import logging
from datetime import UTC, datetime

from PIL import Image

from wechat_bridge.reader import (
    WECHAT_LAUNCHER_COMPONENT,
    AppiumChatSurface,
    is_wechat_launcher_activity,
    normalize_wechat_activity,
    parse_wechat_activity_from_adb_dump,
)
from wechat_bridge.visual_chat import ChatListRow

SCREEN = (1080, 2340)
BRAND_SERVICE_ACTIVITY = "com.tencent.mm/.ui.brandservice.BrandServiceTimelineUI"
WEBVIEW_ACTIVITY = "com.tencent.mm/.plugin.webview.ui.tools.WebViewUI"
SEARCH_ACTIVITY = ".ui.FTSMainUI"


class WebDriverException(Exception):
    """Stand-in for selenium's WebDriverException in unit tests."""


def _blank_png() -> bytes:
    image = Image.new("RGB", SCREEN, "white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class _FakeDriver:
    current_package = "com.tencent.mm"

    def __init__(self, png: bytes, *, activity: str = ".ui.LauncherUI"):
        self.png = png
        self.activity = activity
        self.screenshots = 0
        self.taps: list[tuple[int, int]] = []
        self.screenshot_activities: list[str] = []
        self.raise_activity = False

    @property
    def current_activity(self) -> str:
        if self.raise_activity:
            raise WebDriverException("current_activity unavailable")
        return self.activity

    def get_screenshot_as_png(self) -> bytes:
        self.screenshots += 1
        self.screenshot_activities.append(self.activity)
        return self.png

    def tap(self, points):
        self.taps.append(tuple(points[0]))

    def get_window_size(self):
        return {"width": SCREEN[0], "height": SCREEN[1]}


class _FakeOperator:
    def __init__(self, driver: _FakeDriver):
        self.driver = driver
        self.search_calls: list[str] = []
        self.recent_calls: list[str] = []
        self.returned = 0
        self.return_error: Exception | None = None
        self.search_error: Exception | None = None
        self.main_page = True

    def is_target_chat_open(self, chat_name):
        return False

    def is_at_main_page(self):
        return self.main_page

    def return_to_chats(self):
        self.returned += 1
        if self.return_error is not None:
            raise self.return_error

    def is_contact_in_recent_chats(self, chat_name):
        self.recent_calls.append(chat_name)
        return False

    def _search_and_open_chat(self, chat_name):
        if self.search_error is not None:
            raise self.search_error
        self.search_calls.append(chat_name)

    def close(self):
        return None


def _surface(driver: _FakeDriver) -> AppiumChatSurface:
    surface = AppiumChatSurface.__new__(AppiumChatSurface)
    surface.operator = _FakeOperator(driver)
    surface.device_name = "phone"
    surface.ledger = None
    surface.allowlisted_chats = ("zacks视频测试",)
    surface.clock = lambda: datetime(2026, 12, 31, 7, 0, tzinfo=UTC)
    surface.full_scan_interval_seconds = 300
    surface._ensure_scan_state()
    surface._chat_list_scanned = True
    surface._chat_list_readable = True
    surface._chat_list_dirty = False
    return surface


def _chat_row(chat_name: str = "zacks视频测试") -> ChatListRow:
    return ChatListRow(
        chat_name=chat_name,
        left=0,
        top=300,
        right=1080,
        bottom=480,
        has_unread=False,
        preview_digest="same",
    )


def _install_adb(monkeypatch, driver: _FakeDriver, calls: list[tuple[str, ...]]) -> None:
    def fake_adb_ok(device_name: str, *arguments: str, timeout: int = 12) -> str:
        calls.append((device_name, *arguments))
        if arguments[:3] == ("shell", "am", "start"):
            driver.activity = ".ui.LauncherUI"
            driver.raise_activity = False
            return "Starting: Intent"
        if arguments[:3] == ("shell", "dumpsys", "window"):
            return f"  mCurrentFocus=Window{{1 u0 {driver.activity}}}"
        raise AssertionError(f"unexpected adb command: {arguments}")

    monkeypatch.setattr("wechat_bridge.reader.adb_ok", fake_adb_ok)
    monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)


def _am_start_calls(calls: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
    return [call for call in calls if call[1:4] == ("shell", "am", "start")]


def test_launcher_activity_normalization_accepts_known_forms_only():
    accepted = (
        ".ui.LauncherUI",
        "com.tencent.mm.ui.LauncherUI",
        "com.tencent.mm/.ui.LauncherUI",
        "com.tencent.mm/com.tencent.mm.ui.LauncherUI",
        "ui.LauncherUI",
    )
    for activity in accepted:
        assert is_wechat_launcher_activity(activity)
        assert normalize_wechat_activity(activity) == ".ui.LauncherUI"
    rejected = (
        ".ui.brandservice.BrandServiceTimelineUI",
        ".ui.LauncherUIExtra",
        "LauncherUI",
        "com.tencent.mm/.ui.LauncherUIFoo",
        "com.other.app/.ui.LauncherUI",
        "",
    )
    for activity in rejected:
        assert not is_wechat_launcher_activity(activity)


def test_adb_dump_prefers_focused_wechat_activity():
    dump = "\n".join(
        [
            "  mFocusedApp=ActivityRecord{1 u0 com.tencent.mm/.ui.LauncherUI t9}",
            "  mCurrentFocus=Window{2 u0 com.tencent.mm/.ui.brandservice.BrandServiceTimelineUI}",
        ]
    )
    assert parse_wechat_activity_from_adb_dump(dump) == BRAND_SERVICE_ACTIVITY


def test_direct_tap_brand_service_mistap_recovers_launcher_and_invalidates_cache(
    monkeypatch, caplog
):
    png = _blank_png()
    driver = _FakeDriver(png, activity=".ui.LauncherUI")
    surface = _surface(driver)
    row = _chat_row()
    surface._chat_list_rows = [row]
    adb_calls: list[tuple[str, ...]] = []
    _install_adb(monkeypatch, driver, adb_calls)

    original_tap = driver.tap

    def mistap(points):
        original_tap(points)
        driver.activity = BRAND_SERVICE_ACTIVITY

    driver.tap = mistap  # type: ignore[method-assign]

    def fake_verify(png_bytes, chat_name, header_text=None, runner=None):
        return False, "服务号"

    monkeypatch.setattr("wechat_bridge.reader.verify_chat_header", fake_verify)
    with caplog.at_level(logging.WARNING, logger="wechat_bridge.reader"):
        opened = surface.open_chat("zacks视频测试")

    assert opened is False
    assert "chat header mismatch requested=zacks视频测试 observed=服务号" in caplog.text
    assert "recovering WeChat to LauncherUI" in caplog.text
    assert BRAND_SERVICE_ACTIVITY in caplog.text
    starts = _am_start_calls(adb_calls)
    assert starts
    assert starts[0] == (
        "phone",
        "shell",
        "am",
        "start",
        "-n",
        WECHAT_LAUNCHER_COMPONENT,
        "--activity-clear-top",
        "--activity-single-top",
    )
    assert driver.activity == ".ui.LauncherUI"
    assert surface._chat_list_dirty is True
    assert surface._chat_list_rows == []
    assert surface._chat_list_scanned is False


def test_fresh_chat_list_recovers_even_when_cached_rows_exist(monkeypatch):
    png = _blank_png()
    driver = _FakeDriver(png, activity=BRAND_SERVICE_ACTIVITY)
    surface = _surface(driver)
    surface._chat_list_rows = [_chat_row()]
    surface._chat_list_scanned = True
    surface._chat_list_dirty = False
    adb_calls: list[tuple[str, ...]] = []
    _install_adb(monkeypatch, driver, adb_calls)
    monkeypatch.setattr(
        "wechat_bridge.reader.ocr_image_tsv",
        lambda image, **kwargs: ("", kwargs.get("crop_bounds") or (0, 0, 0, 0), SCREEN),
    )

    surface._ensure_fresh_chat_list()

    assert _am_start_calls(adb_calls)
    assert driver.activity == ".ui.LauncherUI"
    assert driver.screenshot_activities[0] == ".ui.LauncherUI"


def test_chat_list_scan_recovers_non_launcher_activity_before_screenshot(monkeypatch):
    png = _blank_png()
    for stuck in (BRAND_SERVICE_ACTIVITY, WEBVIEW_ACTIVITY, SEARCH_ACTIVITY):
        driver = _FakeDriver(png, activity=stuck)
        surface = _surface(driver)
        surface._chat_list_rows = [_chat_row()]
        surface._chat_list_scanned = True
        adb_calls: list[tuple[str, ...]] = []
        _install_adb(monkeypatch, driver, adb_calls)
        monkeypatch.setattr(
            "wechat_bridge.reader.ocr_image_tsv",
            lambda image, **kwargs: ("", kwargs.get("crop_bounds") or (0, 0, 0, 0), SCREEN),
        )
        surface._scan_chat_list()
        starts = _am_start_calls(adb_calls)
        assert starts, stuck
        assert driver.screenshot_activities[0] == ".ui.LauncherUI"
        assert surface._chat_list_dirty is False


def test_return_to_chats_webdriver_exception_falls_back_to_adb(monkeypatch):
    png = _blank_png()
    driver = _FakeDriver(png, activity=BRAND_SERVICE_ACTIVITY)
    surface = _surface(driver)
    surface._chat_list_rows = [_chat_row()]
    surface.operator.return_error = WebDriverException("return_to_chats timed out")
    adb_calls: list[tuple[str, ...]] = []
    _install_adb(monkeypatch, driver, adb_calls)

    surface._return_to_chats()

    assert surface.operator.returned == 1
    assert _am_start_calls(adb_calls)
    assert driver.activity == ".ui.LauncherUI"
    assert surface._chat_list_dirty is True
    assert surface._chat_list_rows == []


def test_return_to_chats_still_off_launcher_after_success_recovers(monkeypatch):
    png = _blank_png()
    driver = _FakeDriver(png, activity=BRAND_SERVICE_ACTIVITY)
    surface = _surface(driver)
    adb_calls: list[tuple[str, ...]] = []
    _install_adb(monkeypatch, driver, adb_calls)

    surface._return_to_chats()

    assert surface.operator.returned == 1
    assert _am_start_calls(adb_calls)
    assert driver.activity == ".ui.LauncherUI"
    assert surface._chat_list_dirty is True


def test_open_chat_navigation_webdriver_exception_recovers_launcher(monkeypatch):
    png = _blank_png()
    driver = _FakeDriver(png, activity=".ui.LauncherUI")
    surface = _surface(driver)
    surface._chat_list_rows = []
    surface.operator.search_error = WebDriverException("search failed")
    adb_calls: list[tuple[str, ...]] = []
    _install_adb(monkeypatch, driver, adb_calls)

    def leave_search(chat_name):
        driver.activity = SEARCH_ACTIVITY
        raise WebDriverException("search failed")

    surface.operator._search_and_open_chat = leave_search  # type: ignore[method-assign]
    opened = surface.open_chat("zacks视频测试")

    assert opened is False
    assert _am_start_calls(adb_calls)
    assert driver.activity == ".ui.LauncherUI"
    assert surface._chat_list_dirty is True


def test_normal_launcher_path_does_not_call_adb_am_start(monkeypatch):
    png = _blank_png()
    driver = _FakeDriver(png, activity=".ui.LauncherUI")
    surface = _surface(driver)
    row = _chat_row("Tt")
    surface._chat_list_rows = [row]
    adb_calls: list[tuple[str, ...]] = []
    _install_adb(monkeypatch, driver, adb_calls)
    monkeypatch.setattr(
        "wechat_bridge.reader.verify_chat_header",
        lambda png_bytes, chat_name, header_text=None, runner=None: (True, chat_name),
    )
    monkeypatch.setattr(
        "wechat_bridge.reader.ocr_image_tsv",
        lambda image, **kwargs: ("", kwargs.get("crop_bounds") or (0, 0, 0, 0), SCREEN),
    )

    surface._return_to_chats()
    surface._scan_chat_list()
    assert surface.open_chat("Tt") is True
    assert _am_start_calls(adb_calls) == []
    assert driver.activity == ".ui.LauncherUI"


def test_unknown_activity_uses_adb_dumpsys_before_scan(monkeypatch):
    png = _blank_png()
    driver = _FakeDriver(png, activity=BRAND_SERVICE_ACTIVITY)
    driver.raise_activity = True
    surface = _surface(driver)
    adb_calls: list[tuple[str, ...]] = []
    _install_adb(monkeypatch, driver, adb_calls)
    monkeypatch.setattr(
        "wechat_bridge.reader.ocr_image_tsv",
        lambda image, **kwargs: ("", kwargs.get("crop_bounds") or (0, 0, 0, 0), SCREEN),
    )

    surface._scan_chat_list()

    assert any(call[1:4] == ("shell", "dumpsys", "window") for call in adb_calls)
    assert _am_start_calls(adb_calls)
    assert driver.screenshot_activities[0] == ".ui.LauncherUI"
