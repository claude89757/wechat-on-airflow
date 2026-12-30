"""Send a local video as a native WeChat 8.0.80 album video, never as a link."""

from __future__ import annotations

import logging
import re
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from wechat_bridge.adb import AdbError, media_scan, mkdir_p, push, remove_remote
from wechat_bridge.visual_chat import (
    compact_ocr_text,
    find_ocr_label_from_tsv,
    is_duration_badge,
    ocr_image_tsv,
    parse_tesseract_tsv,
    parse_tesseract_word_lines,
)

LOGGER = logging.getLogger(__name__)
ALBUM_LABELS = ("相册", "图片和视频", "从相册选择")
GALLERY_LABELS = ("图片和视频", "所有视频", "最近项目", "原图", "预览")
GALLERY_HEADER_LABELS = ("最近项目", "图片和视频", "所有视频")
SEND_LABELS = ("发送(1)", "发送（1）", "发送")
PLUS_LABELS = ("更多功能按钮", "更多", "+")
CALL_SHEET_VOICE_MARKERS = ("语音通话",)
CALL_SHEET_VIDEO_MARKERS = ("视频通话",)
CALL_SHEET_DISMISS_MARKERS = ("取消",)
ALBUM_OCR_TAP_Y_OFFSET = 40
POST_SCAN_SETTLE_SECONDS = 1.5
POST_SEND_SETTLE_SECONDS = 5.0
_BOUNDS_PATTERN = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_SEND_COUNT_PATTERN = re.compile(r"^发送(?:[\(（]\d+[\)）])?$")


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

    def __init__(
        self,
        appium_url: str = "",
        device_name: str = "",
        *,
        chat: Any | None = None,
    ):
        if chat is None:
            from wechat_bridge.reader import AppiumChatSurface

            chat = AppiumChatSurface(appium_url, device_name)
        self.chat = chat
        self.device_name = device_name
        self.chat_name = ""

    def open_chat(self, chat_name: str) -> bool:
        self.chat_name = chat_name
        return bool(self.chat.open_chat(chat_name))

    def send_album_video(self) -> None:
        driver = self.chat.operator.driver
        size = driver.get_window_size()
        width = int(size["width"])
        height = int(size["height"])
        send_tapped = False
        try:
            self._open_plus_panel(driver, width, height)
            album_label = self._wait_and_tap_label(driver, ALBUM_LABELS, attempts=4)
            if not album_label:
                raise VideoSendError("album_button_missing", retryable=True)
            LOGGER.info("album label matched=%s", album_label)
            time.sleep(1.0)
            if self._dismiss_call_sheet_if_open(driver):
                raise VideoSendError("album_button_missing", retryable=True)
            gallery_label = self._wait_for_label(driver, GALLERY_LABELS, attempts=5)
            if gallery_label:
                LOGGER.info("gallery label matched=%s", gallery_label)
            else:
                LOGGER.info("gallery title not observed; requiring a verified send button")
            if not self._select_newest_gallery_video(driver, width, height):
                self._back_out(driver)
                raise VideoSendError("gallery_video_missing", retryable=True)
            time.sleep(0.6)
            send_label = self._wait_and_tap_send(driver, attempts=5)
            if not send_label:
                self._back_out(driver)
                raise VideoSendError("send_button_missing", retryable=True)
            send_tapped = True
            LOGGER.info("send label matched=%s", send_label)
            time.sleep(1.2)
            if not self._verify_returned_to_chat():
                raise VideoSendError(
                    "chat_header_unverified",
                    retryable=True,
                    submitted=True,
                )
        except VideoSendError:
            raise
        except Exception as exc:
            self._back_out(driver)
            raise VideoSendError(
                type(exc).__name__,
                retryable=True,
                submitted=send_tapped,
            ) from exc

    def close(self) -> None:
        self.chat.close()

    def _open_plus_panel(self, driver: Any, width: int, height: int) -> None:
        plus_label = self._tap_label(driver, PLUS_LABELS, contains=False)
        if plus_label:
            LOGGER.info("plus label matched=%s", plus_label)
            time.sleep(0.8)
            if self._find_label(driver, ALBUM_LABELS):
                return
        try:
            driver.tap([(int(width * 0.93), int(height * 0.95))])
            LOGGER.info("plus coordinate fallback tapped")
        except Exception as exc:
            raise VideoSendError("plus_button_missing", retryable=True) from exc
        time.sleep(0.8)
        if not self._find_label(driver, ALBUM_LABELS):
            raise VideoSendError("album_button_missing", retryable=True)

    def _select_newest_gallery_video(self, driver: Any, width: int, height: int) -> bool:
        target = self._newest_gallery_target(driver, width, height)
        if target is None:
            LOGGER.info("newest gallery video tile was not identified")
            return False
        checkbox_x, checkbox_y, center_x, center_y, source = target
        LOGGER.info("gallery video selected source=%s", source)
        try:
            driver.tap([(checkbox_x, checkbox_y)])
        except Exception:
            LOGGER.info("gallery checkbox tap skipped")
        time.sleep(0.4)
        if self._find_send_label(driver):
            return True
        try:
            driver.tap([(center_x, center_y)])
        except Exception:
            LOGGER.info("gallery preview tap skipped")
            return False
        time.sleep(0.6)
        return True

    def _newest_gallery_target(
        self,
        driver: Any,
        width: int,
        height: int,
    ) -> tuple[int, int, int, int, str] | None:
        nodes = self._accessibility_nodes(driver)
        tsv, ocr_bounds = self._ocr_tsv(driver)
        ocr_boxes = (
            parse_tesseract_tsv(tsv, origin_x=ocr_bounds[0], origin_y=ocr_bounds[1]) if tsv else []
        )
        if self._screen_is_call_sheet(driver, nodes=nodes, ocr_boxes=ocr_boxes):
            LOGGER.info("call sheet is not the album gallery")
            return None
        header_bottom = _gallery_header_bottom(
            nodes,
            ocr_boxes,
            tsv=tsv,
            origin_x=ocr_bounds[0],
            origin_y=ocr_bounds[1],
        )
        duration_nodes = [
            node
            for node in nodes
            if (is_duration_badge(node["text"]) or is_duration_badge(node["desc"]))
            and _center_below_header(node["top"], node["bottom"], header_bottom)
        ]
        if duration_nodes:
            newest = min(duration_nodes, key=lambda item: (item["top"], item["left"]))
            return _tile_taps(newest, source="accessibility-duration")
        video_nodes = [
            node
            for node in nodes
            if _is_gallery_video_node(node["text"], node["desc"])
            and _center_below_header(node["top"], node["bottom"], header_bottom)
        ]
        if video_nodes:
            newest = min(video_nodes, key=lambda item: (item["top"], item["left"]))
            return _tile_taps(newest, source="accessibility-video")
        duration_boxes = [
            box
            for box in _ocr_duration_boxes(ocr_boxes, tsv, ocr_bounds)
            if _center_below_header(box.top, box.bottom, header_bottom)
        ]
        if duration_boxes:
            newest_box = min(duration_boxes, key=lambda item: (item.top, item.left))
            fake_node = {
                "left": newest_box.left,
                "top": max(0, newest_box.top - newest_box.height * 3),
                "right": newest_box.right + newest_box.width,
                "bottom": newest_box.bottom,
            }
            return _tile_taps(fake_node, source="ocr-duration")
        gallery_visible = any(
            label in (node["text"] + node["desc"]) for node in nodes for label in GALLERY_LABELS
        ) or any(any(label in box.text for label in GALLERY_LABELS) for box in ocr_boxes)
        if not gallery_visible:
            return None
        return _tile_taps(
            _top_left_gallery_tile(width, height, header_bottom),
            source="top-left-tile",
        )

    def _wait_and_tap_send(self, driver: Any, *, attempts: int) -> str:
        for _ in range(attempts):
            matched = self._tap_send_label(driver)
            if matched:
                return matched
            time.sleep(0.4)
        return ""

    def _tap_send_label(self, driver: Any) -> str:
        found = self._find_send_label(driver)
        if not found:
            return ""
        kind, payload = found
        if kind == "element":
            try:
                payload.click()
                return "发送"
            except Exception:
                return ""
        try:
            driver.tap([(round(payload.center_x), round(payload.center_y))])
            return payload.text
        except Exception:
            return ""

    def _find_send_label(self, driver: Any) -> tuple[str, Any] | None:
        element = self._find_send_element(driver)
        if element is not None:
            return ("element", element)
        tsv, bounds = self._ocr_tsv(driver)
        found = find_ocr_label_from_tsv(
            tsv,
            SEND_LABELS,
            origin_x=bounds[0],
            origin_y=bounds[1],
        )
        if found is None or not _is_send_label(found.text):
            return None
        return ("ocr", found)

    def _find_send_element(self, driver: Any) -> Any | None:
        try:
            from appium.webdriver.common.appiumby import AppiumBy

            queries = (
                "//*[contains(@text, '发送')]",
                "//*[contains(@content-desc, '发送')]",
            )
            for query in queries:
                for element in driver.find_elements(AppiumBy.XPATH, query):
                    text = _element_text(element)
                    if _is_send_label(text):
                        return element
        except Exception:
            LOGGER.info("accessibility send lookup skipped")
        for node in self._accessibility_nodes(driver):
            if _is_send_label(node["text"]) or _is_send_label(node["desc"]):
                element = node.get("element")
                if element is not None:
                    return element
        return None

    def _wait_and_tap_label(self, driver: Any, labels: tuple[str, ...], *, attempts: int) -> str:
        for _ in range(attempts):
            matched = self._tap_label(driver, labels, contains=False)
            if matched:
                return matched
            time.sleep(0.4)
        return ""

    def _wait_for_label(self, driver: Any, labels: tuple[str, ...], *, attempts: int) -> str:
        for _ in range(attempts):
            matched = self._find_label(driver, labels)
            if matched:
                return matched
            time.sleep(0.4)
        return ""

    def _tap_label(self, driver: Any, labels: tuple[str, ...], *, contains: bool) -> str:
        found = self._find_label_target(driver, labels, contains=contains)
        if found is None:
            return ""
        kind, payload, label = found
        try:
            if kind == "element":
                payload.click()
            else:
                tap_x, tap_y = _ocr_tap_point(payload, label)
                driver.tap([(tap_x, tap_y)])
            return label
        except Exception:
            return ""

    def _find_label(self, driver: Any, labels: tuple[str, ...]) -> str:
        if labels == GALLERY_LABELS and self._screen_is_call_sheet(driver):
            return ""
        found = self._find_label_target(driver, labels, contains=False)
        if found is None:
            return ""
        return found[2]

    def _find_label_target(
        self,
        driver: Any,
        labels: tuple[str, ...],
        *,
        contains: bool,
    ) -> tuple[str, Any, str] | None:
        element_match = self._find_accessibility_element(driver, labels, contains=contains)
        if element_match is not None:
            element, label = element_match
            return ("element", element, label)
        tsv, bounds = self._ocr_tsv(driver)
        found = find_ocr_label_from_tsv(
            tsv,
            labels,
            origin_x=bounds[0],
            origin_y=bounds[1],
        )
        if found is None:
            return None
        for label in labels:
            if compact_ocr_text(label) in compact_ocr_text(found.text) or compact_ocr_text(
                found.text
            ) == compact_ocr_text(label):
                return ("ocr", found, label)
        return ("ocr", found, labels[0])

    def _find_accessibility_element(
        self,
        driver: Any,
        labels: tuple[str, ...],
        *,
        contains: bool,
    ) -> tuple[Any, str] | None:
        try:
            from appium.webdriver.common.appiumby import AppiumBy

            for label in labels:
                queries = [f"//*[@text='{label}']", f"//*[@content-desc='{label}']"]
                if contains:
                    queries.extend(
                        [
                            f"//*[contains(@text, '{label}')]",
                            f"//*[contains(@content-desc, '{label}')]",
                        ]
                    )
                for query in queries:
                    elements = driver.find_elements(AppiumBy.XPATH, query)
                    if elements:
                        return elements[0], label
        except Exception:
            LOGGER.info("accessibility label lookup skipped")
        for node in self._accessibility_nodes(driver):
            for label in labels:
                haystacks = (node["text"], node["desc"])
                if any(label == value or (contains and label in value) for value in haystacks):
                    element = node.get("element")
                    if element is not None:
                        return element, label
        return None

    def _accessibility_nodes(self, driver: Any) -> list[dict[str, Any]]:
        source = ""
        try:
            source = driver.page_source or ""
        except Exception:
            source = ""
        if not source.strip():
            return []
        try:
            root = ET.fromstring(source)
        except ET.ParseError:
            return []
        nodes: list[dict[str, Any]] = []
        for node in root.iter():
            text = (node.attrib.get("text") or "").strip()
            desc = (node.attrib.get("content-desc") or "").strip()
            bounds = _parse_bounds(node.attrib.get("bounds") or "")
            if bounds is None:
                continue
            left, top, right, bottom = bounds
            nodes.append(
                {
                    "text": text,
                    "desc": desc,
                    "left": left,
                    "top": top,
                    "right": right,
                    "bottom": bottom,
                    "element": _SourceElement(driver, (left + right) // 2, (top + bottom) // 2),
                }
            )
        return nodes

    def _ocr_tsv(self, driver: Any) -> tuple[str, tuple[int, int, int, int]]:
        png = b""
        try:
            png = driver.get_screenshot_as_png() or b""
        except Exception:
            png = b""
        if not png:
            return "", (0, 0, 0, 0)
        tsv, bounds, _size = ocr_image_tsv(png, crop_chat_viewport=False)
        return tsv, bounds

    def _ocr_boxes(self, driver: Any) -> list[Any]:
        tsv, bounds = self._ocr_tsv(driver)
        if not tsv:
            return []
        return parse_tesseract_tsv(tsv, origin_x=bounds[0], origin_y=bounds[1])

    def _screen_texts(
        self,
        driver: Any,
        *,
        nodes: list[dict[str, Any]] | None = None,
        ocr_boxes: list[Any] | None = None,
    ) -> str:
        visible_nodes = self._accessibility_nodes(driver) if nodes is None else nodes
        visible_boxes = self._ocr_boxes(driver) if ocr_boxes is None else ocr_boxes
        parts = [f"{node['text']}{node['desc']}" for node in visible_nodes]
        parts.extend(str(box.text) for box in visible_boxes)
        return compact_ocr_text("".join(parts))

    def _screen_is_call_sheet(
        self,
        driver: Any,
        *,
        nodes: list[dict[str, Any]] | None = None,
        ocr_boxes: list[Any] | None = None,
    ) -> bool:
        return is_wechat_call_sheet_text(
            self._screen_texts(driver, nodes=nodes, ocr_boxes=ocr_boxes)
        )

    def _dismiss_call_sheet_if_open(self, driver: Any) -> bool:
        if not self._screen_is_call_sheet(driver):
            return False
        LOGGER.info("call sheet opened instead of gallery; pressing Back")
        try:
            driver.press_keycode(4)
        except Exception:
            LOGGER.info("call sheet back navigation skipped")
        return True

    def _verify_returned_to_chat(self) -> bool:
        chat_name = self.chat_name
        if not chat_name:
            LOGGER.warning("post-send chat header skipped; chat name missing")
            return False
        header_matches = getattr(self.chat, "_header_matches", None)
        if callable(header_matches):
            matched = bool(header_matches(chat_name))
            if matched:
                LOGGER.info("post-send chat header verified chat=%s", chat_name)
            else:
                LOGGER.warning("post-send chat header mismatch chat=%s", chat_name)
            return matched
        matched = bool(self.chat.open_chat(chat_name))
        if matched:
            LOGGER.info("post-send chat reopen verified chat=%s", chat_name)
        else:
            LOGGER.warning("post-send chat reopen failed chat=%s", chat_name)
        return matched

    def _back_out(self, driver: Any) -> None:
        for _ in range(3):
            try:
                driver.press_keycode(4)
            except Exception:
                LOGGER.info("video send back navigation skipped")
                return
            time.sleep(0.2)


class _SourceElement:
    def __init__(self, driver: Any, x: int, y: int):
        self.driver = driver
        self.x = x
        self.y = y

    def click(self) -> None:
        self.driver.tap([(self.x, self.y)])


def _gallery_header_bottom(
    nodes: list[dict[str, Any]],
    ocr_boxes: list[Any],
    *,
    tsv: str = "",
    origin_x: int = 0,
    origin_y: int = 0,
) -> int | None:
    bottoms: list[int] = []
    for node in nodes:
        haystack = compact_ocr_text(f"{node['text']}{node['desc']}")
        if any(compact_ocr_text(label) in haystack for label in GALLERY_HEADER_LABELS):
            bottoms.append(int(node["bottom"]))
    if tsv:
        found = find_ocr_label_from_tsv(
            tsv,
            GALLERY_HEADER_LABELS,
            origin_x=origin_x,
            origin_y=origin_y,
        )
        if found is not None:
            bottoms.append(int(found.bottom))
    for box in ocr_boxes:
        haystack = compact_ocr_text(str(box.text))
        if any(compact_ocr_text(label) in haystack for label in GALLERY_HEADER_LABELS):
            bottoms.append(int(box.bottom))
    if not bottoms:
        return None
    return max(bottoms)


def _center_below_header(top: int, bottom: int, header_bottom: int | None) -> bool:
    if header_bottom is None:
        return True
    return ((int(top) + int(bottom)) / 2) >= header_bottom


def _ocr_duration_boxes(
    ocr_boxes: list[Any],
    tsv: str,
    bounds: tuple[int, int, int, int],
) -> list[Any]:
    boxes = [box for box in ocr_boxes if is_duration_badge(str(box.text))]
    if not tsv:
        return boxes
    seen = {(box.left, box.top, box.right, box.bottom, str(box.text)) for box in boxes}
    for words in parse_tesseract_word_lines(tsv, origin_x=bounds[0], origin_y=bounds[1]):
        for word in words:
            if not is_duration_badge(word.text):
                continue
            key = (word.left, word.top, word.right, word.bottom, word.text)
            if key in seen:
                continue
            boxes.append(word)
            seen.add(key)
    return boxes


def _top_left_gallery_tile(
    width: int,
    height: int,
    header_bottom: int | None,
) -> dict[str, int]:
    if header_bottom is None:
        return {
            "left": int(width * 0.04),
            "top": int(height * 0.12),
            "right": int(width * 0.28),
            "bottom": int(height * 0.28),
        }
    tile_size = max(1, width // 4)
    top = header_bottom + max(16, int(width * 0.03))
    return {
        "left": 0,
        "top": top,
        "right": tile_size,
        "bottom": min(height - 1, top + tile_size),
    }


def _tile_taps(node: dict[str, Any], *, source: str) -> tuple[int, int, int, int, str]:
    left = int(node["left"])
    top = int(node["top"])
    right = int(node["right"])
    bottom = int(node["bottom"])
    checkbox_x = max(left, right - max((right - left) // 8, 8))
    checkbox_y = top + max((bottom - top) // 8, 8)
    center_x = (left + right) // 2
    center_y = (top + bottom) // 2
    return checkbox_x, checkbox_y, center_x, center_y, source


def _parse_bounds(bounds: str) -> tuple[int, int, int, int] | None:
    match = _BOUNDS_PATTERN.search(bounds or "")
    if match is None:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        int(match.group(4)),
    )


def _element_text(element: Any) -> str:
    text = str(getattr(element, "text", "") or "")
    if text:
        return text
    getter = getattr(element, "get_attribute", None)
    if callable(getter):
        for name in ("text", "content-desc", "contentDescription"):
            try:
                value = getter(name)
            except Exception:
                value = ""
            if value:
                return str(value)
    return ""


def _is_send_label(text: str) -> bool:
    compact = (text or "").replace(" ", "")
    return bool(_SEND_COUNT_PATTERN.fullmatch(compact))


def is_wechat_call_sheet_text(text: str) -> bool:
    compact = compact_ocr_text(text)
    if any(marker in compact for marker in CALL_SHEET_VOICE_MARKERS):
        return True
    has_video_call = any(marker in compact for marker in CALL_SHEET_VIDEO_MARKERS)
    has_dismiss = any(marker in compact for marker in CALL_SHEET_DISMISS_MARKERS)
    return has_video_call and has_dismiss


def _is_gallery_video_node(text: str, desc: str) -> bool:
    haystack = f"{text}{desc}"
    if is_wechat_call_sheet_text(haystack) or "视频通话" in haystack or "语音通话" in haystack:
        return False
    return "视频" in text or "视频" in desc or desc.endswith(".mp4")


def _ocr_tap_point(box: Any, label: str) -> tuple[int, int]:
    tap_x = round(box.center_x)
    tap_y = round(box.center_y)
    if label in ALBUM_LABELS:
        tap_y = max(0, tap_y - ALBUM_OCR_TAP_Y_OFFSET)
    return tap_x, tap_y


def unique_phone_video_path(phone_dir: str, *, suffix: str = ".mp4") -> str:
    name = f"{uuid.uuid4().hex}{suffix if suffix.startswith('.') else '.mp4'}"
    return f"{phone_dir.rstrip('/')}/{name}"


def _is_unique_phone_video_path(remote_path: str) -> bool:
    name = Path(remote_path).name
    stem = Path(name).stem
    return bool(re.fullmatch(r"[0-9a-f]{32}", stem) and name.endswith((".mp4", ".mov", ".mkv")))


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
        submitted = False
        try:
            self.mkdir(self.device_name, self.phone_dir)
            self.pusher(self.device_name, local_path, remote_path)
            self.scanner(self.device_name, remote_path)
            self.sleeper(POST_SCAN_SETTLE_SECONDS)
            if self.surface_factory is None:
                raise VideoSendError("video_surface_unavailable", retryable=True)
            surface = self.surface_factory()
            if not surface.open_chat(receiver):
                raise VideoSendError("chat_header_unverified", retryable=True)
            surface.send_album_video()
            submitted = True
            self.sleeper(POST_SEND_SETTLE_SECONDS)
            return remote_path
        except VideoSendError as exc:
            if exc.submitted or submitted:
                self.sleeper(POST_SEND_SETTLE_SECONDS)
            self.cleanup_remote(remote_path)
            raise
        except AdbError as exc:
            self.cleanup_remote(remote_path)
            raise VideoSendError(str(exc), retryable=True) from exc
        except Exception as exc:
            if submitted:
                self.sleeper(POST_SEND_SETTLE_SECONDS)
            self.cleanup_remote(remote_path)
            raise VideoSendError(type(exc).__name__, retryable=False, submitted=True) from exc
        finally:
            if surface is not None:
                surface.close()

    def cleanup_remote(self, remote_path: str) -> None:
        if not remote_path:
            return
        if not _is_unique_phone_video_path(remote_path):
            LOGGER.warning("refusing to delete unexpected phone video path")
            return
        try:
            self.remover(self.device_name, remote_path)
            self.scanner(self.device_name, remote_path)
        except Exception:
            LOGGER.warning("phone temp video cleanup failed")
