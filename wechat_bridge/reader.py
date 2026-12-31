"""Monitor allowlisted WeChat chats for inbound text and video."""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from wechat_bridge.adb import AdbError, adb_ok
from wechat_bridge.ledger import BridgeLedger, build_event_id, utc_now, video_export_retry_at
from wechat_bridge.matching import (
    canonical_chat_name,
    chat_is_allowlisted,
    chat_is_group,
    extract_user_reply_text,
    matches_group_prefix,
    mentions_bot,
    names_contain,
    strip_unread_prefix,
    title_has_member_count,
)
from wechat_bridge.notifications import (
    ChatNotification,
    classify_message_type,
    parse_wechat_notifications,
)
from wechat_bridge.outbound import QUOTA_EXHAUSTED_REPLY, VIDEO_RECEIVED_ACK, brief_reply
from wechat_bridge.quota import QuotaService, normalize_user_key
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_export import export_video
from wechat_bridge.visual_chat import (
    SAVE_VIDEO_LABELS,
    ChatBubble,
    MediaRegion,
    OcrBox,
    chat_list_ocr_bounds,
    find_ocr_label_in_word_lines,
    header_matches_chat_name,
    is_duration_badge,
    is_garbled_ocr_text,
    is_outgoing_video_bounds,
    latest_inbound_video_bubble,
    ocr_image_tsv,
    parse_tesseract_tsv,
    parse_tesseract_word_lines,
    parse_visual_chat_bubbles,
    png_image_size,
    verify_chat_header,
)

LOGGER = logging.getLogger(__name__)
ECHO_LOOKBACK = timedelta(minutes=10)
ECHO_REPLY_LIMIT = 10
ECHO_MIN_NORMALIZED_LENGTH = 2
_ECHO_LEADING_ARTIFACTS = frozenset("@©①②③④⑤⑥⑦⑧⑨⑩")
CHAT_LIST_SKIP_TEXTS = frozenset({"微信", "通讯录", "发现", "我", "搜索"})
CHAT_LIST_UNREAD_PATTERN = re.compile(r"^\d{1,3}\+?$")
CHAT_LIST_TIME_PATTERN = re.compile(
    r"^(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|"
    r"(?:上午|下午|晚上|凌晨|中午)?\s*\d{1,2}[:：]\d{2})$"
)
CHAT_LIST_TRAILING_TIME_PATTERN = re.compile(
    r"\s+(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|"
    r"(?:上午|下午|晚上|凌晨|中午)?\s*\d{1,2}[:：]\d{2})$"
)
SENDER_LABEL_MAX_GAP = 80
SENDER_INHERIT_MAX_GAP = 120
UNKNOWN_SENDER = "unknown"
NON_VIDEO_MEDIA_TYPES = frozenset({"image", "voice", "sticker", "file", "link"})


@dataclass(frozen=True)
class IncomingMessage:
    chat_name: str
    sender: str
    message_type: str
    text: str
    received_at: str
    fingerprint: str = ""
    outgoing: bool = False
    is_group: bool = False
    mentioned_bot: bool = False
    paired_text: str = ""
    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0


class ChatSurface(Protocol):
    def collect(
        self,
        allowlisted_chats: tuple[str, ...],
        self_display_names: tuple[str, ...],
        group_prefixes: tuple[str, ...] = (),
    ) -> list[IncomingMessage]: ...

    def save_latest_video(self, chat_name: str) -> None: ...

    def close(self) -> None: ...


class NotificationSurface:
    """Fast path: read WeChat notifications over ADB without opening Appium."""

    def __init__(self, device_name: str):
        self.device_name = device_name

    def collect(
        self,
        allowlisted_chats: tuple[str, ...],
        self_display_names: tuple[str, ...],
        group_prefixes: tuple[str, ...] = (),
    ) -> list[IncomingMessage]:
        try:
            dumpsys = adb_ok(self.device_name, "shell", "dumpsys", "notification", timeout=8)
        except AdbError as exc:
            LOGGER.warning("notification probe failed: %s", exc)
            return []
        fallback_received_at = utc_now()
        messages = []
        for item in parse_wechat_notifications(
            dumpsys,
            allowlisted_chats=allowlisted_chats,
            self_display_names=self_display_names,
            group_prefixes=group_prefixes,
        ):
            messages.append(_from_notification(item, fallback_received_at))
        return messages

    def save_latest_video(self, chat_name: str) -> None:
        raise AdbError(f"notification surface cannot save video for {chat_name}")

    def close(self) -> None:
        return None


def _from_notification(item: ChatNotification, received_at: str) -> IncomingMessage:
    posted = item.posted_at or received_at
    return IncomingMessage(
        chat_name=item.chat_name,
        sender=item.sender,
        message_type=item.message_type,
        text=item.text,
        received_at=posted,
        fingerprint=f"notification:{item.chat_name}:{item.sender}:{item.text}:{item.posted_at}",
        is_group=item.is_group,
    )


