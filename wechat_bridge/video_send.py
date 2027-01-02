"""Send a local video as a native WeChat 8.0.80 album video, never as a link."""

from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from PIL import Image, ImageOps

from wechat_bridge.adb import (
    AdbError,
    MediaStoreVideoInfo,
    media_scan,
    mkdir_p,
    push,
    remove_remote,
    wait_for_mediastore_video_info,
)
from wechat_bridge.visual_chat import (
    VISUAL_OCR_OEM,
    VISUAL_OCR_OMP_THREAD_LIMIT,
    VISUAL_OCR_TIMEOUT_SECONDS,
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
SEND_LABELS = ("发送(1)", "发送（1）", "完成(1)", "完成（1）", "发送", "完成")
PLUS_LABELS = ("更多功能按钮", "更多", "+")
EXIT_MODAL_MARKERS = ("退出后将不保留已选内容", "不保留", "退出")
EXIT_MODAL_CONFIRM_LABELS = ("退出",)
CALL_SHEET_VOICE_MARKERS = ("语音通话",)
CALL_SHEET_VIDEO_MARKERS = ("视频通话",)
CALL_SHEET_DISMISS_MARKERS = ("取消",)
ALBUM_OCR_TAP_Y_OFFSET = 40
POST_SCAN_SETTLE_SECONDS = 1.5
POST_SEND_SETTLE_SECONDS = 5.0
GALLERY_GRID_MARGIN = 5
GALLERY_GRID_COLUMNS = 4
GALLERY_SCAN_MAX_ROWS = 2
GALLERY_TILE1_CHECKBOX_GREEN_MIN = 200
GALLERY_OTHER_CHECKBOX_GREEN_MAX = 50
SEND_BUTTON_GREEN_MIN = 1000
DURATION_MATCH_TOLERANCE_SECONDS = 1
_BOUNDS_PATTERN = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_SEND_COUNT_PATTERN = re.compile(r"^(?:发送|完成)(?:[\(（]\d+[\)）])?$")
_DURATION_SECONDS_PATTERN = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})$")
_EMBEDDED_DURATION_PATTERN = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")


class VideoSendError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool, submitted: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.submitted = submitted


@dataclass(frozen=True)
class VideoSendResult:
    remote_path: str
    caption_sent: bool = False


class ChatVideoSurface(Protocol):
    def open_chat(self, chat_name: str) -> bool: ...

    def send_album_video(self, expected_duration_seconds: int | None = None) -> None: ...

    def close(self) -> None: ...


