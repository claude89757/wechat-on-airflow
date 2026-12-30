"""Send a local video as a native WeChat 8.0.80 album video, never as a link."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from wechat_bridge.adb import AdbError, media_scan, mkdir_p, push, remove_remote
from wechat_bridge.visual_chat import find_ocr_label, ocr_image_tsv, parse_tesseract_tsv

LOGGER = logging.getLogger(__name__)
ALBUM_LABELS = ("相册", "图片和视频", "从相册选择")
SEND_LABELS = ("发送",)
PLUS_LABELS = ("+", "更多")


class VideoSendError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool, submitted: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.submitted = submitted


class ChatVideoSurface(Protocol):
    def open_chat(self, chat_name: str) -> bool: ...

    def send_album_video(self) -> None: ...

    def close(self) -> None: ...


class AppiumVideoSurface:
    """Open a verified chat and send the newest gallery video through WeChat UI."""

    def __init__(self, appium_url: str, device_name: str):
        from wechat_bridge.reader import AppiumChatSurface

        self.chat = AppiumChatSurface(appium_url, device_name)
        self.device_name = device_name

    def open_chat(self, chat_name: str) -> bool:
        return self.chat.open_chat(chat_name)

    def send_album_video(self) -> None:
        driver = self.chat.operator.driver
        size = driver.get_window_size()
        width = int(size["width"])
        height = int(size["height"])
        if not self._tap_plus(width, height):
            raise VideoSendError("plus_button_missing", retryable=True)
        time.sleep(0.8)
        if not self._tap_label(ALBUM_LABELS):
            driver.tap([(int(width * 0.18), int(height * 0.78))])
            time.sleep(0.8)
        time.sleep(1.0)
        driver.tap([(int(width * 0.16), int(height * 0.22))])
        time.sleep(0.6)
        if not self._tap_label(SEND_LABELS):
            driver.tap([(int(width * 0.88), int(height * 0.95))])
        time.sleep(1.2)

    def close(self) -> None:
        self.chat.close()

    def _tap_plus(self, width: int, height: int) -> bool:
        driver = self.chat.operator.driver
        try:
            driver.tap([(int(width * 0.93), int(height * 0.95))])
            return True
        except Exception:
            LOGGER.info("plus coordinate tap skipped")
        return self._tap_label(PLUS_LABELS)

    def _tap_label(self, labels: tuple[str, ...]) -> bool:
        driver = self.chat.operator.driver
        try:
            from appium.webdriver.common.appiumby import AppiumBy

            for label in labels:
                elements = driver.find_elements(AppiumBy.XPATH, f"//*[@text='{label}']")
                if elements:
                    elements[0].click()
                    return True
        except Exception:
            LOGGER.info("accessibility label tap skipped")
        png = b""
        try:
            png = driver.get_screenshot_as_png() or b""
        except Exception:
            png = b""
        if not png:
            return False
        tsv, bounds, _size = ocr_image_tsv(png, crop_chat_viewport=False)
        lines = parse_tesseract_tsv(tsv, origin_x=bounds[0], origin_y=bounds[1])
        found = find_ocr_label(lines, labels)
        if found is None:
            return False
        try:
            driver.tap([(round(found.center_x), round(found.center_y))])
            return True
        except Exception:
            return False


def unique_phone_video_path(phone_dir: str, *, suffix: str = ".mp4") -> str:
    name = f"{uuid.uuid4().hex}{suffix if suffix.startswith('.') else '.mp4'}"
    return f"{phone_dir.rstrip('/')}/{name}"


class NativeVideoSender:
    def __init__(
        self,
        *,
        device_name: str,
        phone_dir: str,
        surface_factory: Callable[[], ChatVideoSurface] | None = None,
        pusher: Callable[[str, Path, str], str] = push,
        scanner: Callable[[str, str], None] = media_scan,
        remover: Callable[[str, str], None] = remove_remote,
        mkdir: Callable[[str, str], None] = mkdir_p,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        self.device_name = device_name
        self.phone_dir = phone_dir
        self.surface_factory = surface_factory
        self.pusher = pusher
        self.scanner = scanner
        self.remover = remover
        self.mkdir = mkdir
        self.sleeper = sleeper

    def send(self, *, receiver: str, local_path: Path) -> str:
        if not local_path.is_file() or local_path.stat().st_size <= 0:
            raise VideoSendError("local_video_missing", retryable=False)
        remote_path = unique_phone_video_path(self.phone_dir, suffix=local_path.suffix or ".mp4")
        surface: ChatVideoSurface | None = None
        try:
            self.mkdir(self.device_name, self.phone_dir)
            self.pusher(self.device_name, local_path, remote_path)
            self.scanner(self.device_name, remote_path)
            self.sleeper(0.8)
            if self.surface_factory is None:
                raise VideoSendError("video_surface_unavailable", retryable=True)
            surface = self.surface_factory()
            if not surface.open_chat(receiver):
                raise VideoSendError("chat_header_unverified", retryable=True)
            surface.send_album_video()
            return remote_path
        except VideoSendError:
            self.cleanup_remote(remote_path)
            raise
        except AdbError as exc:
            self.cleanup_remote(remote_path)
            raise VideoSendError(str(exc), retryable=True) from exc
        except Exception as exc:
            self.cleanup_remote(remote_path)
            raise VideoSendError(type(exc).__name__, retryable=False, submitted=True) from exc
        finally:
            if surface is not None:
                surface.close()

    def cleanup_remote(self, remote_path: str) -> None:
        if not remote_path:
            return
        try:
            self.remover(self.device_name, remote_path)
            self.scanner(self.device_name, remote_path)
        except Exception:
            LOGGER.warning("phone temp video cleanup failed")