class AppiumChatSurface:
    """Open allowlisted chats through the existing Sender Appium stack."""

    def __init__(
        self,
        appium_url: str,
        device_name: str,
        *,
        ledger: BridgeLedger | None = None,
        allowlisted_chats: tuple[str, ...] = (),
        clock: Callable[[], datetime] | None = None,
    ):
        from wechat_sender.appium_text_sender import TextWeChatOperator

        self.operator = TextWeChatOperator(appium_url, device_name)
        self.device_name = device_name
        self.ledger = ledger
        self.allowlisted_chats = allowlisted_chats
        self.clock = clock or (lambda: datetime.now(UTC))

    def collect(
        self,
        allowlisted_chats: tuple[str, ...],
        self_display_names: tuple[str, ...],
        group_prefixes: tuple[str, ...] = (),
    ) -> list[IncomingMessage]:
        messages: list[IncomingMessage] = []
        received_at = utc_now()
        self._ensure_wechat_foreground()
        for chat_name in self._target_chats(allowlisted_chats, group_prefixes):
            if self._should_skip_backed_off_chat(chat_name, allowlisted_chats):
                LOGGER.info("skipping backed-off chat=%s reason=open_failure_backoff", chat_name)
                continue
            try:
                if not self.open_chat(chat_name):
                    LOGGER.warning("chat was not opened chat=%s", chat_name)
                    self._record_chat_open_failure(chat_name, allowlisted_chats, "open_failed")
                    self._return_to_chats()
                    continue
                self._record_chat_open_success(chat_name)
                messages.extend(
                    self._read_open_chat(
                        chat_name,
                        self_display_names,
                        received_at,
                        allowlisted_chats,
                        group_prefixes,
                    )
                )
                self._return_to_chats()
            except Exception as exc:
                LOGGER.warning("chat sweep failed chat=%s error=%s", chat_name, type(exc).__name__)
                self._record_chat_open_failure(chat_name, allowlisted_chats, type(exc).__name__)
                self._return_to_chats()
        return messages

    def _ensure_wechat_foreground(self) -> None:
        driver = getattr(self.operator, "driver", None)
        if driver is None:
            return
        try:
            package = str(getattr(driver, "current_package", "") or "")
        except Exception:
            package = ""
        if package == "com.tencent.mm":
            return
        try:
            driver.activate_app("com.tencent.mm")
            time.sleep(0.8)
            return
        except Exception:
            LOGGER.info("activate WeChat skipped")
        try:
            driver.start_activity("com.tencent.mm", ".ui.LauncherUI")
            time.sleep(0.8)
        except Exception:
            LOGGER.warning("unable to bring WeChat to the foreground")

    def _return_to_chats(self) -> None:
        try:
            self.operator.return_to_chats()
        except Exception:
            LOGGER.info("return to chat list skipped")

    def open_chat(self, chat_name: str) -> bool:
        """Bring WeChat forward and open chat_name using the Sender navigation flow."""
        self._ensure_wechat_foreground()
        try:
            if self.operator.is_target_chat_open(chat_name) and self._header_matches(chat_name):
                return True
        except Exception:
            LOGGER.info("target chat open probe skipped chat=%s", chat_name)
        try:
            if not self.operator.is_at_main_page():
                self.operator.return_to_chats()
            opened = self.operator.is_contact_in_recent_chats(chat_name)
            if not opened:
                self.operator._search_and_open_chat(chat_name)
        except Exception as exc:
            LOGGER.warning(
                "chat navigation failed chat=%s error=%s",
                chat_name,
                type(exc).__name__,
            )
            return False
        if self._header_matches(chat_name):
            return True
        LOGGER.warning("opened chat failed header verification chat=%s", chat_name)
        return False

    def _should_skip_backed_off_chat(
        self, chat_name: str, allowlisted_chats: tuple[str, ...]
    ) -> bool:
        if self.ledger is None:
            return False
        if chat_is_allowlisted(chat_name, allowlisted_chats, ()):
            return False
        return not self.ledger.chat_open_allowed(chat_name, now=self.clock())

    def _record_chat_open_failure(
        self,
        chat_name: str,
        allowlisted_chats: tuple[str, ...],
        reason: str,
    ) -> None:
        if self.ledger is None:
            return
        if chat_is_allowlisted(chat_name, allowlisted_chats, ()):
            return
        retry_at = self.ledger.record_chat_open_failure(chat_name, reason=reason, now=self.clock())
        LOGGER.info(
            "chat open backing off chat=%s reason=%s next_attempt_at=%s",
            chat_name,
            reason,
            retry_at,
        )

    def _record_chat_open_success(self, chat_name: str) -> None:
        if self.ledger is None:
            return
        self.ledger.record_chat_open_success(chat_name)

    def _header_matches(self, chat_name: str) -> bool:
        png = self._screenshot_png()
        if not png:
            LOGGER.warning("chat header screenshot missing chat=%s", chat_name)
            return False
        matched, observed = verify_chat_header(png, chat_name)
        if matched:
            return True
        LOGGER.warning(
            "chat header mismatch requested=%s observed=%s",
            chat_name,
            observed or "<empty>",
        )
        return False

    def _target_chats(
        self,
        allowlisted_chats: tuple[str, ...],
        group_prefixes: tuple[str, ...],
    ) -> list[str]:
        targets: list[str] = []
        seen: set[str] = set()
        for name in allowlisted_chats:
            canonical = canonical_chat_name(name)
            key = canonical.casefold()
            if canonical and key not in seen:
                seen.add(key)
                targets.append(canonical)
        if not group_prefixes:
            return targets
        for name in self._recent_chat_names(group_prefixes):
            canonical = canonical_chat_name(name)
            key = canonical.casefold()
            if (
                canonical
                and key not in seen
                and chat_is_allowlisted(name, allowlisted_chats, group_prefixes)
            ):
                seen.add(key)
                targets.append(canonical)
        return targets

    def _recent_chat_names(self, group_prefixes: tuple[str, ...] = ()) -> list[str]:
        source = ""
        try:
            if not self.operator.is_at_main_page():
                self.operator.return_to_chats()
            source = self.operator.driver.page_source or ""
        except Exception:
            source = ""
        names = parse_recent_chat_names(source)
        if names:
            return names
        return self._ocr_recent_group_chat_names(group_prefixes)

    def _ocr_recent_group_chat_names(self, group_prefixes: tuple[str, ...]) -> list[str]:
        if not group_prefixes:
            return []
        png = self._screenshot_png()
        if not png:
            return []
        size = png_image_size(png)
        if size is None:
            return []
        width, height = size
        tsv, bounds, _size = ocr_image_tsv(
            png,
            crop_chat_viewport=False,
            crop_bounds=chat_list_ocr_bounds(width, height),
        )
        if not tsv.strip():
            return []
        lines = parse_tesseract_tsv(tsv, origin_x=bounds[0], origin_y=bounds[1])
        names = parse_chat_list_ocr_titles(lines, group_prefixes)
        if names:
            LOGGER.info("chat-list OCR discovered prefix groups count=%s", len(names))
        return names

    def _read_open_chat(
        self,
        chat_name: str,
        self_display_names: tuple[str, ...],
        received_at: str,
        allowlisted_chats: tuple[str, ...],
        group_prefixes: tuple[str, ...],
    ) -> list[IncomingMessage]:
        png = self._screenshot_png()
        if not png:
            LOGGER.warning("chat screenshot missing; refusing unverified read chat=%s", chat_name)
            return []
        matched, observed = verify_chat_header(png, chat_name)
        if not matched:
            LOGGER.warning(
                "chat header mismatch requested=%s observed=%s; returning no messages",
                chat_name,
                observed or "<empty>",
            )
            return []
        source = ""
        try:
            source = self.operator.driver.page_source or ""
        except Exception:
            source = ""
        title = parse_open_chat_title(source, chat_name=chat_name) or observed or chat_name
        is_group = chat_is_group(
            chat_name,
            group_prefixes=group_prefixes,
            title=title,
            allowlisted_chats=allowlisted_chats,
        )
        parsed = parse_chat_page_source(
            source,
            chat_name=chat_name,
            is_group=is_group,
        )
        if parsed:
            kept: list[IncomingMessage] = []
            for item in parsed:
                if item.outgoing:
                    LOGGER.info(
                        "dropped inbound chat=%s reason=outgoing_direction text=%s",
                        chat_name,
                        item.text[:80],
                    )
                    continue
                if names_contain(item.sender, self_display_names) and item.outgoing:
                    continue
                if is_garbled_ocr_text(item.text):
                    continue
                kept.append(item)
            return kept
        return self._visual_chat_messages(
            chat_name,
            received_at,
            is_group=is_group,
            png=png,
            header_verified=True,
        )

    def _screenshot_png(self) -> bytes:
        try:
            png = self.operator.driver.get_screenshot_as_png()
        except Exception as exc:
            LOGGER.warning("chat screenshot failed error=%s", type(exc).__name__)
            return b""
        return png or b""

    def _visual_chat_messages(
        self,
        chat_name: str,
        received_at: str,
        *,
        is_group: bool,
        png: bytes | None = None,
        header_verified: bool = False,
    ) -> list[IncomingMessage]:
        screenshot = png if png is not None else self._screenshot_png()
        if not screenshot:
            return []
        return verified_visual_messages(
            screenshot,
            chat_name=chat_name,
            received_at=received_at,
            is_group=is_group,
            header_verified=header_verified,
        )

    def save_latest_video(self, chat_name: str) -> None:
        if not self.open_chat(chat_name):
            raise RuntimeError(f"chat header was not verified for {chat_name}")
        driver = self.operator.driver
        size = driver.get_window_size()
        width = int(size["width"])
        height = int(size["height"])
        tap = self._latest_video_tap(size)
        driver.tap([tap])
        time.sleep(1.5)
        try:
            driver.tap([(int(width * 0.92), int(height * 0.962))])
            time.sleep(0.8)
        except Exception:
            LOGGER.info("video more-menu tap skipped")
        saved = self._click_save_video_accessibility() or self._tap_save_video_label()
        if not saved:
            self._long_press_video_center(width, height)
            time.sleep(0.8)
            saved = self._click_save_video_accessibility() or self._tap_save_video_label()
        if saved:
            time.sleep(1.5)
        else:
            LOGGER.warning("save video control was not found chat=%s", chat_name)
        for _ in range(2):
            try:
                driver.press_keycode(4)
            except Exception:
                pass
        self.operator.return_to_chats()

    def _latest_video_tap(self, size: dict[str, int]) -> tuple[int, int]:
        png = self._screenshot_png()
        if png:
            bubbles, parsed_size = parse_visual_chat_bubbles(
                png,
                enable_bubble_fallback=False,
            )
            video = latest_inbound_video_bubble(bubbles, screen_width=parsed_size[0])
            if video is not None:
                return video.tap_point
        LOGGER.warning("left-side video bubble was not detected; using visual fallback tap")
        return (int(size["width"] * 0.32), int(size["height"] * 0.62))

    def _click_save_video_accessibility(self) -> bool:
        driver = self.operator.driver
        for label in SAVE_VIDEO_LABELS:
            try:
                from appium.webdriver.common.appiumby import AppiumBy

                elements = driver.find_elements(AppiumBy.XPATH, f"//*[@text='{label}']")
                if elements:
                    elements[0].click()
                    return True
            except Exception:
                continue
        return False

    def _long_press_video_center(self, width: int, height: int) -> None:
        driver = self.operator.driver
        center_x = width // 2
        center_y = height // 2
        try:
            driver.execute_script(
                "mobile: longClickGesture",
                {"x": center_x, "y": center_y, "duration": 1000},
            )
            return
        except Exception:
            LOGGER.info("video center long-press gesture skipped")
        try:
            driver.swipe(center_x, center_y, center_x, center_y, 1000)
        except Exception:
            LOGGER.info("video center long-press swipe skipped")

    def _tap_save_video_label(self) -> bool:
        png = self._screenshot_png()
        if not png:
            return False
        # ocr_image_tsv -> run_tesseract_tsv keeps OMP_THREAD_LIMIT=1.
        tsv, bounds, size = ocr_image_tsv(png, crop_chat_viewport=False)
        word_lines = parse_tesseract_word_lines(tsv, origin_x=bounds[0], origin_y=bounds[1])
        found = find_ocr_label_in_word_lines(word_lines)
        if found is None:
            return False
        match, label = found
        height = int(size[1] or 0)
        try:
            height = int(self.operator.driver.get_window_size()["height"] or height)
        except Exception:
            pass
        tap_x = round(match.center_x)
        tap_y = max(0, int(match.center_y) - int(height * 0.045))
        LOGGER.info("visual save-video tap label=%s tap=(%s, %s)", label, tap_x, tap_y)
        try:
            self.operator.driver.tap([(tap_x, tap_y)])
            time.sleep(1.0)
            return True
        except Exception as exc:
            LOGGER.warning("visual save-video tap failed error=%s", type(exc).__name__)
            return False

    def close(self) -> None:
        try:
            self.operator.close()
        except Exception:
            LOGGER.warning("failed to close reader Appium session")