class AppiumVideoSurface:
    """Open a verified chat and send the newest gallery video through WeChat UI."""

    def __init__(
        self,
        appium_url: str = "",
        device_name: str = "",
        *,
        chat: Any | None = None,
        group_prefixes: tuple[str, ...] = (),
    ):
        if chat is None:
            from wechat_bridge.reader import AppiumChatSurface

            if group_prefixes:
                chat = AppiumChatSurface(appium_url, device_name, group_prefixes=group_prefixes)
            else:
                chat = AppiumChatSurface(appium_url, device_name)
        self.chat = chat
        self.device_name = device_name
        self.chat_name = ""
        self.expected_duration_seconds: int | None = None
        self._last_header_bottom: int | None = None

    def open_chat(self, chat_name: str) -> bool:
        self.chat_name = chat_name
        return bool(self.chat.open_chat(chat_name))

    def send_album_video(self, expected_duration_seconds: int | None = None) -> None:
        self.expected_duration_seconds = expected_duration_seconds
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

    def send_text_in_open_chat(self, text: str) -> bool:
        cleaned = (text or "").strip()
        if not cleaned or not self.chat_name:
            return False
        operator = getattr(self.chat, "operator", None)
        if operator is None:
            return False
        if not self._verify_returned_to_chat():
            LOGGER.warning(
                "same-session caption skipped; chat header unverified chat=%s", self.chat_name
            )
            return False
        progress = getattr(operator, "progress", None)
        before_count = int(getattr(progress, "confirmed_count", 0) or 0)
        try:
            operator.current_receiver = self.chat_name
            has_accessible = getattr(operator, "_has_accessible_message_input", None)
            if callable(has_accessible) and has_accessible():
                operator._send_accessible_messages([cleaned])
            else:
                operator._send_visual_messages([cleaned])
        except Exception:
            LOGGER.warning(
                "same-session caption send failed chat=%s; will fall back to reply queue",
                self.chat_name,
                exc_info=True,
            )
            return False
        after_count = int(getattr(progress, "confirmed_count", before_count + 1) or 0)
        if progress is not None and after_count <= before_count:
            LOGGER.warning("same-session caption unconfirmed chat=%s", self.chat_name)
            return False
        LOGGER.info("same-session caption sent chat=%s", self.chat_name)
        return True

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
        png = self._screenshot_png(driver)
        target = self._newest_gallery_target(driver, width, height, png=png)
        if target is None:
            LOGGER.info("newest gallery video tile was not identified")
            return False
        checkbox_x, checkbox_y, center_x, center_y, source = target
        LOGGER.info("gallery video selected source=%s", source)
        selected_tile = _row1_col1_tile(width, height, self._last_header_bottom)
        if self.expected_duration_seconds is not None and selected_tile is not None:
            observed = self._ocr_tile1_duration_seconds(png, selected_tile)
            if _duration_matches(observed, self.expected_duration_seconds):
                LOGGER.info(
                    "gallery video duration matched source=%s expected=%s observed=%s",
                    source,
                    self.expected_duration_seconds,
                    observed,
                )
            else:
                LOGGER.info(
                    "gallery tile 1 duration mismatch expected=%s observed=%s",
                    self.expected_duration_seconds,
                    observed,
                )
                matched_candidate: tuple[str, dict[str, int], int] | None = None
                for cand_source, cand_tile in _gallery_candidate_tiles(
                    width,
                    height,
                    self._last_header_bottom,
                    max_rows=GALLERY_SCAN_MAX_ROWS,
                ):
                    if cand_source == "row1-col1":
                        continue
                    cand_observed = self._ocr_tile_duration_seconds(png, cand_tile)
                    if cand_observed is not None and _duration_matches(
                        cand_observed,
                        self.expected_duration_seconds,
                    ):
                        matched_candidate = (cand_source, cand_tile, cand_observed)
                        break
                if matched_candidate is None:
                    self._back_out(driver)
                    raise VideoSendError("gallery_video_mismatch", retryable=True)
                cand_source, selected_tile, cand_observed = matched_candidate
                checkbox_x, checkbox_y, center_x, center_y, source = _tile_taps(
                    selected_tile,
                    source=cand_source,
                )
                LOGGER.info(
                    "gallery video duration matched source=%s expected=%s observed=%s",
                    source,
                    self.expected_duration_seconds,
                    cand_observed,
                )
        try:
            driver.tap([(checkbox_x, checkbox_y)])
        except Exception:
            LOGGER.info("gallery checkbox tap skipped")
        time.sleep(0.4)
        checked_png = self._screenshot_png(driver)
        if selected_tile is not None and not self._tile1_checkbox_verified(
            checked_png,
            width,
            selected_tile,
        ):
            LOGGER.info("gallery tile checkbox green verification failed source=%s", source)
            return False
        if self._find_send_label(driver, png=checked_png):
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
        *,
        png: bytes | None = None,
    ) -> tuple[int, int, int, int, str] | None:
        screenshot = png if png is not None else self._screenshot_png(driver)
        nodes = self._accessibility_nodes(driver)
        tsv, ocr_bounds, ocr_boxes = self._ocr_gallery_header(
            driver,
            width,
            height,
            png=screenshot,
            nodes=nodes,
        )
        if self._screen_is_call_sheet(driver, nodes=nodes, ocr_boxes=ocr_boxes, png=screenshot):
            LOGGER.info("call sheet is not the album gallery")
            return None
        header_bottom = _gallery_header_bottom(
            nodes,
            ocr_boxes,
            tsv=tsv,
            origin_x=ocr_bounds[0],
            origin_y=ocr_bounds[1],
        )
        self._last_header_bottom = header_bottom
        gallery_visible = any(
            label in (node["text"] + node["desc"]) for node in nodes for label in GALLERY_LABELS
        ) or any(any(label in box.text for label in GALLERY_LABELS) for box in ocr_boxes)
        if header_bottom is not None:
            tile = _row1_col1_tile(width, height, header_bottom)
            if tile is None:
                return None
            return _tile_taps(tile, source="row1-col1")
        if not gallery_visible:
            duration_boxes = [
                box
                for box in _ocr_duration_boxes(ocr_boxes, tsv, ocr_bounds)
                if _center_below_header(box.top, box.bottom, header_bottom)
            ]
            duration_nodes = [
                node
                for node in nodes
                if is_duration_badge(node["text"]) or is_duration_badge(node["desc"])
            ]
            if not duration_boxes and not duration_nodes:
                return None
        return _tile_taps(
            _top_left_gallery_tile(width, height, header_bottom),
            source="top-left-tile",
        )

    def _ocr_gallery_header(
        self,
        driver: Any,
        width: int,
        height: int,
        *,
        png: bytes,
        nodes: list[dict[str, Any]],
    ) -> tuple[str, tuple[int, int, int, int], list[Any]]:
        tsv, ocr_bounds = self._ocr_tsv(
            driver,
            png=png,
            crop_bounds=_gallery_header_crop(width, height),
        )
        ocr_boxes = (
            parse_tesseract_tsv(tsv, origin_x=ocr_bounds[0], origin_y=ocr_bounds[1]) if tsv else []
        )
        if _gallery_header_bottom(
            nodes,
            ocr_boxes,
            tsv=tsv,
            origin_x=ocr_bounds[0],
            origin_y=ocr_bounds[1],
        ):
            return tsv, ocr_bounds, ocr_boxes
        tsv, ocr_bounds = self._ocr_tsv(
            driver,
            png=png,
            crop_bounds=_gallery_top_crop(width, height),
        )
        ocr_boxes = (
            parse_tesseract_tsv(tsv, origin_x=ocr_bounds[0], origin_y=ocr_bounds[1]) if tsv else []
        )
        return tsv, ocr_bounds, ocr_boxes

    def _ocr_tile1_duration_seconds(self, png: bytes, tile: dict[str, int]) -> int | None:
        return self._ocr_tile_duration_seconds(png, tile)

    def _ocr_tile_duration_seconds(self, png: bytes, tile: dict[str, int]) -> int | None:
        crop = _tile1_duration_crop(tile)
        tsv, bounds = self._ocr_png(png, crop_bounds=crop)
        boxes = parse_tesseract_tsv(tsv, origin_x=bounds[0], origin_y=bounds[1]) if tsv else []
        for box in _ocr_duration_boxes(boxes, tsv, bounds):
            parsed = parse_duration_seconds(str(box.text))
            if parsed is not None:
                return parsed
        for box in boxes:
            parsed = extract_duration_seconds(str(box.text))
            if parsed is not None:
                return parsed
        image = _load_rgb_image(png)
        if image is None:
            return None
        return _ocr_tile_duration_badge_fallback(image, tile)

    def _tile1_checkbox_verified(self, png: bytes, width: int, tile: dict[str, int]) -> bool:
        image = _load_rgb_image(png)
        if image is None:
            return True
        tile_size = max(tile["right"] - tile["left"], 1)
        tile_green = _count_wechat_green(image, _checkbox_box(tile))
        if tile_green <= GALLERY_TILE1_CHECKBOX_GREEN_MIN:
            return False
        for column in range(GALLERY_GRID_COLUMNS):
            other_left = GALLERY_GRID_MARGIN + column * tile_size
            if abs(other_left - tile["left"]) < tile_size // 2:
                continue
            other = {
                "left": other_left,
                "top": tile["top"],
                "right": other_left + tile_size,
                "bottom": tile["bottom"],
            }
            if other["right"] > width:
                break
            if _count_wechat_green(image, _checkbox_box(other)) >= GALLERY_OTHER_CHECKBOX_GREEN_MAX:
                return False
        return True

    def _wait_and_tap_send(self, driver: Any, *, attempts: int) -> str:
        for _ in range(attempts):
            matched = self._tap_send_label(driver)
            if matched:
                return matched
            time.sleep(0.4)
        return ""

    def _tap_send_label(self, driver: Any) -> str:
        png = self._screenshot_png(driver)
        green_tap = _green_send_button_centroid(png, driver.get_window_size())
        if green_tap is not None:
            try:
                driver.tap([green_tap])
                return "发送(1)"
            except Exception:
                LOGGER.info("green send button tap skipped")
        found = self._find_send_label(driver, png=png)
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

    def _find_send_label(self, driver: Any, *, png: bytes | None = None) -> tuple[str, Any] | None:
        element = self._find_send_element(driver)
        if element is not None:
            return ("element", element)
        size = driver.get_window_size()
        tsv, bounds = self._ocr_tsv(
            driver,
            png=png,
            crop_bounds=_bottom_bar_crop(int(size["width"]), int(size["height"])),
        )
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
                "//*[contains(@text, '完成')]",
                "//*[contains(@content-desc, '完成')]",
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
        size = driver.get_window_size()
        width = int(size["width"])
        height = int(size["height"])
        tsv, bounds = self._ocr_tsv(
            driver,
            crop_bounds=_ocr_crop_for_labels(labels, width, height),
        )
        found = find_ocr_label_from_tsv(
            tsv,
            labels,
            origin_x=bounds[0],
            origin_y=bounds[1],
        )
        if found is None and labels == GALLERY_LABELS:
            tsv, bounds = self._ocr_tsv(driver, crop_bounds=_gallery_top_crop(width, height))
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

    def _screenshot_png(self, driver: Any) -> bytes:
        try:
            return driver.get_screenshot_as_png() or b""
        except Exception:
            return b""

    def _ocr_png(
        self,
        png: bytes,
        *,
        crop_bounds: tuple[int, int, int, int] | None = None,
    ) -> tuple[str, tuple[int, int, int, int]]:
        if not png:
            return "", (0, 0, 0, 0)
        tsv, bounds, _size = ocr_image_tsv(
            png,
            crop_chat_viewport=False,
            crop_bounds=crop_bounds,
        )
        return tsv, bounds

    def _ocr_tsv(
        self,
        driver: Any,
        *,
        png: bytes | None = None,
        crop_bounds: tuple[int, int, int, int] | None = None,
    ) -> tuple[str, tuple[int, int, int, int]]:
        screenshot = png if png is not None else self._screenshot_png(driver)
        return self._ocr_png(screenshot, crop_bounds=crop_bounds)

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
        png: bytes | None = None,
    ) -> str:
        visible_nodes = self._accessibility_nodes(driver) if nodes is None else nodes
        if ocr_boxes is None:
            size = driver.get_window_size()
            tsv, bounds = self._ocr_tsv(
                driver,
                png=png,
                crop_bounds=_plus_panel_crop(int(size["width"]), int(size["height"])),
            )
            visible_boxes = (
                parse_tesseract_tsv(tsv, origin_x=bounds[0], origin_y=bounds[1]) if tsv else []
            )
        else:
            visible_boxes = ocr_boxes
        parts = [f"{node['text']}{node['desc']}" for node in visible_nodes]
        parts.extend(str(box.text) for box in visible_boxes)
        return compact_ocr_text("".join(parts))

    def _screen_is_call_sheet(
        self,
        driver: Any,
        *,
        nodes: list[dict[str, Any]] | None = None,
        ocr_boxes: list[Any] | None = None,
        png: bytes | None = None,
    ) -> bool:
        return is_wechat_call_sheet_text(
            self._screen_texts(driver, nodes=nodes, ocr_boxes=ocr_boxes, png=png)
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
        size = {"width": 1080, "height": 2340}
        try:
            size = driver.get_window_size()
        except Exception:
            LOGGER.info("video send window size fallback used")
        width = int(size["width"])
        height = int(size["height"])
        for _ in range(4):
            try:
                driver.press_keycode(4)
            except Exception:
                LOGGER.info("video send back navigation skipped")
                return
            time.sleep(0.2)
            if self._dismiss_exit_modal(driver, width, height):
                LOGGER.info("gallery exit confirmation dismissed")

    def _dismiss_exit_modal(self, driver: Any, width: int, height: int) -> bool:
        nodes = self._accessibility_nodes(driver)
        png = self._screenshot_png(driver)
        tsv, bounds = self._ocr_tsv(
            driver,
            png=png,
            crop_bounds=_modal_crop(width, height),
        )
        ocr_boxes = parse_tesseract_tsv(tsv, origin_x=bounds[0], origin_y=bounds[1]) if tsv else []
        haystack = compact_ocr_text(
            "".join(f"{node['text']}{node['desc']}" for node in nodes)
            + "".join(str(box.text) for box in ocr_boxes)
        )
        if not any(compact_ocr_text(marker) in haystack for marker in EXIT_MODAL_MARKERS):
            return False
        tap = _exit_modal_tap(nodes, ocr_boxes, tsv, bounds, width, height)
        try:
            driver.tap([tap])
        except Exception:
            LOGGER.info("gallery exit confirmation tap skipped")
            return False
        time.sleep(0.2)
        return True


class _SourceElement:
    def __init__(self, driver: Any, x: int, y: int):
        self.driver = driver
        self.x = x
        self.y = y

    def click(self) -> None:
        self.driver.tap([(self.x, self.y)])


def gallery_tile_size(width: int) -> int:
    return max(1, (int(width) - 20) // GALLERY_GRID_COLUMNS)


def _row1_col1_tile(
    width: int,
    height: int,
    header_bottom: int | None,
) -> dict[str, int] | None:
    if header_bottom is None:
        return None
    tile_size = gallery_tile_size(width)
    top = int(header_bottom) + int(width * 0.06)
    return {
        "left": GALLERY_GRID_MARGIN,
        "top": top,
        "right": GALLERY_GRID_MARGIN + tile_size,
        "bottom": min(height - 1, top + tile_size),
    }


def _gallery_candidate_tiles(
    width: int,
    height: int,
    header_bottom: int | None,
    *,
    max_rows: int = GALLERY_SCAN_MAX_ROWS,
) -> list[tuple[str, dict[str, int]]]:
    anchor = _row1_col1_tile(width, height, header_bottom)
    if anchor is None:
        return []
    tile_size = max(anchor["right"] - anchor["left"], 1)
    max_bottom = int(height * 0.88)
    tiles: list[tuple[str, dict[str, int]]] = []
    for row in range(max(max_rows, 1)):
        top = anchor["top"] + row * tile_size
        bottom = min(height - 1, top + tile_size)
        if bottom >= max_bottom:
            break
        for col in range(GALLERY_GRID_COLUMNS):
            left = anchor["left"] + col * tile_size
            right = left + tile_size
            if right > width:
                break
            tiles.append(
                (
                    f"row{row + 1}-col{col + 1}",
                    {
                        "left": left,
                        "top": top,
                        "right": right,
                        "bottom": bottom,
                    },
                )
            )
    return tiles


def _tile1_duration_crop(tile: dict[str, int]) -> tuple[int, int, int, int]:
    tile_size = max(tile["right"] - tile["left"], 1)
    left = tile["left"]
    right = tile["right"]
    bottom = tile["bottom"]
    top = tile["bottom"] - int(tile_size * 0.25)
    return (left, max(top, tile["top"]), max(right, left + 1), max(bottom, top + 1))


def _checkbox_box(tile: dict[str, int]) -> tuple[int, int, int, int]:
    tile_size = max(tile["right"] - tile["left"], 1)
    left = tile["left"] + int(tile_size * 0.55)
    top = tile["top"]
    right = tile["right"]
    bottom = tile["top"] + int(tile_size * 0.45)
    return (left, top, max(right, left + 1), max(bottom, top + 1))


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
    tile = _row1_col1_tile(width, height, header_bottom)
    if tile is not None:
        return tile
    return {
        "left": int(width * 0.04),
        "top": int(height * 0.12),
        "right": int(width * 0.28),
        "bottom": int(height * 0.28),
    }


def _tile_taps(node: dict[str, Any], *, source: str) -> tuple[int, int, int, int, str]:
    left = int(node["left"])
    top = int(node["top"])
    right = int(node["right"])
    bottom = int(node["bottom"])
    tile_width = max(right - left, 1)
    tile_height = max(bottom - top, 1)
    checkbox_x = left + int(tile_width * 0.80)
    checkbox_y = top + int(tile_height * 0.20)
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


def _ocr_tap_point(box: Any, label: str) -> tuple[int, int]:
    tap_x = round(box.center_x)
    tap_y = round(box.center_y)
    if label in ALBUM_LABELS:
        tap_y = max(0, tap_y - ALBUM_OCR_TAP_Y_OFFSET)
    return tap_x, tap_y


def _plus_panel_crop(width: int, height: int) -> tuple[int, int, int, int]:
    return (0, int(height * 0.65), width, height)


def _gallery_header_crop(width: int, height: int) -> tuple[int, int, int, int]:
    return (0, int(height * 0.22), width, int(height * 0.36))


def _gallery_top_crop(width: int, height: int) -> tuple[int, int, int, int]:
    return (0, 0, width, int(height * 0.22))


def _bottom_bar_crop(width: int, height: int) -> tuple[int, int, int, int]:
    return (0, int(height * 0.93), width, height)


def _modal_crop(width: int, height: int) -> tuple[int, int, int, int]:
    return (0, int(height * 0.44), width, int(height * 0.62))


def _ocr_crop_for_labels(
    labels: tuple[str, ...],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    if labels == ALBUM_LABELS or labels == PLUS_LABELS:
        return _plus_panel_crop(width, height)
    if labels == GALLERY_LABELS or labels == GALLERY_HEADER_LABELS:
        return _gallery_header_crop(width, height)
    if labels == SEND_LABELS:
        return _bottom_bar_crop(width, height)
    return (0, 0, width, height)


def is_wechat_gallery_green(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    return green > 140 and (green - red) > 60 and (green - blue) > 30


def _load_rgb_image(png: bytes) -> Image.Image | None:
    if not png:
        return None
    try:
        return Image.open(io.BytesIO(png)).convert("RGB")
    except Exception:
        return None


def _count_wechat_green(image: Image.Image, box: tuple[int, int, int, int]) -> int:
    left, top, right, bottom = box
    width, height = image.size
    crop = image.crop(
        (
            max(left, 0),
            max(top, 0),
            min(right, width),
            min(bottom, height),
        )
    )
    getter = getattr(crop, "get_flattened_data", None) or crop.getdata
    return sum(1 for pixel in getter() if is_wechat_gallery_green(pixel))


def _green_send_button_centroid(
    png: bytes,
    size: dict[str, int],
) -> tuple[int, int] | None:
    image = _load_rgb_image(png)
    if image is None:
        return None
    width = int(size["width"])
    height = int(size["height"])
    left = int(width * 0.70)
    top = int(height * 0.93)
    crop = image.crop((left, top, min(width, image.size[0]), min(height, image.size[1])))
    getter = getattr(crop, "get_flattened_data", None) or crop.getdata
    pixels = list(getter())
    crop_width, crop_height = crop.size
    xs: list[int] = []
    ys: list[int] = []
    for index, pixel in enumerate(pixels):
        if not is_wechat_gallery_green(pixel):
            continue
        xs.append(index % crop_width)
        ys.append(index // crop_width)
    if len(xs) < SEND_BUTTON_GREEN_MIN:
        return None
    return (left + (min(xs) + max(xs)) // 2, top + (min(ys) + max(ys)) // 2)


def parse_duration_seconds(text: str) -> int | None:
    match = _DURATION_SECONDS_PATTERN.fullmatch((text or "").strip())
    if match is None:
        return None
    hours_raw, minutes_raw, seconds_raw = match.group(1), match.group(2), match.group(3)
    minutes = int(minutes_raw)
    seconds = int(seconds_raw)
    if seconds >= 60:
        return None
    if hours_raw is not None:
        if minutes >= 60:
            return None
        return int(hours_raw) * 3600 + minutes * 60 + seconds
    return minutes * 60 + seconds


def extract_duration_seconds(text: str) -> int | None:
    raw = (text or "").strip()
    if not raw:
        return None
    normalized = raw.translate(str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1"}))
    for candidate in (raw, normalized):
        for match in _EMBEDDED_DURATION_PATTERN.finditer(candidate):
            parsed = parse_duration_seconds(match.group(0))
            if parsed is not None:
                return parsed
    return None


def _build_duration_badge_variants(upscaled: Image.Image) -> list[tuple[Image.Image, bool]]:
    autocontrast = ImageOps.autocontrast(upscaled)
    pixels = list(autocontrast.getdata())
    mean_val = (sum(pixels) / len(pixels)) if pixels else 128.0
    adaptive_hi = min(240, max(145, int(mean_val + 35)))
    adaptive_lo = max(35, min(115, int(mean_val - 35)))
    raw_variants: list[tuple[Image.Image, bool]] = [
        (upscaled.point(lambda p: 0 if p >= 215 else 255), True),
        (upscaled.point(lambda p: 0 if p >= 185 else 255), True),
        (upscaled.point(lambda p: 0 if p >= 155 else 255), True),
        (autocontrast.point(lambda p, hi=adaptive_hi: 0 if p >= hi else 255), True),
        (autocontrast.point(lambda p, lo=adaptive_lo: 0 if p <= lo else 255), True),
        (upscaled.point(lambda p: 255 - p), False),
    ]
    return raw_variants


def _ocr_tile_duration_badge_fallback(
    image: Image.Image,
    tile: dict[str, int],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> int | None:
    tile_size = max(tile["right"] - tile["left"], 1)
    top = max(tile["top"], tile["bottom"] - int(tile_size * 0.34))
    bottom = min(image.height, tile["bottom"] + int(tile_size * 0.06))
    left = max(0, tile["left"])
    right = min(image.width, tile["right"])
    if right - left < 16 or bottom - top < 10:
        return None
    crop_boxes = [
        (left, top, min(right, left + int(tile_size * 0.72)), bottom),
        (max(left, right - int(tile_size * 0.72)), top, right, bottom),
        (left, top, right, bottom),
    ]
    seen_crops: set[tuple[int, int, int, int]] = set()
    for crop_box in crop_boxes:
        if (
            crop_box in seen_crops
            or crop_box[2] - crop_box[0] < 16
            or crop_box[3] - crop_box[1] < 10
        ):
            continue
        seen_crops.add(crop_box)
        cropped = image.crop(crop_box).convert("L")
        upscaled = cropped.resize(
            (max(cropped.width * 3, 1), max(cropped.height * 3, 1)),
            Image.Resampling.LANCZOS,
        )
        for variant, check_density in _build_duration_badge_variants(upscaled):
            if check_density:
                pixels = list(variant.getdata())
                if not pixels:
                    continue
                dark_ratio = sum(1 for value in pixels if value == 0) / len(pixels)
                if dark_ratio < 0.002 or dark_ratio > 0.65:
                    continue
            padded = ImageOps.expand(variant, border=8, fill=255) if check_density else variant
            buffer = io.BytesIO()
            padded.save(buffer, format="PNG")
            try:
                result = runner(
                    [
                        "tesseract",
                        "stdin",
                        "stdout",
                        "--oem",
                        VISUAL_OCR_OEM,
                        "--psm",
                        "7",
                        "-c",
                        "tessedit_char_whitelist=0123456789:",
                    ],
                    input=buffer.getvalue(),
                    capture_output=True,
                    timeout=min(VISUAL_OCR_TIMEOUT_SECONDS, 5),
                    env={**os.environ, "OMP_THREAD_LIMIT": VISUAL_OCR_OMP_THREAD_LIMIT},
                    check=False,
                )
            except Exception:
                continue
            if getattr(result, "returncode", 1) != 0:
                continue
            raw_out = result.stdout
            text = (
                raw_out.decode("utf-8", errors="ignore")
                if isinstance(raw_out, bytes)
                else str(raw_out or "")
            )
            parsed = extract_duration_seconds(text)
            if parsed is not None:
                return parsed
    return None


def _duration_matches(observed: int | None, expected: int) -> bool:
    if observed is None:
        return False
    return abs(int(observed) - int(expected)) <= DURATION_MATCH_TOLERANCE_SECONDS


def _exit_modal_tap(
    nodes: list[dict[str, Any]],
    ocr_boxes: list[Any],
    tsv: str,
    bounds: tuple[int, int, int, int],
    width: int,
    height: int,
) -> tuple[int, int]:
    for node in nodes:
        haystack = compact_ocr_text(f"{node['text']}{node['desc']}")
        if haystack == "退出" or haystack.endswith("退出"):
            return (
                (int(node["left"]) + int(node["right"])) // 2,
                (int(node["top"]) + int(node["bottom"])) // 2,
            )
    found = find_ocr_label_from_tsv(
        tsv,
        EXIT_MODAL_CONFIRM_LABELS,
        origin_x=bounds[0],
        origin_y=bounds[1],
    )
    if found is not None:
        return (round(found.center_x), round(found.center_y))
    for box in ocr_boxes:
        if compact_ocr_text(str(box.text)) == "退出":
            return (round(box.center_x), round(box.center_y))
    return (int(width * 0.70), int(height * 0.57))


def read_local_video_duration_seconds(path: Path) -> int | None:
    parsed = _mp4_duration_seconds(path)
    if parsed is not None:
        return parsed
    return _ffprobe_duration_seconds(path)


def _mp4_duration_seconds(path: Path) -> int | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    marker = data.find(b"mvhd")
    if marker < 0 or marker + 24 > len(data):
        return None
    version = data[marker + 4]
    try:
        if version == 1:
            if marker + 36 > len(data):
                return None
            timescale = int.from_bytes(data[marker + 24 : marker + 28], "big")
            duration = int.from_bytes(data[marker + 28 : marker + 36], "big")
        else:
            timescale = int.from_bytes(data[marker + 16 : marker + 20], "big")
            duration = int.from_bytes(data[marker + 20 : marker + 24], "big")
    except Exception:
        return None
    if timescale <= 0 or duration <= 0:
        return None
    return max(1, round(duration / timescale))


def _ffprobe_duration_seconds(path: Path) -> int | None:
    try:
        completed = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    raw = (completed.stdout or "").strip()
    if completed.returncode != 0 or not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if value <= 0:
        return None
    return max(1, round(value))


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
        duration_reader: Callable[[Path], int | None] = read_local_video_duration_seconds,
        mediastore_waiter: Callable[[str, str], bool] | None = None,
    ):
        self.device_name = device_name
        self.phone_dir = phone_dir
        self.surface_factory = surface_factory
        self.pusher = pusher
        self.scanner = scanner
        self.remover = remover
        self.mkdir = mkdir
        self.sleeper = sleeper
        self.duration_reader = duration_reader
        self.mediastore_waiter = mediastore_waiter

    def send(
        self,
        *,
        receiver: str,
        local_path: Path,
        caption_text: str | None = None,
    ) -> str:
        return self.send_with_result(
            receiver=receiver,
            local_path=local_path,
            caption_text=caption_text,
        ).remote_path

    def send_with_result(
        self,
        *,
        receiver: str,
        local_path: Path,
        caption_text: str | None = None,
    ) -> VideoSendResult:
        if not local_path.is_file() or local_path.stat().st_size <= 0:
            raise VideoSendError("local_video_missing", retryable=False)
        expected_duration_seconds = self.duration_reader(local_path)
        remote_path = unique_phone_video_path(self.phone_dir, suffix=local_path.suffix or ".mp4")
        surface: ChatVideoSurface | None = None
        submitted = False
        caption_sent = False
        try:
            self.mkdir(self.device_name, self.phone_dir)
            self.pusher(self.device_name, local_path, remote_path)
            self.scanner(self.device_name, remote_path)
            mediastore_info: MediaStoreVideoInfo | None = None
            if self.mediastore_waiter is not None:
                wait_result = self.mediastore_waiter(self.device_name, remote_path)
                if isinstance(wait_result, MediaStoreVideoInfo):
                    mediastore_info = wait_result
            elif self.scanner is media_scan:
                mediastore_info = wait_for_mediastore_video_info(
                    self.device_name,
                    remote_path,
                    sleeper=self.sleeper,
                )
            if (
                expected_duration_seconds is None
                and mediastore_info is not None
                and mediastore_info.duration_seconds is not None
            ):
                expected_duration_seconds = mediastore_info.duration_seconds
            self.sleeper(POST_SCAN_SETTLE_SECONDS)
            if self.surface_factory is None:
                raise VideoSendError("video_surface_unavailable", retryable=True)
            surface = self.surface_factory()
            if not surface.open_chat(receiver):
                raise VideoSendError("chat_header_unverified", retryable=True)
            surface.send_album_video(expected_duration_seconds)
            submitted = True
            cleaned_caption = (caption_text or "").strip()
            if cleaned_caption:
                send_inline = getattr(surface, "send_text_in_open_chat", None)
                if callable(send_inline):
                    try:
                        caption_sent = bool(send_inline(cleaned_caption))
                    except Exception:
                        LOGGER.warning(
                            "same-session caption raised receiver=%s; falling back to reply queue",
                            receiver,
                            exc_info=True,
                        )
                        caption_sent = False
            self.sleeper(POST_SEND_SETTLE_SECONDS)
            return VideoSendResult(remote_path=remote_path, caption_sent=caption_sent)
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
