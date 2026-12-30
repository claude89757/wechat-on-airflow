"""Native album video send must verify WeChat UI and delay phone cleanup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from wechat_bridge.adb import media_scan
from wechat_bridge.video_send import (
    GALLERY_LABELS,
    POST_SCAN_SETTLE_SECONDS,
    POST_SEND_SETTLE_SECONDS,
    AppiumVideoSurface,
    NativeVideoSender,
    VideoSendError,
    is_wechat_call_sheet_text,
)
from wechat_bridge.visual_chat import (
    find_ocr_label,
    find_ocr_label_from_tsv,
    parse_tesseract_tsv,
)

TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)
SCREEN_WIDTH = 1080
LEFT_QUARTER = SCREEN_WIDTH // 4
RIGHT_QUARTER = SCREEN_WIDTH - SCREEN_WIDTH // 4


class FakeElement:
    def __init__(self, text: str = "", desc: str = "", on_click=None):
        self.text = text
        self._desc = desc
        self._on_click = on_click
        self.clicks = 0

    def click(self) -> None:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()

    def get_attribute(self, name: str) -> str:
        if name in {"content-desc", "contentDescription"}:
            return self._desc
        if name == "text":
            return self.text
        return ""


class FakeDriver:
    def __init__(self, surface: ScriptedWeChat):
        self.surface = surface
        self.taps: list[tuple[int, int]] = []
        self.backs = 0

    def get_window_size(self) -> dict[str, int]:
        return {"width": 1080, "height": 2340}

    def tap(self, points) -> None:
        x, y = points[0]
        self.taps.append((int(x), int(y)))
        self.surface.on_tap(int(x), int(y))

    def find_elements(self, _by, query: str):
        return self.surface.find_elements(query)

    def get_screenshot_as_png(self) -> bytes:
        return b"png"

    @property
    def page_source(self) -> str:
        return self.surface.page_source()

    def press_keycode(self, _code: int) -> None:
        self.backs += 1
        self.surface.on_back()


class ScriptedWeChat:
    def __init__(
        self,
        *,
        album: bool = True,
        gallery: bool = True,
        send_label: str | None = "发送",
        header_ok: bool = True,
        plus_desc: bool = True,
        duration: str = "0:30",
    ):
        self.screen = "chat"
        self.album = album
        self.gallery = gallery
        self.send_label = send_label
        self.header_ok = header_ok
        self.plus_desc = plus_desc
        self.duration = duration
        self.video_selected = False
        self.send_tapped = False
        self.driver = FakeDriver(self)

    def on_tap(self, x: int, y: int) -> None:
        if self.screen == "chat" and x > 900 and y > 2100:
            self.screen = "plus" if self.album else "chat"
            return
        if self.screen == "plus" and self.album:
            self.screen = "gallery" if self.gallery else "plus"
            return
        if self.screen == "gallery" and y < 700:
            self.video_selected = True
            self.screen = "preview"
            return
        if self.screen in {"preview", "gallery"} and self.send_label and y > 1800:
            self.send_tapped = True
            self.screen = "chat"

    def on_back(self) -> None:
        if self.screen == "preview":
            self.screen = "gallery"
        elif self.screen in {"gallery", "plus"}:
            self.screen = "chat"

    def find_elements(self, query: str):
        labels = self._visible_labels()
        matched = []
        for text, element in labels:
            if f"@text='{text}'" in query or f"@content-desc='{text}'" in query:
                matched.append(element)
            elif "contains(@text, '发送')" in query and "发送" in text:
                matched.append(element)
            elif "contains(@content-desc, '发送')" in query and "发送" in text:
                matched.append(element)
        return matched

    def _visible_labels(self) -> list[tuple[str, FakeElement]]:
        items: list[tuple[str, FakeElement]] = []
        if self.screen == "chat" and self.plus_desc:
            items.append(
                (
                    "更多功能按钮",
                    FakeElement("更多功能按钮", on_click=lambda: self._open_plus()),
                )
            )
        if self.screen == "plus" and self.album:
            items.append(("相册", FakeElement("相册", on_click=self._open_gallery)))
        if self.screen == "gallery" and self.gallery:
            items.append(("图片和视频", FakeElement("图片和视频")))
            items.append((self.duration, FakeElement(self.duration, on_click=self._select_video)))
        if self.screen in {"gallery", "preview"} and self.video_selected and self.send_label:
            items.append(
                (
                    self.send_label,
                    FakeElement(self.send_label, on_click=self._tap_send),
                )
            )
        return items

    def _open_plus(self) -> None:
        self.screen = "plus" if self.album else "chat"

    def _open_gallery(self) -> None:
        self.screen = "gallery" if self.gallery else "plus"

    def _select_video(self) -> None:
        self.video_selected = True
        self.screen = "preview"

    def _tap_send(self) -> None:
        self.send_tapped = True
        self.screen = "chat"

    def page_source(self) -> str:
        nodes = []
        if self.screen == "gallery" and self.gallery:
            nodes.append('<node text="图片和视频" content-desc="" bounds="[40,80][400,140]" />')
            nodes.append(
                f'<node text="{self.duration}" content-desc="" bounds="[40,220][250,460]" />'
            )
        if self.screen in {"gallery", "preview"} and self.video_selected and self.send_label:
            nodes.append(
                f'<node text="{self.send_label}" content-desc="" bounds="[860,2140][1040,2260]" />'
            )
        return "<hierarchy>" + "".join(nodes) + "</hierarchy>"


class FakeChat:
    def __init__(self, script: ScriptedWeChat):
        self.operator = SimpleNamespace(driver=script.driver)
        self.script = script
        self.opened: list[str] = []

    def open_chat(self, chat_name: str) -> bool:
        self.opened.append(chat_name)
        return True

    def _header_matches(self, chat_name: str) -> bool:
        return self.script.header_ok and self.script.screen == "chat" and chat_name == "Tt"

    def close(self) -> None:
        return None


def _surface(script: ScriptedWeChat) -> AppiumVideoSurface:
    surface = AppiumVideoSurface(chat=FakeChat(script))
    surface.open_chat("Tt")
    return surface


def _ocr_from_script(script: ScriptedWeChat):
    def _ocr(_png, crop_chat_viewport=False):
        lines = [
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
        ]
        mapping = {
            "plus": [("相册", 80, 1700)] if script.album else [],
            "gallery": [("图片和视频", 40, 80), (script.duration, 60, 400)],
            "preview": [(script.send_label, 900, 2160)] if script.send_label else [],
        }
        for index, (text, left, top) in enumerate(mapping.get(script.screen, []), start=1):
            if not text:
                continue
            lines.append(f"5\t1\t1\t1\t{index}\t1\t{left}\t{top}\t80\t32\t92\t{text}")
        tsv = "\n".join(lines) + "\n"
        return tsv, (0, 0, 1080, 2340), (1080, 2340)

    return _ocr


@pytest.fixture(autouse=True)
def _no_sleep_or_ocr(monkeypatch):
    monkeypatch.setattr("wechat_bridge.video_send.time.sleep", lambda _delay: None)


def test_send_album_video_matches_send_and_send_count(monkeypatch):
    for label in ("发送", "发送(1)", "发送（1）"):
        script = ScriptedWeChat(send_label=label)
        monkeypatch.setattr(
            "wechat_bridge.video_send.ocr_image_tsv",
            _ocr_from_script(script),
        )
        surface = _surface(script)
        surface.send_album_video()
        assert script.send_tapped is True
        assert script.screen == "chat"


def test_send_album_video_ocr_matches_send_count(monkeypatch):
    script = ScriptedWeChat(send_label="发送(1)", plus_desc=False)
    script.find_elements = lambda _query: []  # type: ignore[method-assign]
    script.page_source = lambda: ""  # type: ignore[method-assign]
    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", _ocr_from_script(script))
    surface = _surface(script)
    surface.send_album_video()
    assert script.send_tapped is True


def test_missing_album_raises_and_does_not_claim_success(monkeypatch):
    script = ScriptedWeChat(album=False)
    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", _ocr_from_script(script))
    surface = _surface(script)
    with pytest.raises(VideoSendError, match="album_button_missing") as caught:
        surface.send_album_video()
    assert caught.value.retryable is True
    assert script.send_tapped is False
    assert (int(1080 * 0.16), int(2340 * 0.22)) not in script.driver.taps
    assert (int(1080 * 0.88), int(2340 * 0.95)) not in script.driver.taps


def test_missing_send_button_raises_and_backs_out(monkeypatch):
    script = ScriptedWeChat(send_label=None)
    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", _ocr_from_script(script))
    surface = _surface(script)
    with pytest.raises(VideoSendError, match="send_button_missing") as caught:
        surface.send_album_video()
    assert caught.value.retryable is True
    assert script.send_tapped is False
    assert script.driver.backs >= 1
    assert (int(1080 * 0.88), int(2340 * 0.95)) not in script.driver.taps


def test_post_send_header_failure_is_not_success(monkeypatch):
    script = ScriptedWeChat(header_ok=False)
    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", _ocr_from_script(script))
    surface = _surface(script)
    with pytest.raises(VideoSendError, match="chat_header_unverified") as caught:
        surface.send_album_video()
    assert caught.value.submitted is True
    assert script.send_tapped is True


def test_native_sender_waits_after_send_before_cleanup(tmp_path):
    local = tmp_path / "clip.mp4"
    local.write_bytes(b"video")
    sleeps: list[float] = []
    events: list[str] = []

    class Surface:
        def open_chat(self, chat_name: str) -> bool:
            events.append(f"open:{chat_name}")
            return True

        def send_album_video(self) -> None:
            events.append("sent")

        def close(self) -> None:
            events.append("closed")

    sender = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=Surface,
        pusher=lambda device, path, remote: events.append("pushed") or remote,
        scanner=lambda device, remote: events.append("scanned"),
        remover=lambda device, remote: events.append(f"removed:{Path(remote).name}"),
        mkdir=lambda device, remote: None,
        sleeper=sleeps.append,
    )
    remote = sender.send(receiver="Tt", local_path=local)
    assert POST_SCAN_SETTLE_SECONDS in sleeps
    assert POST_SEND_SETTLE_SECONDS in sleeps
    assert sleeps.index(POST_SEND_SETTLE_SECONDS) > sleeps.index(POST_SCAN_SETTLE_SECONDS)
    sender.cleanup_remote(remote)
    assert any(item.startswith("removed:") for item in events)
    assert events.index("sent") < next(
        index for index, item in enumerate(events) if item.startswith("removed:")
    )
    assert Path(remote).name.endswith(".mp4")
    assert len(Path(remote).stem) == 32


def test_native_sender_cleans_unique_file_after_send_failure(tmp_path):
    local = tmp_path / "clip.mp4"
    local.write_bytes(b"video")
    removed: list[str] = []

    class Surface:
        def open_chat(self, chat_name: str) -> bool:
            return True

        def send_album_video(self) -> None:
            raise VideoSendError("send_button_missing", retryable=True)

        def close(self) -> None:
            return None

    sender = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/Camera",
        surface_factory=Surface,
        pusher=lambda device, path, remote: remote,
        scanner=lambda device, remote: None,
        remover=lambda device, remote: removed.append(remote),
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
    )
    with pytest.raises(VideoSendError, match="send_button_missing"):
        sender.send(receiver="Tt", local_path=local)
    assert len(removed) == 1
    assert removed[0].startswith("/sdcard/DCIM/Camera/")
    assert Path(removed[0]).name != "clip.mp4"


def test_cleanup_refuses_non_unique_phone_path():
    removed: list[str] = []
    sender = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/Camera",
        remover=lambda device, remote: removed.append(remote),
        scanner=lambda device, remote: None,
        sleeper=lambda _delay: None,
    )
    sender.cleanup_remote("/sdcard/DCIM/Camera/VID_001.mp4")
    sender.cleanup_remote("/sdcard/DCIM/Camera")
    assert removed == []


def _tsv(*rows: str) -> str:
    return "\n".join((TSV_HEADER, *rows)) + "\n"


def _word(
    text: str,
    *,
    left: int,
    top: int,
    width: int,
    height: int = 32,
    line_num: int = 1,
    word_num: int = 1,
) -> str:
    return f"5\t1\t1\t1\t{line_num}\t{word_num}\t{left}\t{top}\t{width}\t{height}\t92\t{text}"


def _merged_plus_panel_row_tsv() -> str:
    # Live Huawei SEA-AL10: Tesseract merged + panel row 1 into one token
    # whose line center is (540, 1806).
    return _tsv(_word("相册拍摄视频通话位置", left=80, top=1790, width=920, height=32))


def _merged_preview_send_row_tsv() -> str:
    # Same-line gallery/preview bottom bar. Word boxes keep 发送(1) on the right.
    return _tsv(
        _word("预览", left=48, top=2160, width=80, word_num=1),
        _word("原图", left=470, top=2160, width=80, word_num=2),
        _word("发送(1)", left=900, top=2160, width=140, word_num=3),
    )


def _merged_preview_send_single_token_tsv() -> str:
    return _tsv(_word("预览 原图 发送(1)", left=40, top=2160, width=1000, height=32))


def test_find_ocr_label_targets_album_slice_on_merged_plus_row():
    tsv = _merged_plus_panel_row_tsv()
    merged = parse_tesseract_tsv(tsv)
    assert len(merged) == 1
    assert merged[0].text == "相册拍摄视频通话位置"
    assert int(merged[0].center_x) == 540
    assert int(merged[0].center_y) == 1806

    line_match = find_ocr_label(merged, ("相册",))
    tsv_match = find_ocr_label_from_tsv(tsv, ("相册",))
    assert line_match is not None
    assert tsv_match is not None
    for found in (line_match, tsv_match):
        assert found.text == "相册"
        assert found.center_x < LEFT_QUARTER
        assert found.center_x != 540
        assert 150 <= found.center_x <= 200


def test_find_ocr_label_targets_send_slice_on_merged_preview_row():
    tsv = _merged_preview_send_row_tsv()
    merged = parse_tesseract_tsv(tsv)
    assert len(merged) == 1
    assert "发送(1)" in merged[0].text.replace(" ", "")
    line_center = merged[0].center_x

    found = find_ocr_label_from_tsv(tsv, ("发送(1)", "发送（1）", "发送"))
    assert found is not None
    assert found.center_x > RIGHT_QUARTER
    assert found.center_x != line_center
    assert found.center_x > SCREEN_WIDTH / 2

    single = _merged_preview_send_single_token_tsv()
    single_line = parse_tesseract_tsv(single)[0]
    sliced = find_ocr_label_from_tsv(single, ("发送(1)", "发送（1）", "发送"))
    assert sliced is not None
    assert sliced.center_x != single_line.center_x
    assert sliced.center_x > single_line.center_x
    assert sliced.center_x > RIGHT_QUARTER
    assert sliced.left > single_line.center_x


def test_gallery_labels_exclude_bare_video_and_reject_call_sheet():
    assert "视频" not in GALLERY_LABELS
    assert GALLERY_LABELS == ("图片和视频", "所有视频", "最近项目", "原图", "预览")
    assert is_wechat_call_sheet_text("语音通话 视频通话 取消") is True
    assert is_wechat_call_sheet_text("视频通话取消") is True
    assert is_wechat_call_sheet_text("相册拍摄视频通话位置") is False


def test_merged_album_ocr_taps_left_album_tile_not_video_call(monkeypatch):
    script = ScriptedWeChat(plus_desc=False)
    script.find_elements = lambda _query: []  # type: ignore[method-assign]
    script.page_source = lambda: ""  # type: ignore[method-assign]

    def on_tap(x: int, y: int) -> None:
        if script.screen == "chat" and x > 900 and y > 2100:
            script.screen = "plus"
            return
        if script.screen == "plus":
            script.screen = "gallery" if x < LEFT_QUARTER else "call"
            return
        if script.screen == "gallery" and y < 700:
            script.video_selected = True
            script.screen = "preview"
            return
        if script.screen in {"preview", "gallery"} and script.send_label and y > 1800:
            script.send_tapped = True
            script.screen = "chat"

    def on_back() -> None:
        if script.screen == "call":
            script.screen = "plus"
            return
        if script.screen == "preview":
            script.screen = "gallery"
        elif script.screen in {"gallery", "plus"}:
            script.screen = "chat"

    script.on_tap = on_tap  # type: ignore[method-assign]
    script.on_back = on_back  # type: ignore[method-assign]

    def fake_ocr(_png, crop_chat_viewport=False):
        if script.screen == "plus":
            return _merged_plus_panel_row_tsv(), (0, 0, 1080, 2340), (1080, 2340)
        if script.screen == "call":
            tsv = _tsv(
                _word("语音通话", left=360, top=1900, width=160, line_num=1),
                _word("视频通话", left=360, top=2000, width=160, line_num=2),
                _word("取消", left=480, top=2140, width=80, line_num=3),
            )
            return tsv, (0, 0, 1080, 2340), (1080, 2340)
        return _ocr_from_script(script)(_png, crop_chat_viewport=crop_chat_viewport)

    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", fake_ocr)
    surface = _surface(script)
    surface.send_album_video()
    album_taps = [tap for tap in script.driver.taps if tap[1] > 1600 and tap[0] < 900]
    assert album_taps
    tap_x, tap_y = album_taps[0]
    assert tap_x < LEFT_QUARTER
    assert tap_x != 540
    assert tap_y == 1806 - 40
    assert script.send_tapped is True
    assert script.screen == "chat"


def test_merged_preview_ocr_taps_send_not_original(monkeypatch):
    script = ScriptedWeChat(send_label="发送(1)", plus_desc=False)
    script.find_elements = lambda _query: []  # type: ignore[method-assign]
    script.page_source = lambda: ""  # type: ignore[method-assign]

    def on_tap(x: int, y: int) -> None:
        if script.screen == "chat" and x > 900 and y > 2100:
            script.screen = "plus" if script.album else "chat"
            return
        if script.screen == "plus" and script.album:
            script.screen = "gallery" if script.gallery else "plus"
            return
        if script.screen == "gallery" and y < 700:
            script.video_selected = True
            script.screen = "preview"
            return
        if script.screen in {"preview", "gallery"} and script.send_label and y > 1800:
            if x > RIGHT_QUARTER:
                script.send_tapped = True
                script.screen = "chat"

    script.on_tap = on_tap  # type: ignore[method-assign]

    def fake_ocr(_png, crop_chat_viewport=False):
        if script.screen == "preview":
            return _merged_preview_send_row_tsv(), (0, 0, 1080, 2340), (1080, 2340)
        return _ocr_from_script(script)(_png, crop_chat_viewport=crop_chat_viewport)

    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", fake_ocr)
    surface = _surface(script)
    surface.send_album_video()
    preview_taps = [tap for tap in script.driver.taps if tap[1] > 2000]
    assert preview_taps
    tap_x, _tap_y = preview_taps[-1]
    assert tap_x > RIGHT_QUARTER
    assert tap_x != 540
    assert script.send_tapped is True


def test_call_sheet_is_never_mistaken_for_gallery(monkeypatch):
    script = ScriptedWeChat(plus_desc=False)
    script.screen = "call"
    script.find_elements = lambda _query: []  # type: ignore[method-assign]
    script.page_source = lambda: (
        "<hierarchy>"
        '<node text="语音通话" content-desc="" bounds="[300,1880][780,1960]" />'
        '<node text="视频通话" content-desc="" bounds="[300,1980][780,2060]" />'
        '<node text="取消" content-desc="" bounds="[300,2120][780,2220]" />'
        "</hierarchy>"
    )

    def fake_ocr(_png, crop_chat_viewport=False):
        tsv = _tsv(
            _word("语音通话", left=360, top=1900, width=160, line_num=1),
            _word("视频通话", left=360, top=2000, width=160, line_num=2),
            _word("取消", left=480, top=2140, width=80, line_num=3),
        )
        return tsv, (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", fake_ocr)
    surface = _surface(script)
    driver = script.driver
    assert surface._find_label(driver, GALLERY_LABELS) == ""
    assert surface._newest_gallery_target(driver, 1080, 2340) is None
    assert surface._select_newest_gallery_video(driver, 1080, 2340) is False
    assert surface._screen_is_call_sheet(driver) is True
    assert script.video_selected is False
    assert script.send_tapped is False
    assert surface._dismiss_call_sheet_if_open(driver) is True
    assert script.driver.backs == 1


def test_media_scan_broadcasts_and_calls_mediastore():
    calls: list[tuple[str, ...]] = []

    def fake_run(device_name, *arguments, timeout=12, text=True):
        calls.append(arguments)
        stdout = "ok"
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    with patch("wechat_bridge.adb.run_adb", side_effect=fake_run):
        media_scan("phone", "/sdcard/DCIM/WeChatBridge/abc.mp4")
    joined = [" ".join(item) for item in calls]
    assert any("MEDIA_SCANNER_SCAN_FILE" in item for item in joined)
    assert any("content://media" in item and "scan_file" in item for item in joined)