def parse_recent_chat_names(source: str) -> list[str]:
    if not source.strip():
        return []
    try:
        root = ET.fromstring(source)
    except ET.ParseError:
        return []
    names: list[str] = []
    seen: set[str] = set()
    skip = {"微信", "通讯录", "发现", "我", "搜索"}
    for node in root.iter():
        text = (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
        if not text or text in skip or len(text) > 64:
            continue
        canonical = canonical_chat_name(text)
        if canonical and canonical not in seen:
            seen.add(canonical)
            names.append(text)
    return names


def _chat_list_line_is_noise(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped in CHAT_LIST_SKIP_TEXTS:
        return True
    if CHAT_LIST_UNREAD_PATTERN.fullmatch(stripped):
        return True
    if CHAT_LIST_TIME_PATTERN.fullmatch(stripped):
        return True
    if stripped.startswith("[") and stripped.endswith("条]"):
        return True
    return False


def _clean_chat_list_title(text: str) -> str:
    cleaned = strip_unread_prefix(text)
    return CHAT_LIST_TRAILING_TIME_PATTERN.sub("", cleaned).strip()


def parse_chat_list_ocr_titles(
    lines: Sequence[OcrBox],
    group_prefixes: tuple[str, ...],
) -> list[str]:
    usable: list[OcrBox] = []
    for line in lines:
        raw = line.text.strip()
        cleaned = _clean_chat_list_title(raw)
        if (
            not cleaned
            or _chat_list_line_is_noise(raw)
            or _chat_list_line_is_noise(cleaned)
            or is_garbled_ocr_text(cleaned)
            or len(cleaned) > 64
        ):
            continue
        usable.append(
            OcrBox(
                text=cleaned,
                left=line.left,
                top=line.top,
                right=line.right,
                bottom=line.bottom,
            )
        )
    usable.sort(key=lambda item: (item.top, item.left))
    names: list[str] = []
    seen: set[str] = set()
    for line in usable:
        title = line.text
        if not matches_group_prefix(title, group_prefixes):
            continue
        key = canonical_chat_name(title).casefold()
        if key and key not in seen:
            seen.add(key)
            names.append(title)
    return names


def parse_open_chat_title(source: str, *, chat_name: str) -> str:
    if not source.strip():
        return ""
    try:
        root = ET.fromstring(source)
    except ET.ParseError:
        return ""
    canonical = canonical_chat_name(chat_name)
    for node in root.iter():
        text = (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
        if not text:
            continue
        if header_matches_chat_name(text, chat_name) or (
            title_has_member_count(text) and canonical_chat_name(text) == canonical
        ):
            return text
    return ""


def parse_chat_page_source(
    source: str,
    *,
    chat_name: str,
    is_group: bool = False,
) -> list[IncomingMessage]:
    if not source.strip():
        return []
    try:
        root = ET.fromstring(source)
    except ET.ParseError:
        return []
    width = 1080
    for node in root.iter():
        bounds = node.attrib.get("bounds") or ""
        if bounds.startswith("[0,0]"):
            try:
                width = int(bounds.split("][")[1].split(",")[0])
            except (IndexError, ValueError):
                pass
            break
    received_at = utc_now()
    skip = {chat_name, canonical_chat_name(chat_name), "微信", "通讯录", "发现", "我"}
    nodes: list[tuple[str, str, int, int, int, int, bool]] = []
    for node in root.iter():
        text = (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
        if not text or text in skip or title_has_member_count(text):
            continue
        bounds = node.attrib.get("bounds") or ""
        outgoing = False
        left = 0
        top = 0
        right = 0
        bottom = 0
        try:
            left = int(bounds.split("[")[1].split(",")[0])
            top = int(bounds.split("[")[1].split(",")[1].split("]")[0])
            right = int(bounds.split("][")[1].split(",")[0])
            bottom = int(bounds.split("][")[1].split(",")[1].split("]")[0])
            outgoing = left > width * 0.55
        except (IndexError, ValueError):
            outgoing = False
        nodes.append((text, bounds, left, top, right, bottom, outgoing))
    messages: list[IncomingMessage] = []
    pending_sender = UNKNOWN_SENDER if is_group else chat_name
    pending_sender_bottom: int | None = None
    previous_bottom: int | None = None
    for index, (text, bounds, left, top, right, bottom, outgoing) in enumerate(nodes):
        height = max(bottom - top, 1)
        following = nodes[index + 1] if index + 1 < len(nodes) else None
        if (
            is_group
            and not outgoing
            and classify_message_type(text) == "text"
            and following is not None
            and not following[6]
            and height <= 36
            and len(text) <= 32
            and 0 <= following[3] - bottom <= SENDER_LABEL_MAX_GAP
            and following[5] - following[3] >= height
        ):
            pending_sender = text
            pending_sender_bottom = bottom
            previous_bottom = bottom
            continue
        if previous_bottom is not None and top - previous_bottom > SENDER_INHERIT_MAX_GAP:
            pending_sender = UNKNOWN_SENDER if is_group else chat_name
            pending_sender_bottom = None
        sender = chat_name
        if is_group:
            if (
                pending_sender_bottom is not None
                and top - pending_sender_bottom <= SENDER_LABEL_MAX_GAP
            ):
                sender = pending_sender
            elif pending_sender != UNKNOWN_SENDER and (
                previous_bottom is None or top - previous_bottom <= SENDER_INHERIT_MAX_GAP
            ):
                sender = pending_sender
            else:
                sender = UNKNOWN_SENDER
        reply_text = extract_user_reply_text(text)
        message_type = classify_message_type(reply_text)
        if message_type != "video" and is_duration_badge(reply_text):
            message_type = "video"
        if message_type == "video" and is_outgoing_video_bounds(
            left,
            top,
            right,
            bottom,
            screen_width=width,
        ):
            outgoing = True
        messages.append(
            IncomingMessage(
                chat_name=chat_name,
                sender=sender,
                message_type=message_type,
                text=reply_text,
                received_at=received_at,
                fingerprint=f"ui:{bounds}:{reply_text}",
                outgoing=outgoing,
                is_group=is_group,
                left=_bounds_value(bounds, 0),
                top=_bounds_value(bounds, 1),
                right=_bounds_value(bounds, 2),
                bottom=_bounds_value(bounds, 3),
            )
        )
        previous_bottom = bottom
    return messages[-8:]


def verified_visual_messages(
    png: bytes,
    *,
    chat_name: str,
    received_at: str,
    is_group: bool,
    header_text: str | None = None,
    header_verified: bool = False,
    tsv: str | None = None,
    media_regions: list[MediaRegion] | None = None,
) -> list[IncomingMessage]:
    if not header_verified:
        matched, observed = verify_chat_header(png, chat_name, header_text=header_text)
        if not matched:
            LOGGER.warning(
                "chat header mismatch requested=%s observed=%s; returning no messages",
                chat_name,
                observed or "<empty>",
            )
            return []
    bubbles, size = parse_visual_chat_bubbles(
        png,
        tsv=tsv,
        media_regions=media_regions,
    )
    return visual_bubbles_to_messages(
        bubbles,
        chat_name=chat_name,
        received_at=received_at,
        is_group=is_group,
        screen_width=size[0],
    )


def visual_bubbles_to_messages(
    bubbles: list[ChatBubble],
    *,
    chat_name: str,
    received_at: str,
    is_group: bool,
    screen_width: int,
) -> list[IncomingMessage]:
    messages: list[IncomingMessage] = []
    pending_sender = UNKNOWN_SENDER if is_group else chat_name
    pending_sender_bottom: int | None = None
    previous_bottom: int | None = None
    for bubble in bubbles:
        if bubble.side != "left":
            continue
        if is_garbled_ocr_text(bubble.text):
            continue
        if bubble.message_type == "video" and is_outgoing_video_bounds(
            bubble.left,
            bubble.top,
            bubble.right,
            bubble.bottom,
            screen_width=screen_width,
        ):
            continue
        if bubble.role == "sender_label":
            pending_sender = bubble.text
            pending_sender_bottom = bubble.bottom
            previous_bottom = bubble.bottom
            continue
        if previous_bottom is not None and bubble.top - previous_bottom > SENDER_INHERIT_MAX_GAP:
            pending_sender = UNKNOWN_SENDER if is_group else chat_name
            pending_sender_bottom = None
        sender = chat_name
        if is_group:
            if (
                pending_sender_bottom is not None
                and bubble.top - pending_sender_bottom <= SENDER_LABEL_MAX_GAP
            ):
                sender = pending_sender
            elif pending_sender != UNKNOWN_SENDER and (
                previous_bottom is None or bubble.top - previous_bottom <= SENDER_INHERIT_MAX_GAP
            ):
                sender = pending_sender
            else:
                sender = UNKNOWN_SENDER
        reply_text = extract_user_reply_text(bubble.text)
        messages.append(
            IncomingMessage(
                chat_name=chat_name,
                sender=sender,
                message_type=bubble.message_type,
                text=reply_text[:500],
                received_at=received_at,
                fingerprint=(
                    f"ocr:{chat_name}:{bubble.left},{bubble.top},"
                    f"{bubble.right},{bubble.bottom}:{reply_text[:80]}"
                ),
                is_group=is_group,
                left=bubble.left,
                top=bubble.top,
                right=bubble.right,
                bottom=bubble.bottom,
            )
        )
        previous_bottom = bubble.bottom
    return messages[-8:]


class InboundReader:
    def __init__(
        self,
        settings: BridgeSettings,
        ledger: BridgeLedger,
        *,
        notification_surface: ChatSurface | None = None,
        chat_surface_factory: Callable[[], ChatSurface] | None = None,
        clock: Callable[[], datetime] | None = None,
        quota: QuotaService | None = None,
        reply_enqueue: Callable[..., Any] | None = None,
    ):
        self.settings = settings
        self.ledger = ledger
        self.notification_surface = notification_surface or NotificationSurface(
            settings.device_name
        )
        self.chat_surface_factory = chat_surface_factory
        self.clock = clock or (lambda: datetime.now(UTC))
        self.quota = quota
        self.reply_enqueue = reply_enqueue

    def sweep(self, *, deadline: float) -> list[str]:
        recorded: list[str] = []
        surface: ChatSurface | None = None
        try:
            surface = self._export_pending_if_due(surface, deadline=deadline, reason="sweep_start")
            messages = self.notification_surface.collect(
                self.settings.allowlisted_chats,
                self.settings.self_display_names,
                self.settings.group_prefixes,
            )
            if self.chat_surface_factory:
                if time.monotonic() >= deadline:
                    LOGGER.info("chat scan deferred; lock budget exhausted after video export")
                else:
                    try:
                        if surface is None:
                            surface = self.chat_surface_factory()
                        ui_messages = surface.collect(
                            self.settings.allowlisted_chats,
                            self.settings.self_display_names,
                            self.settings.group_prefixes,
                        )
                        messages = _merge_messages(messages, ui_messages)
                    except Exception as exc:
                        LOGGER.warning(
                            "chat scan skipped error=%s",
                            type(exc).__name__,
                        )
            recorded.extend(self._persist(messages))
            self.pair_group_videos()
            self.expire_unpaired_group_videos()
            surface = self._export_pending_if_due(
                surface, deadline=deadline, reason="after_chat_scan"
            )
        finally:
            if surface is not None:
                surface.close()
        return recorded

    def _export_pending_if_due(
        self,
        surface: ChatSurface | None,
        *,
        deadline: float,
        reason: str,
    ) -> ChatSurface | None:
        pending_video = self.ledger.due_inbound(("pending_export",), limit=1)
        if not pending_video:
            return surface
        event_id = str(pending_video[0].get("event_id") or "")
        chat_name = str(pending_video[0].get("chat_name") or "")
        if not self.chat_surface_factory:
            LOGGER.info(
                "video export deferred; chat surface unavailable event_id=%s chat=%s reason=%s",
                event_id[:12],
                chat_name,
                reason,
            )
            return surface
        if time.monotonic() >= deadline:
            LOGGER.info(
                "video export deferred due to lock budget event_id=%s chat=%s reason=%s",
                event_id[:12],
                chat_name,
                reason,
            )
            return surface
        LOGGER.info(
            "starting pending video export event_id=%s chat=%s reason=%s",
            event_id[:12],
            chat_name,
            reason,
        )
        if surface is None:
            surface = self.chat_surface_factory()
        self.export_pending(surface, deadline=deadline)
        return surface

    def _persist(self, messages: list[IncomingMessage]) -> list[str]:
        recorded: list[str] = []
        skipped = self._scroll_shift_duplicates(messages)
        visual_seen: dict[str, list[IncomingMessage]] = {}
        for item in messages:
            prepared = self._prepare_inbound(item)
            if prepared is None:
                continue
            if id(item) in skipped or id(prepared) in skipped:
                visual_seen.setdefault(prepared.chat_name, []).append(prepared)
                continue
            if _is_visual_message(prepared):
                visual_seen.setdefault(prepared.chat_name, []).append(prepared)
            event_id = build_event_id(
                chat_name=prepared.chat_name,
                sender=prepared.sender,
                message_type=prepared.message_type,
                text=prepared.text,
                received_at=prepared.fingerprint or prepared.received_at,
                fingerprint=prepared.fingerprint,
            )
            status = self._initial_status(prepared)
            outcome, _row = self.ledger.record_inbound(
                {
                    "event_id": event_id,
                    "chat_name": prepared.chat_name,
                    "sender": prepared.sender,
                    "message_type": prepared.message_type,
                    "text": prepared.text,
                    "received_at": prepared.received_at,
                    "delivery_status": status,
                    "fingerprint": prepared.fingerprint,
                    "is_group": prepared.is_group,
                    "mentioned_bot": prepared.mentioned_bot,
                    "paired_text": prepared.paired_text or None,
                }
            )
            if outcome == "duplicate":
                LOGGER.info(
                    "dropped inbound chat=%s reason=duplicate type=%s",
                    prepared.chat_name,
                    prepared.message_type,
                )
                continue
            recorded.append(event_id)
            self._after_recorded(prepared, event_id, status)
            LOGGER.info(
                "recorded inbound event type=%s chat=%s group=%s status=%s mentioned=%s",
                prepared.message_type,
                prepared.chat_name,
                prepared.is_group,
                status,
                prepared.mentioned_bot,
            )
        for chat_name, bubbles in visual_seen.items():
            self.ledger.set_visual_snapshot(
                chat_name,
                [
                    {
                        "text": bubble.text,
                        "message_type": bubble.message_type,
                        "left": bubble.left,
                        "right": bubble.right,
                        "top": bubble.top,
                        "bottom": bubble.bottom,
                    }
                    for bubble in bubbles
                ],
            )
        return recorded

    def _prepare_inbound(self, item: IncomingMessage) -> IncomingMessage | None:
        reply_text = extract_user_reply_text(item.text)
        item = replace(item, text=reply_text or item.text)
        if item.outgoing:
            LOGGER.info(
                "dropped inbound chat=%s reason=outgoing_direction type=%s",
                item.chat_name,
                item.message_type,
            )
            return None
        if self._is_self_echo(item):
            LOGGER.info(
                "dropped inbound chat=%s reason=self_echo text=%s",
                item.chat_name,
                item.text[:80],
            )
            return None
        if not chat_is_allowlisted(
            item.chat_name,
            self.settings.allowlisted_chats,
            self.settings.group_prefixes,
        ):
            LOGGER.info(
                "dropped inbound chat=%s reason=not_allowlisted",
                item.chat_name,
            )
            return None
        is_group = item.is_group or chat_is_group(
            item.chat_name,
            group_prefixes=self.settings.group_prefixes,
            allowlisted_chats=self.settings.allowlisted_chats,
        )
        mentioned = mentions_bot(item.text, self.settings.mention_names)
        if is_group and item.message_type != "video" and not mentioned:
            LOGGER.info(
                "dropped inbound chat=%s reason=group_without_mention type=%s",
                item.chat_name,
                item.message_type,
            )
            return None
        if item.message_type != "video" and item.message_type not in NON_VIDEO_MEDIA_TYPES | {
            "text"
        }:
            LOGGER.info(
                "dropped inbound chat=%s reason=unsupported_type type=%s",
                item.chat_name,
                item.message_type,
            )
            return None
        return replace(item, is_group=is_group, mentioned_bot=mentioned)

    def _is_self_echo(self, item: IncomingMessage) -> bool:
        if item.outgoing:
            return True
        if item.left or item.right:
            return False
        if not names_contain(item.sender, self.settings.self_display_names):
            return False
        return self._is_exact_recent_sent_echo(item)

    def _is_exact_recent_sent_echo(self, item: IncomingMessage) -> bool:
        since = (
            (self.clock() - ECHO_LOOKBACK).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
        rows = self.ledger.recent_sent_replies(
            item.chat_name,
            since=since,
            limit=ECHO_REPLY_LIMIT,
        )
        sent_texts: list[str] = []
        for row in rows:
            sent_texts.extend(reply_texts_from_row(row))
        inbound = normalize_echo_text(item.text)
        if not inbound:
            return False
        return any(inbound == normalize_echo_text(reply) for reply in sent_texts)

    def _initial_status(self, item: IncomingMessage) -> str:
        if item.message_type in NON_VIDEO_MEDIA_TYPES:
            return "pending_webhook"
        if item.message_type != "video":
            return "pending_webhook"
        if item.is_group:
            return "pending_pair"
        return "pending_export"

    def _after_recorded(self, item: IncomingMessage, event_id: str, status: str) -> None:
        if item.message_type != "video" or status != "pending_export":
            return
        row = self.ledger.get_inbound(event_id)
        if row is None:
            return
        self._admit_video(row)

    def _admit_video(self, row: dict) -> bool:
        current = self.ledger.get_inbound(str(row["event_id"])) or row
        if self.quota is None:
            self.ledger.open_video_session(
                chat_name=str(current["chat_name"]),
                sender=str(current["sender"]),
                event_id=str(current["event_id"]),
                ttl_seconds=self.settings.video_session_ttl_seconds,
            )
            self._issue_task_lease(current)
            self._attach_or_supersede_pre_video_texts(current)
            return True
        user_key = normalize_user_key(
            chat_name=str(current["chat_name"]),
            sender=str(current["sender"]),
            is_group=bool(current.get("is_group")),
        )
        result = self.quota.consume(user_key, str(current["event_id"]))
        if not result.allowed:
            self.ledger.update_inbound(
                current["event_id"],
                delivery_status="quota_blocked",
                last_error="quota_exhausted",
            )
            self._enqueue_notice(
                receiver=str(current["chat_name"]),
                text=QUOTA_EXHAUSTED_REPLY,
                idempotency_key=f"quota:{current['event_id']}",
            )
            LOGGER.info("blocked video after quota exhaustion chat=%s", current.get("chat_name"))
            return False
        self.ledger.open_video_session(
            chat_name=str(current["chat_name"]),
            sender=str(current["sender"]),
            event_id=str(current["event_id"]),
            ttl_seconds=self.settings.video_session_ttl_seconds,
        )
        self._issue_task_lease(current)
        self._attach_or_supersede_pre_video_texts(current)
        if not result.replayed:
            self._enqueue_notice(
                receiver=str(current["chat_name"]),
                text=VIDEO_RECEIVED_ACK,
                idempotency_key=f"video-ack:{current['event_id']}",
            )
        return True

    def _attach_or_supersede_pre_video_texts(self, row: dict) -> None:
        window = self.settings.group_video_pair_window_seconds
        paired = self.ledger.consume_recent_pre_video_texts(
            chat_name=str(row["chat_name"]),
            sender=str(row["sender"]),
            video_event_id=str(row["event_id"]),
            video_received_at=str(row.get("received_at") or ""),
            window_seconds=window,
            is_group=bool(row.get("is_group")),
        )
        if paired:
            LOGGER.info(
                "paired pre-video text chat=%s sender=%s chars=%s",
                row.get("chat_name"),
                row.get("sender"),
                len(paired),
            )
        superseded = self.ledger.supersede_pending_texts_before(
            chat_name=str(row["chat_name"]),
            sender=str(row["sender"]),
            received_at=str(row.get("received_at") or ""),
        )
        if superseded:
            LOGGER.info(
                "superseded %s stale text events chat=%s sender=%s",
                len(superseded),
                row.get("chat_name"),
                row.get("sender"),
            )

    def _issue_task_lease(self, row: dict) -> None:
        instruction = str(row.get("paired_text") or "").strip()
        self.ledger.issue_task_lease(
            chat_name=str(row["chat_name"]),
            sender=str(row["sender"]),
            event_id=str(row["event_id"]),
            ttl_seconds=self.settings.task_lease_ttl_seconds,
            max_turns=self.settings.task_max_turns,
            state="processing" if instruction else "awaiting_option",
        )

    def _enqueue_notice(self, *, receiver: str, text: str, idempotency_key: str) -> None:
        if self.reply_enqueue is None:
            return
        self.reply_enqueue(
            receiver=receiver,
            messages=[brief_reply(text)],
            device_name=self.settings.device_name,
            idempotency_key=idempotency_key,
        )

    def _scroll_shift_duplicates(self, messages: list[IncomingMessage]) -> set[int]:
        skipped: set[int] = set()
        by_chat: dict[str, list[IncomingMessage]] = {}
        for item in messages:
            if not _is_visual_message(item) or item.message_type not in {"text", "video"}:
                continue
            by_chat.setdefault(item.chat_name, []).append(item)
        for chat_name, bubbles in by_chat.items():
            previous = self.ledger.get_visual_snapshot(chat_name)
            unmatched_previous = list(previous)
            for bubble in sorted(bubbles, key=lambda item: (item.top, item.left)):
                if bubble.message_type == "video":
                    match_index = _match_shifted_video_bubble(bubble, unmatched_previous)
                else:
                    match_index = _match_shifted_bubble(bubble, unmatched_previous)
                if match_index is None:
                    continue
                unmatched_previous.pop(match_index)
                skipped.add(id(bubble))
        return skipped

    def pair_group_videos(self) -> list[str]:
        paired: list[str] = []
        window = self.settings.group_video_pair_window_seconds
        now = self.clock()
        pending_videos = self.ledger.due_inbound(("pending_pair",), limit=50)
        for video in pending_videos:
            mention = self._matching_mention(video, window_seconds=window, now=now)
            if mention is None:
                continue
            self.ledger.pair_group_video_with_mention(
                video_event_id=str(video["event_id"]),
                mention_event_id=str(mention["event_id"]),
                paired_text=str(mention.get("text") or ""),
            )
            if not self._admit_video(video):
                paired.append(video["event_id"])
                continue
            paired.append(video["event_id"])
            LOGGER.info(
                "paired group video chat=%s sender=%s",
                video["chat_name"],
                video["sender"],
            )
        return paired

    def expire_unpaired_group_videos(self) -> list[str]:
        expired: list[str] = []
        window = self.settings.group_video_pair_window_seconds
        now = self.clock()
        for video in self.ledger.due_inbound(("pending_pair",), limit=50):
            created = _parse_timestamp(video.get("created_at") or "")
            if created is None:
                continue
            age = (now - created).total_seconds()
            if age < window:
                continue
            self.ledger.update_inbound(
                video["event_id"],
                delivery_status="ignored",
                last_error="unpaired_group_video",
            )
            expired.append(video["event_id"])
            LOGGER.info(
                "ignored unpaired group video chat=%s sender=%s",
                video["chat_name"],
                video["sender"],
            )
        return expired

    def _matching_mention(
        self,
        video: dict,
        *,
        window_seconds: int,
        now: datetime,
    ) -> dict | None:
        video_created = _parse_timestamp(video.get("created_at") or "") or now
        candidates = self.ledger.unpaired_group_mentions(
            chat_name=video["chat_name"],
            sender=video["sender"],
        )
        best: dict | None = None
        best_delta: float | None = None
        for mention in candidates:
            mention_created = _parse_timestamp(mention.get("created_at") or "") or now
            delta = abs((mention_created - video_created).total_seconds())
            if delta > window_seconds:
                continue
            if best_delta is None or delta < best_delta:
                best = mention
                best_delta = delta
        return best

    def export_pending(self, surface: ChatSurface, *, deadline: float) -> None:
        for row in self.ledger.due_inbound(("pending_export",), limit=3):
            event_id = str(row.get("event_id") or "")
            if time.monotonic() >= deadline:
                LOGGER.info(
                    "video export deferred due to lock budget event_id=%s chat=%s",
                    event_id[:12],
                    row.get("chat_name"),
                )
                return
            self._export_video(row, surface)

    def _export_video(self, row: dict, surface: ChatSurface) -> None:
        event_id = row["event_id"]
        LOGGER.info(
            "video export started event_id=%s chat=%s",
            event_id[:12],
            row.get("chat_name"),
        )
        try:
            local_path = export_video(
                device_name=self.settings.device_name,
                media_paths=self.settings.video_media_paths,
                destination_dir=self.settings.media_dir,
                event_id=event_id,
                timeout_seconds=min(self.settings.video_export_timeout_seconds, 20.0),
                save_video=lambda: surface.save_latest_video(row["chat_name"]),
            )
        except Exception as exc:
            LOGGER.error(
                "video export failed event_id=%s error=%s", event_id[:12], type(exc).__name__
            )
            attempt_count = int(row.get("attempt_count") or 0) + 1
            retry_at = video_export_retry_at(attempt_count)
            self.ledger.update_inbound(
                event_id,
                last_error=type(exc).__name__,
                delivery_status="pending_export",
                attempt_count=attempt_count,
                next_attempt_at=retry_at,
            )
            LOGGER.info(
                "video export backing off event_id=%s attempt=%s next_attempt_at=%s",
                event_id[:12],
                attempt_count,
                retry_at,
            )
            return
        next_status = "pending_upload" if self.settings.drive_configured else "pending_webhook"
        self.ledger.update_inbound(
            event_id,
            local_file_path=str(local_path),
            delivery_status=next_status,
            last_error=None,
            next_attempt_at=None,
        )
        LOGGER.info(
            "video export completed event_id=%s chat=%s status=%s",
            event_id[:12],
            row.get("chat_name"),
            next_status,
        )


_BOUNDS_PATTERN = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_X_SHIFT_TOLERANCE = 36
_Y_STAY_TOLERANCE = 24
_VIDEO_SIZE_TOLERANCE = 64


def _bounds_value(bounds: str, index: int) -> int:
    match = _BOUNDS_PATTERN.search(bounds or "")
    if match is None:
        return 0
    return int(match.group(index + 1))


def _match_shifted_bubble(
    bubble: IncomingMessage,
    previous: list[dict],
) -> int | None:
    for index, item in enumerate(previous):
        if str(item.get("message_type") or "text") != bubble.message_type:
            continue
        if str(item.get("text") or "") != bubble.text:
            continue
        left = int(item.get("left") or 0)
        right = int(item.get("right") or 0)
        if abs(left - bubble.left) > _X_SHIFT_TOLERANCE:
            continue
        if abs(right - bubble.right) > _X_SHIFT_TOLERANCE:
            continue
        return index
    return None


def _match_shifted_video_bubble(
    bubble: IncomingMessage,
    previous: list[dict],
) -> int | None:
    for index, item in enumerate(previous):
        if str(item.get("message_type") or "") != "video":
            continue
        previous_text = str(item.get("text") or "")
        if (
            is_duration_badge(previous_text)
            and is_duration_badge(bubble.text)
            and previous_text != bubble.text
        ):
            continue
        left = int(item.get("left") or 0)
        right = int(item.get("right") or 0)
        top = int(item.get("top") or 0)
        bottom = int(item.get("bottom") or 0)
        if abs(left - bubble.left) > _X_SHIFT_TOLERANCE:
            continue
        if abs(right - bubble.right) > _X_SHIFT_TOLERANCE:
            continue
        previous_width = max(right - left, 1)
        previous_height = max(bottom - top, 1)
        current_width = max(bubble.right - bubble.left, 1)
        current_height = max(bubble.bottom - bubble.top, 1)
        size_ok = (
            abs(previous_width - current_width) <= _VIDEO_SIZE_TOLERANCE
            and abs(previous_height - current_height) <= _VIDEO_SIZE_TOLERANCE
        )
        moved_up = bubble.top + _Y_STAY_TOLERANCE < top
        if bubble.top > top + _Y_STAY_TOLERANCE:
            continue
        if size_ok or moved_up:
            return index
    return None


def _message_text_key(item: IncomingMessage) -> tuple[str, str, str, str]:
    return (item.chat_name, item.sender, item.message_type, item.text)


def _is_visual_message(item: IncomingMessage) -> bool:
    return item.fingerprint.startswith("ocr:") or item.fingerprint.startswith("ui:")


def _merge_messages(
    first: list[IncomingMessage],
    second: list[IncomingMessage],
) -> list[IncomingMessage]:
    merged: list[IncomingMessage] = []
    seen_notification_keys: set[tuple[str, str, str, str]] = set()
    seen_visual_fingerprints: set[str] = set()
    notification_keys: set[tuple[str, str, str, str]] = set()
    visual_keys: set[tuple[str, str, str, str]] = set()
    for item in [*first, *second]:
        key = _message_text_key(item)
        if _is_visual_message(item):
            fingerprint = item.fingerprint
            if fingerprint and fingerprint in seen_visual_fingerprints:
                continue
            if key in notification_keys:
                continue
            if fingerprint:
                seen_visual_fingerprints.add(fingerprint)
            visual_keys.add(key)
            merged.append(item)
            continue
        if key in seen_notification_keys or key in visual_keys:
            continue
        seen_notification_keys.add(key)
        notification_keys.add(key)
        merged.append(item)
    return merged


def _parse_timestamp(value: str) -> datetime | None:
    raw = value.strip()
    if not raw:
        return None
    if raw.isdigit():
        stamp = int(raw)
        if stamp > 10**12:
            stamp = stamp / 1000
        return datetime.fromtimestamp(stamp, UTC)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def normalize_echo_text(text: str) -> str:
    value = text.strip()
    while value and (value[0] in _ECHO_LEADING_ARTIFACTS or value[0].isspace()):
        value = value[1:].lstrip()
    cleaned: list[str] = []
    for character in value:
        if character.isspace():
            continue
        category = unicodedata.category(character)
        if category.startswith("P") or category.startswith("S"):
            continue
        cleaned.append(character.casefold())
    return "".join(cleaned)


def reply_texts_from_row(row: dict) -> list[str]:
    raw = row.get("messages_json") or "[]"
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    return [str(item) for item in payload if str(item).strip()]


def is_recent_sent_echo(inbound_text: str, sent_replies: list[str]) -> bool:
    inbound = normalize_echo_text(inbound_text)
    if len(inbound) < ECHO_MIN_NORMALIZED_LENGTH:
        return False
    for reply in sent_replies:
        if inbound == normalize_echo_text(reply):
            return True
    return False


def minute_stamp(value: str | None = None) -> str:
    if value:
        return value[:16]
    return datetime.now(UTC).replace(microsecond=0).isoformat()[:16]
