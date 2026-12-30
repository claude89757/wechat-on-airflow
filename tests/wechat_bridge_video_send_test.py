"""Native album video send must verify WeChat UI and delay phone cleanup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from wechat_bridge.adb import media_scan
from wechat_bridge.video_send import (
    POST_SCAN_SETTLE_SECONDS,
    POST_SEND_SETTLE_SECONDS,
    AppiumVideoSurface,
    NativeVideoSender,
    VideoSendError,
)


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
