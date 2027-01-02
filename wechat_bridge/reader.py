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
from difflib import SequenceMatcher
from typing import Any, Protocol

from wechat_bridge.adb import AdbError, adb_ok
from wechat_bridge.ledger import (
    BridgeLedger,
    build_event_id,
    log_video_pipeline_stage,
    parse_received_at,
    utc_now,
    video_download_retry_at,
    video_export_retry_at,
)
from wechat_bridge.matching import (
    EXCLUDED_CHAT_DIGEST_PREFIX,
    canonical_chat_name,
    chat_is_allowlisted,
    chat_is_group,
    chat_is_monitored,
    correct_chat_group_prefix,
    extract_user_reply_text,
    is_dynamic_private_chat_candidate,
    is_ephemeral_group_identity,
    is_system_chat_name,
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
from wechat_bridge.outbound import (
    QUOTA_EXHAUSTED_REPLY,
    VIDEO_RECEIVED_ACK,
    brief_reply,
    format_group_reply_text,
)
from wechat_bridge.quota import QuotaService, normalize_user_key
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_export import VideoAlreadyExportedError, export_video
from wechat_bridge.visual_chat import (
    EMPTY_CHAT_LIST_PREVIEW_DIGEST,
    SAVE_VIDEO_LABELS,
    ChatBubble,
    ChatListRow,
    MediaRegion,
    OcrBox,
    VideoBubbleAmbiguityError,
    VideoDownloadingError,
    chat_list_ocr_bounds,
    chat_list_preview_digest,
    chat_list_row_has_unread,
    chat_list_row_visual_digest,
    find_ocr_label_in_word_lines,
    header_matches_chat_name,
    is_duration_badge,
    is_garbled_ocr_text,
    is_outgoing_video_bounds,
    match_inbound_video_bubble,
    ocr_image_tsv,
    parse_tesseract_tsv,
    parse_tesseract_word_lines,
    parse_visual_chat_bubbles,
    png_image_size,
    png_rgb_pixels,
    verify_chat_header,
    video_duration_seconds_from_text,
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
SENDER_INHERIT_MAX_GAP = 64
UNKNOWN_SENDER = "unknown"
NON_VIDEO_MEDIA_TYPES = frozenset({"image", "voice", "sticker", "file", "link"})
CHAT_LIST_ROW_CLUSTER_GAP = 40
CHAT_LIST_TITLE_PITCH = 70
CHAT_LIST_ROW_PAD = 28
DIRECT_CHAT_TAP_WAIT_SECONDS = 0.7
DEFAULT_FULL_SCAN_INTERVAL_SECONDS = 300
WECHAT_PACKAGE = "com.tencent.mm"
WECHAT_LAUNCHER_ACTIVITY = ".ui.LauncherUI"
WECHAT_LAUNCHER_COMPONENT = "com.tencent.mm/.ui.LauncherUI"
LAUNCHER_UI_RECOVERY_SLEEP_SECONDS = 0.6
ADB_CURRENT_ACTIVITY_TIMEOUT_SECONDS = 5
ADB_LAUNCHER_RECOVERY_TIMEOUT_SECONDS = 8
_WECHAT_COMPONENT_PATTERN = re.compile(r"(com\.tencent\.mm)/([A-Za-z0-9._$]+)")
_CURRENT_FOCUS_LINE_PATTERN = re.compile(r"mCurrentFocus")
_RESUMED_ACTIVITY_LINE_PATTERN = re.compile(r"(?:mResumedActivity|topResumedActivity)")
_FOCUSED_APP_LINE_PATTERN = re.compile(r"mFocusedApp")


MAX_VIDEO_EXPORT_TIMEOUT_SECONDS = 120.0
DUPLICATE_VIDEO_EXPORT_PROBE_TIMEOUT_SECONDS = 15.0
LARGE_VIDEO_DURATION_BASELINE_SECONDS = 30
LARGE_VIDEO_TIMEOUT_SECONDS_PER_DURATION_SECOND = 0.25


def resolve_video_export_timeout_seconds(
    configured_timeout: float,
    duration_seconds: int | None = None,
) -> float:
    """Resolve video export timeout without the legacy 20s hard cap, bounded safely."""
    base = max(float(configured_timeout), 0.01)
    extra = 0.0
    if duration_seconds is not None and duration_seconds > LARGE_VIDEO_DURATION_BASELINE_SECONDS:
        extra = (
            duration_seconds - LARGE_VIDEO_DURATION_BASELINE_SECONDS
        ) * LARGE_VIDEO_TIMEOUT_SECONDS_PER_DURATION_SECOND
    return min(base + extra, MAX_VIDEO_EXPORT_TIMEOUT_SECONDS)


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
    duration_seconds: int | None = None
    downloading: bool = False


class ChatSurface(Protocol):
    def collect(
        self,
        allowlisted_chats: tuple[str, ...],
        self_display_names: tuple[str, ...],
        group_prefixes: tuple[str, ...] = (),
    ) -> list[IncomingMessage]: ...

    def save_latest_video(self, chat_name: str) -> None: ...

    def save_target_video(
        self,
        chat_name: str,
        *,
        sender: str = "",
        is_group: bool = False,
        left: int = 0,
        top: int = 0,
        right: int = 0,
        bottom: int = 0,
        duration_seconds: int | None = None,
    ) -> None: ...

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
            allow_all_private_chats=bool(getattr(self, "allow_all_private_chats", False)),
        ):
            messages.append(_from_notification(item, fallback_received_at))
        return messages

    def save_latest_video(self, chat_name: str) -> None:
        raise AdbError(f"notification surface cannot save video for {chat_name}")

    def save_target_video(
        self,
        chat_name: str,
        *,
        sender: str = "",
        is_group: bool = False,
        left: int = 0,
        top: int = 0,
        right: int = 0,
        bottom: int = 0,
        duration_seconds: int | None = None,
    ) -> None:
        _ = (sender, is_group, left, top, right, bottom, duration_seconds)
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

    _group_prefixes: tuple[str, ...] = ()

    def __init__(
        self,
        appium_url: str,
        device_name: str,
        *,
        ledger: BridgeLedger | None = None,
        allowlisted_chats: tuple[str, ...] = (),
        clock: Callable[[], datetime] | None = None,
        full_scan_interval_seconds: int = DEFAULT_FULL_SCAN_INTERVAL_SECONDS,
        allow_all_private_chats: bool = False,
        group_prefixes: tuple[str, ...] = (),
    ):
        from wechat_sender.appium_text_sender import TextWeChatOperator

        self.operator = TextWeChatOperator(appium_url, device_name)
        self.device_name = device_name
        self.ledger = ledger
        self.allowlisted_chats = allowlisted_chats
        self.clock = clock or (lambda: datetime.now(UTC))
        self.full_scan_interval_seconds = full_scan_interval_seconds
        self.allow_all_private_chats = allow_all_private_chats
        self._group_prefixes = group_prefixes
        self._excluded_dynamic_chats: set[str] = set()
        self._chat_list_rows: list[ChatListRow] = []
        self._chat_list_screen_size = (1080, 2340)
        self._preview_digests: dict[str, str] = {}
        self._last_scanned_at: dict[str, datetime] = {}
        self._notified_chats: set[str] = set()
        self._verified_chat_png = b""
        self._open_via = "search"
        self._chat_list_dirty = True
        self._chat_list_scanned = False
        self._chat_list_readable = False

    def collect(
        self,
        allowlisted_chats: tuple[str, ...],
        self_display_names: tuple[str, ...],
        group_prefixes: tuple[str, ...] = (),
    ) -> list[IncomingMessage]:
        messages: list[IncomingMessage] = []
        received_at = utc_now()
        self._ensure_wechat_foreground()
        chats = merge_notified_target_chats(
            self.target_chats(allowlisted_chats, group_prefixes),
            list(getattr(self, "_notified_chats", ())),
            allowlisted_chats,
            group_prefixes,
            bool(getattr(self, "allow_all_private_chats", False)),
        )
        for chat_name in chats:
            messages.extend(
                self.collect_chat(
                    chat_name,
                    allowlisted_chats,
                    self_display_names,
                    group_prefixes,
                    received_at=received_at,
                )
            )
        return messages

    def target_chats(
        self,
        allowlisted_chats: tuple[str, ...],
        group_prefixes: tuple[str, ...] = (),
    ) -> list[str]:
        return self._target_chats(allowlisted_chats, group_prefixes)

    def collect_chat(
        self,
        chat_name: str,
        allowlisted_chats: tuple[str, ...],
        self_display_names: tuple[str, ...],
        group_prefixes: tuple[str, ...] = (),
        *,
        received_at: str | None = None,
    ) -> list[IncomingMessage]:
        self._remember_group_prefixes(group_prefixes)
        chat_name = self._correct_chat_name(chat_name)
        self._canonicalize_cached_chat_list()
        if self._should_skip_backed_off_chat(chat_name, allowlisted_chats):
            LOGGER.info("skipping backed-off chat=%s reason=open_failure_backoff", chat_name)
            return []
        self._ensure_fresh_chat_list()
        dynamic = self._is_dynamic_private_chat(chat_name, allowlisted_chats, group_prefixes)
        if dynamic and self._dynamic_chat_excluded(chat_name):
            LOGGER.info("skipping chat=%s reason=excluded_dynamic_chat", chat_name)
            return []
        should_open, skip_reason = self._chat_open_decision(chat_name, dynamic_private=dynamic)
        if not should_open:
            if dynamic and skip_reason == "dynamic_baseline_seeded":
                self._seed_dynamic_chat_baseline(chat_name)
            if skip_reason == "chat_list_unchanged":
                LOGGER.info("skipping unchanged chat=%s reason=chat_list_unchanged", chat_name)
            else:
                LOGGER.info("skipping chat=%s reason=%s", chat_name, skip_reason)
            return []
        started = time.monotonic()
        open_ms = 0
        ocr_ms = 0
        via = "search"
        try:
            open_started = time.monotonic()
            opened = self.open_chat(chat_name)
            open_ms = int((time.monotonic() - open_started) * 1000)
            via = getattr(self, "_open_via", "search")
            if not opened:
                LOGGER.warning("chat was not opened chat=%s", chat_name)
                self._record_chat_open_failure(chat_name, allowlisted_chats, "open_failed")
                self._return_to_chats()
                return []
            self._record_chat_open_success(chat_name)
            if dynamic and self._opened_dynamic_chat_is_excluded(chat_name):
                self._remember_dynamic_chat_exclusion(chat_name)
                self._return_to_chats()
                return []
            ocr_started = time.monotonic()
            messages = self._read_open_chat(
                chat_name,
                self_display_names,
                received_at or utc_now(),
                allowlisted_chats,
                group_prefixes,
            )
            ocr_ms = int((time.monotonic() - ocr_started) * 1000)
            self._remember_chat_scan(chat_name)
            self._return_to_chats()
            return messages
        except Exception as exc:
            LOGGER.warning("chat sweep failed chat=%s error=%s", chat_name, type(exc).__name__)
            self._record_chat_open_failure(chat_name, allowlisted_chats, type(exc).__name__)
            self._return_to_chats()
            return []
        finally:
            total_ms = int((time.monotonic() - started) * 1000)
            LOGGER.info(
                "chat_read_ms chat=%s open_ms=%s ocr_ms=%s total_ms=%s via=%s",
                chat_name,
                open_ms,
                ocr_ms,
                total_ms,
                via,
            )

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

    def _driver_current_activity(self) -> str | None:
        driver = getattr(getattr(self, "operator", None), "driver", None)
        if driver is None:
            return None
        try:
            raw = driver.current_activity
        except Exception:
            return None
        value = str(raw or "").strip()
        return value or None

    def _adb_current_activity(self) -> str | None:
        serial = str(getattr(self, "device_name", "") or "").strip()
        if not serial:
            return None
        try:
            dump = adb_ok(
                serial,
                "shell",
                "dumpsys",
                "window",
                timeout=ADB_CURRENT_ACTIVITY_TIMEOUT_SECONDS,
            )
        except Exception:
            return None
        parsed = parse_wechat_activity_from_adb_dump(dump)
        return parsed or None

    def _current_wechat_activity(self) -> str | None:
        driver_activity = self._driver_current_activity()
        if driver_activity:
            return driver_activity
        return self._adb_current_activity()

    def _invalidate_chat_list_cache(self) -> None:
        self._ensure_scan_state()
        self._chat_list_rows = []
        self._chat_list_scanned = False
        self._chat_list_readable = False
        self._chat_list_dirty = True
        self._verified_chat_png = b""

    def _recover_wechat_launcher_ui(self, *, reason: str, observed_activity: str = "") -> None:
        LOGGER.warning(
            "recovering WeChat to LauncherUI reason=%s observed_activity=%s",
            reason,
            observed_activity or "<unknown>",
        )
        serial = str(getattr(self, "device_name", "") or "").strip()
        if serial:
            try:
                adb_ok(
                    serial,
                    "shell",
                    "am",
                    "start",
                    "-n",
                    WECHAT_LAUNCHER_COMPONENT,
                    "--activity-clear-top",
                    "--activity-single-top",
                    timeout=ADB_LAUNCHER_RECOVERY_TIMEOUT_SECONDS,
                )
                time.sleep(LAUNCHER_UI_RECOVERY_SLEEP_SECONDS)
            except Exception as exc:
                LOGGER.warning(
                    "WeChat LauncherUI ADB recovery failed error=%s",
                    type(exc).__name__,
                )
        self._invalidate_chat_list_cache()

    def _ensure_wechat_launcher_ui(
        self,
        *,
        reason: str,
        recover_if_unknown: bool = False,
    ) -> bool:
        activity = self._current_wechat_activity()
        if activity and is_wechat_launcher_activity(activity):
            return True
        if activity or recover_if_unknown:
            self._recover_wechat_launcher_ui(
                reason=reason,
                observed_activity=activity or "",
            )
        return False

    def _return_to_chats(self) -> None:
        failed = False
        try:
            self.operator.return_to_chats()
        except Exception:
            LOGGER.info("return to chat list skipped")
            failed = True
        self._ensure_scan_state()
        self._ensure_wechat_launcher_ui(
            reason="return_to_chats_failed" if failed else "not_launcher_ui_after_return",
            recover_if_unknown=failed,
        )
        self._chat_list_dirty = True

    def note_tick_notifications(self, chat_names: Sequence[str]) -> None:
        self._ensure_scan_state()
        self._tick_notification_names = tuple(str(name) for name in chat_names if str(name).strip())
        self._notified_chats = {self._chat_key(name) for name in self._tick_notification_names}

    def open_chat(self, chat_name: str) -> bool:
        """Bring WeChat forward and open chat_name using a visible row tap or Search."""
        self._ensure_scan_state()
        self._ensure_wechat_foreground()
        self._open_via = "search"
        self._verified_chat_png = b""
        try:
            if self.operator.is_target_chat_open(chat_name) and self._header_matches(chat_name):
                self._open_via = "already_open"
                return True
        except Exception:
            LOGGER.info("target chat open probe skipped chat=%s", chat_name)
        self._ensure_fresh_chat_list()
        row = self._visible_chat_row(chat_name)
        if row is not None:
            if self._open_chat_by_row_tap(chat_name, row):
                self._open_via = "direct_tap"
                return True
            LOGGER.info("direct chat-list tap missed chat=%s; falling back to search", chat_name)
            self._return_to_chats()
        try:
            if not self.operator.is_at_main_page():
                self._return_to_chats()
            opened = self.operator.is_contact_in_recent_chats(chat_name)
            if not opened:
                self.operator._search_and_open_chat(chat_name)
        except Exception as exc:
            LOGGER.warning(
                "chat navigation failed chat=%s error=%s",
                chat_name,
                type(exc).__name__,
            )
            self._return_to_chats()
            return False
        self._open_via = "search"
        if self._header_matches(chat_name):
            return True
        LOGGER.warning("opened chat failed header verification chat=%s", chat_name)
        self._return_to_chats()
        return False

    def _open_chat_by_row_tap(self, chat_name: str, row: ChatListRow) -> bool:
        driver = getattr(self.operator, "driver", None)
        if driver is None:
            return False
        width = int(getattr(self, "_chat_list_screen_size", (1080, 2340))[0] or 1080)
        try:
            size = driver.get_window_size()
            width = int(size.get("width") or width)
        except Exception:
            pass
        tap = row.tap_point(width)
        try:
            driver.tap([tap])
            time.sleep(DIRECT_CHAT_TAP_WAIT_SECONDS)
        except Exception as exc:
            LOGGER.info(
                "direct chat-list tap failed chat=%s error=%s",
                chat_name,
                type(exc).__name__,
            )
            return False
        return self._header_matches(chat_name)

    def _should_skip_backed_off_chat(
        self, chat_name: str, allowlisted_chats: tuple[str, ...]
    ) -> bool:
        ledger = getattr(self, "ledger", None)
        if ledger is None:
            return False
        if chat_is_allowlisted(chat_name, allowlisted_chats, ()):
            return False
        clock = getattr(self, "clock", None)
        now = clock() if callable(clock) else None
        return not ledger.chat_open_allowed(chat_name.strip(), now=now)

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
        retry_at = self.ledger.record_chat_open_failure(
            chat_name.strip(),
            reason=reason,
            now=self.clock(),
        )
        LOGGER.info(
            "chat open backing off chat=%s reason=%s next_attempt_at=%s",
            chat_name,
            reason,
            retry_at,
        )

    def _record_chat_open_success(self, chat_name: str) -> None:
        if self.ledger is None:
            return
        self.ledger.record_chat_open_success(chat_name.strip())

    def _header_matches(self, chat_name: str) -> bool:
        png = self._screenshot_png()
        if not png:
            self._verified_chat_png = b""
            LOGGER.warning("chat header screenshot missing chat=%s", chat_name)
            return False
        matched, observed = verify_chat_header(png, chat_name)
        if matched:
            self._verified_chat_png = png
            return True
        self._verified_chat_png = b""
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
        self._remember_group_prefixes(group_prefixes)
        targets: list[str] = []
        seen: set[str] = set()
        for name in allowlisted_chats:
            canonical = canonical_chat_name(name)
            key = canonical.casefold()
            if canonical and key not in seen:
                seen.add(key)
                targets.append(canonical)
        allow_all = bool(getattr(self, "allow_all_private_chats", False))
        self._include_private_rows = allow_all
        recent_names = self._recent_chat_names(group_prefixes)
        if not group_prefixes and not allow_all:
            return targets
        self._canonicalize_cached_chat_list()
        for name in recent_names:
            name = self._correct_chat_name(name)
            canonical = canonical_chat_name(name)
            key = canonical.casefold()
            dynamic = allow_all and is_dynamic_private_chat_candidate(
                name, allowlisted_chats, group_prefixes
            )
            if dynamic and self._dynamic_chat_excluded(canonical):
                continue
            if (
                canonical
                and key not in seen
                and (
                    (
                        group_prefixes
                        and chat_is_allowlisted(name, allowlisted_chats, group_prefixes)
                    )
                    or dynamic
                )
            ):
                if self._should_skip_backed_off_chat(canonical, allowlisted_chats):
                    LOGGER.info(
                        "skipping backed-off chat=%s reason=open_failure_backoff",
                        canonical,
                    )
                    seen.add(key)
                    continue
                seen.add(key)
                targets.append(canonical)
        return targets

    def _recent_chat_names(self, group_prefixes: tuple[str, ...] = ()) -> list[str]:
        self._ensure_wechat_foreground()
        self._return_to_chats()
        # WeChat 8.0.80 often returns an empty or very slow accessibility tree.
        return self._ocr_recent_group_chat_names(group_prefixes)

    def _ocr_recent_group_chat_names(self, group_prefixes: tuple[str, ...]) -> list[str]:
        include_private = bool(getattr(self, "_include_private_rows", False))
        rows = self._scan_chat_list()
        names = [
            row.chat_name
            for row in rows
            if (group_prefixes and matches_group_prefix(row.chat_name, group_prefixes))
            or include_private
        ]
        if names:
            LOGGER.info("chat-list OCR discovered prefix groups count=%s", len(names))
        return names

    def _ensure_fresh_chat_list(self) -> None:
        self._ensure_scan_state()
        self._ensure_wechat_launcher_ui(reason="chat_list_scan_not_launcher_ui")
        if self._chat_list_scanned and not self._chat_list_dirty:
            return
        self._ensure_wechat_foreground()
        self._return_to_chats()
        self._scan_chat_list()

    def _scan_chat_list(self) -> list[ChatListRow]:
        self._ensure_scan_state()
        self._ensure_wechat_launcher_ui(reason="chat_list_scan_not_launcher_ui")
        started = time.monotonic()
        png = self._screenshot_png()
        rows: list[ChatListRow] = []
        readable = False
        if png:
            size = png_image_size(png)
            if size is not None:
                width, height = size
                self._chat_list_screen_size = (width, height)
                tsv, bounds, _size = ocr_image_tsv(
                    png,
                    crop_chat_viewport=False,
                    crop_bounds=chat_list_ocr_bounds(width, height),
                    suppress_chat_list_icons=True,
                )
                lines = (
                    parse_tesseract_tsv(tsv, origin_x=bounds[0], origin_y=bounds[1])
                    if tsv.strip()
                    else []
                )
                rows = parse_chat_list_rows(lines, png=png, screen_size=(width, height))
                readable = bool(rows)
        self._chat_list_rows = rows
        self._canonicalize_cached_chat_list()
        rows = self._chat_list_rows
        self._chat_list_scanned = True
        self._chat_list_readable = readable
        self._chat_list_dirty = False
        LOGGER.info(
            "chat_list_scan_ms duration_ms=%s readable=%s rows=%s",
            int((time.monotonic() - started) * 1000),
            readable,
            len(rows),
        )
        return rows

    def _read_open_chat(
        self,
        chat_name: str,
        self_display_names: tuple[str, ...],
        received_at: str,
        allowlisted_chats: tuple[str, ...],
        group_prefixes: tuple[str, ...],
    ) -> list[IncomingMessage]:
        cached_png = getattr(self, "_verified_chat_png", b"") or b""
        png = cached_png or self._screenshot_png()
        if not png:
            LOGGER.warning("chat screenshot missing; refusing unverified read chat=%s", chat_name)
            return []
        observed = chat_name
        if not cached_png:
            matched, observed = verify_chat_header(png, chat_name)
            if not matched:
                LOGGER.warning(
                    "chat header mismatch requested=%s observed=%s; returning no messages",
                    chat_name,
                    observed or "<empty>",
                )
                return []
        title = observed or chat_name
        is_group = chat_is_group(
            chat_name,
            group_prefixes=group_prefixes,
            title=title,
            allowlisted_chats=allowlisted_chats,
        )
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
        tap = self._latest_video_tap(size)
        self._save_opened_video(chat_name, tap)

    def save_target_video(
        self,
        chat_name: str,
        *,
        sender: str = "",
        is_group: bool = False,
        left: int = 0,
        top: int = 0,
        right: int = 0,
        bottom: int = 0,
        duration_seconds: int | None = None,
    ) -> None:
        if not self.open_chat(chat_name):
            raise RuntimeError(f"chat header was not verified for {chat_name}")
        size = self.operator.driver.get_window_size()
        tap = self._target_video_tap(
            size,
            chat_name=chat_name,
            sender=sender,
            is_group=is_group,
            left=left,
            top=top,
            right=right,
            bottom=bottom,
            duration_seconds=duration_seconds,
        )
        self._save_opened_video(chat_name, tap)

    def _latest_video_tap(self, size: dict[str, int]) -> tuple[int, int]:
        return self._target_video_tap(size, chat_name="", sender="", is_group=False)

    def _target_video_tap(
        self,
        size: dict[str, int],
        *,
        chat_name: str,
        sender: str,
        is_group: bool,
        left: int = 0,
        top: int = 0,
        right: int = 0,
        bottom: int = 0,
        duration_seconds: int | None = None,
    ) -> tuple[int, int]:
        png = self._screenshot_png()
        if png:
            bubbles, parsed_size = parse_visual_chat_bubbles(
                png,
                enable_bubble_fallback=False,
            )
            messages = visual_bubbles_to_messages(
                bubbles,
                chat_name=chat_name or "chat",
                received_at="",
                is_group=is_group,
                screen_width=parsed_size[0],
            )
            attributed = {
                (item.left, item.top, item.right, item.bottom): item.sender
                for item in messages
                if item.message_type == "video"
            }
            try:
                video = match_inbound_video_bubble(
                    bubbles,
                    screen_width=parsed_size[0],
                    sender=sender,
                    is_group=is_group,
                    left=left,
                    top=top,
                    right=right,
                    bottom=bottom,
                    duration_seconds=duration_seconds,
                    attributed_senders=attributed,
                )
                if video.is_downloading:
                    raise VideoDownloadingError("inbound video is still downloading")
                return video.tap_point
            except VideoBubbleAmbiguityError:
                has_target = bool(sender or left or top or right or bottom or duration_seconds)
                if has_target or is_group:
                    raise
        LOGGER.warning("left-side video bubble was not detected; using visual fallback tap")
        return (int(size["width"] * 0.32), int(size["height"] * 0.62))

    def _save_opened_video(self, chat_name: str, tap: tuple[int, int]) -> None:
        driver = self.operator.driver
        size = driver.get_window_size()
        width = int(size["width"])
        height = int(size["height"])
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

    def _ensure_scan_state(self) -> None:
        if not hasattr(self, "_chat_list_rows"):
            self._chat_list_rows = []
        if not hasattr(self, "_chat_list_screen_size"):
            self._chat_list_screen_size = (1080, 2340)
        if not hasattr(self, "_preview_digests"):
            self._preview_digests = {}
        if not hasattr(self, "_last_scanned_at"):
            self._last_scanned_at = {}
        if not hasattr(self, "_notified_chats"):
            self._notified_chats = set()
        if not hasattr(self, "_verified_chat_png"):
            self._verified_chat_png = b""
        if not hasattr(self, "_open_via"):
            self._open_via = "search"
        if not hasattr(self, "full_scan_interval_seconds"):
            self.full_scan_interval_seconds = DEFAULT_FULL_SCAN_INTERVAL_SECONDS
        if not hasattr(self, "_chat_list_dirty"):
            self._chat_list_dirty = True
        if not hasattr(self, "_chat_list_scanned"):
            self._chat_list_scanned = False
        if not hasattr(self, "_chat_list_readable"):
            self._chat_list_readable = False

    def _remember_group_prefixes(self, group_prefixes: tuple[str, ...]) -> None:
        self._group_prefixes = group_prefixes
        notifications = getattr(self, "_tick_notification_names", None)
        if notifications is not None:
            self._notified_chats = {self._chat_key(name) for name in notifications}

    def _correct_chat_name(self, chat_name: str) -> str:
        return correct_chat_group_prefix(
            chat_name,
            self._group_prefixes,
            getattr(self, "allowlisted_chats", ()),
        )

    def _canonicalize_cached_chat_list(self) -> None:
        if not self._group_prefixes:
            return
        rows = getattr(self, "_chat_list_rows", None)
        if not rows:
            return
        corrected: list[ChatListRow] = []
        changed = False
        for row in rows:
            name = self._correct_chat_name(row.chat_name)
            if name != row.chat_name:
                row = replace(row, chat_name=name)
                changed = True
            corrected.append(row)
        if changed:
            self._chat_list_rows = corrected

    def _visible_chat_row(self, chat_name: str) -> ChatListRow | None:
        self._ensure_scan_state()
        exact = canonical_chat_name(chat_name).casefold()
        key = self._chat_key(chat_name)
        for row in self._chat_list_rows:
            if canonical_chat_name(row.chat_name).casefold() == exact:
                return row
        fallback = [row for row in self._chat_list_rows if self._chat_key(row.chat_name) == key]
        if len(fallback) == 1:
            return fallback[0]
        return None

    def _chat_key(self, chat_name: str) -> str:
        return canonical_chat_name(self._correct_chat_name(chat_name)).casefold()

    def _chat_has_pending_video(self, chat_name: str) -> bool:
        ledger = getattr(self, "ledger", None)
        checker = getattr(ledger, "chat_has_pending_video", None)
        if not callable(checker):
            return False
        return bool(checker(chat_name))

    def _is_dynamic_private_chat(
        self,
        chat_name: str,
        allowlisted_chats: tuple[str, ...],
        group_prefixes: tuple[str, ...],
    ) -> bool:
        if not bool(getattr(self, "allow_all_private_chats", False)):
            return False
        return is_dynamic_private_chat_candidate(chat_name, allowlisted_chats, group_prefixes)

    def _dynamic_chat_excluded(self, chat_name: str) -> bool:
        key = self._chat_key(chat_name)
        if key in getattr(self, "_excluded_dynamic_chats", set()):
            return True
        previous_digest, _last = self._load_chat_scan_state(chat_name)
        return bool(previous_digest and previous_digest.startswith(EXCLUDED_CHAT_DIGEST_PREFIX))

    def _opened_dynamic_chat_is_excluded(self, chat_name: str) -> bool:
        """Post-open guard for dynamically discovered chats.

        Group chats often show the member count only in the opened header, and official
        accounts open pages that are not ordinary chats.
        """
        png = getattr(self, "_verified_chat_png", b"") or b""
        if not png:
            LOGGER.info("dynamic chat header unavailable chat=%s; not recording", chat_name)
            return True
        _matched, observed = verify_chat_header(png, chat_name)
        header = (observed or "").strip()
        if title_has_member_count(header) or title_has_member_count(chat_name):
            LOGGER.info(
                "dynamic chat excluded chat=%s reason=group_header header=%s",
                chat_name,
                header or "<empty>",
            )
            return True
        if header and is_system_chat_name(header):
            LOGGER.info(
                "dynamic chat excluded chat=%s reason=system_header header=%s",
                chat_name,
                header,
            )
            return True
        return False

    def _remember_dynamic_chat_exclusion(self, chat_name: str) -> None:
        self._ensure_scan_state()
        if not hasattr(self, "_excluded_dynamic_chats"):
            self._excluded_dynamic_chats = set()
        key = self._chat_key(chat_name)
        self._excluded_dynamic_chats.add(key)
        clock = getattr(self, "clock", None)
        now = clock() if callable(clock) else datetime.now(UTC)
        ledger = getattr(self, "ledger", None)
        recorder = getattr(ledger, "record_chat_list_scan", None)
        if callable(recorder):
            recorder(
                chat_name,
                preview_digest=f"{EXCLUDED_CHAT_DIGEST_PREFIX}dynamic",
                last_scanned_at=now,
            )

    def _seed_dynamic_chat_baseline(self, chat_name: str) -> None:
        row = self._visible_chat_row(chat_name)
        if row is None:
            return
        digest = (row.preview_digest or "").strip()
        if not digest or digest == EMPTY_CHAT_LIST_PREVIEW_DIGEST:
            return
        self._ensure_scan_state()
        key = self._chat_key(chat_name)
        clock = getattr(self, "clock", None)
        now = clock() if callable(clock) else datetime.now(UTC)
        self._preview_digests[key] = digest
        self._last_scanned_at[key] = now
        ledger = getattr(self, "ledger", None)
        recorder = getattr(ledger, "record_chat_list_scan", None)
        if callable(recorder):
            recorder(chat_name, preview_digest=digest, last_scanned_at=now)
        LOGGER.info("seeded dynamic private chat baseline chat=%s", chat_name)

    def _chat_open_decision(
        self, chat_name: str, *, dynamic_private: bool = False
    ) -> tuple[bool, str]:
        self._ensure_scan_state()
        interval = int(
            getattr(self, "full_scan_interval_seconds", DEFAULT_FULL_SCAN_INTERVAL_SECONDS)
        )
        key = self._chat_key(chat_name)
        notified = key in self._notified_chats
        pending = self._chat_has_pending_video(chat_name)
        if self._chat_list_scanned and not self._chat_list_readable:
            return True, "chat_list_unreadable"
        row = self._visible_chat_row(chat_name)
        previous_digest, last_scanned = self._load_chat_scan_state(chat_name)
        clock = getattr(self, "clock", None)
        now = clock() if callable(clock) else datetime.now(UTC)
        if dynamic_private:
            return dynamic_private_chat_should_open(
                visible_row=row,
                previous_digest=previous_digest,
                has_notification=notified,
                has_pending_video=pending,
            )
        return chat_should_open(
            visible_row=row,
            previous_digest=previous_digest,
            last_scanned_at=last_scanned,
            now=now,
            full_scan_interval_seconds=interval,
            has_notification=notified,
            has_pending_video=pending,
        )

    def _load_chat_scan_state(self, chat_name: str) -> tuple[str | None, datetime | None]:
        self._ensure_scan_state()
        key = self._chat_key(chat_name)
        ledger = getattr(self, "ledger", None)
        getter = getattr(ledger, "get_chat_list_scan_state", None)
        if callable(getter):
            stored = getter(chat_name)
            if stored:
                digest = str(stored.get("preview_digest") or "") or None
                scanned = parse_received_at(str(stored.get("last_scanned_at") or ""))
                return digest, scanned
        return self._preview_digests.get(key), self._last_scanned_at.get(key)

    def _remember_chat_scan(self, chat_name: str) -> None:
        self._ensure_scan_state()
        key = self._chat_key(chat_name)
        row = self._visible_chat_row(chat_name)
        previous_digest, _last_scanned = self._load_chat_scan_state(chat_name)
        digest = row.preview_digest if row is not None else (previous_digest or "")
        clock = getattr(self, "clock", None)
        scanned_at = clock() if callable(clock) else datetime.now(UTC)
        self._preview_digests[key] = digest
        self._last_scanned_at[key] = scanned_at
        ledger = getattr(self, "ledger", None)
        recorder = getattr(ledger, "record_chat_list_scan", None)
        if callable(recorder):
            recorder(chat_name, preview_digest=digest, last_scanned_at=scanned_at)


def normalize_wechat_activity(activity: str) -> str:
    value = str(activity or "").strip()
    if not value:
        return ""
    if "/" in value:
        package, _, remainder = value.partition("/")
        package = package.strip()
        remainder = remainder.strip()
        if package and package != WECHAT_PACKAGE:
            return value
        value = remainder
    if value.startswith(f"{WECHAT_PACKAGE}."):
        value = value[len(WECHAT_PACKAGE) :]
    elif value == WECHAT_PACKAGE:
        return ""
    if value.startswith("ui."):
        value = f".{value}"
    return value


def is_wechat_launcher_activity(activity: str | None) -> bool:
    return normalize_wechat_activity(activity or "") == WECHAT_LAUNCHER_ACTIVITY


def parse_wechat_activity_from_adb_dump(dump: str) -> str:
    current_focus: list[str] = []
    resumed: list[str] = []
    focused_app: list[str] = []
    fallback: list[str] = []
    for line in str(dump or "").splitlines():
        match = _WECHAT_COMPONENT_PATTERN.search(line)
        if match is None:
            continue
        component = f"{match.group(1)}/{match.group(2)}"
        if _CURRENT_FOCUS_LINE_PATTERN.search(line):
            current_focus.append(component)
        elif _RESUMED_ACTIVITY_LINE_PATTERN.search(line):
            resumed.append(component)
        elif _FOCUSED_APP_LINE_PATTERN.search(line):
            focused_app.append(component)
        else:
            fallback.append(component)
    for candidates in (current_focus, resumed, focused_app, fallback):
        if candidates:
            return candidates[0]
    return ""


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
        key = canonical.casefold()
        if canonical and key not in seen:
            seen.add(key)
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


def parse_chat_list_rows(
    lines: Sequence[OcrBox],
    *,
    png: bytes | None = None,
    screen_size: tuple[int, int] = (1080, 2340),
) -> list[ChatListRow]:
    width, height = screen_size
    usable = sorted(lines, key=lambda item: (item.top, item.left))
    clusters: list[list[OcrBox]] = []
    for line in usable:
        raw = line.text.strip()
        if not raw or raw in CHAT_LIST_SKIP_TEXTS:
            continue
        if clusters:
            cluster_top = min(item.top for item in clusters[-1])
            cluster_bottom = max(item.bottom for item in clusters[-1])
            close = line.top - cluster_bottom <= CHAT_LIST_ROW_CLUSTER_GAP
            same_row = line.top - cluster_top < CHAT_LIST_TITLE_PITCH
            if close or same_row:
                clusters[-1].append(line)
                continue
        clusters.append([line])

    pixel_sample = png_rgb_pixels(png) if png else None
    rows: list[ChatListRow] = []
    seen: set[str] = set()
    for index, cluster in enumerate(clusters):
        title = ""
        preview_parts: list[str] = []
        timestamp = ""
        unread_ocr = False
        for line in cluster:
            raw = line.text.strip()
            if CHAT_LIST_UNREAD_PATTERN.fullmatch(raw) or (
                raw.startswith("[") and raw.endswith("条]")
            ):
                unread_ocr = True
                continue
            if CHAT_LIST_TIME_PATTERN.fullmatch(raw):
                timestamp = raw
                continue
            cleaned = _clean_chat_list_title(raw)
            if (
                not cleaned
                or _chat_list_line_is_noise(raw)
                or _chat_list_line_is_noise(cleaned)
                or is_garbled_ocr_text(cleaned)
                or len(cleaned) > 64
            ):
                if raw and not _chat_list_line_is_noise(raw):
                    preview_parts.append(raw)
                continue
            if not title:
                title = cleaned
                trailing_time = CHAT_LIST_TRAILING_TIME_PATTERN.search(raw)
                if trailing_time and not timestamp:
                    timestamp = trailing_time.group(0).strip()
                continue
            preview_parts.append(cleaned)
        if not title:
            continue
        key = canonical_chat_name(title).casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        cluster_top = min(item.top for item in cluster)
        cluster_bottom = max(item.bottom for item in cluster)
        previous_bottom = (
            max(item.bottom for item in clusters[index - 1])
            if index > 0
            else max(cluster_top - 160, 0)
        )
        next_top = (
            min(item.top for item in clusters[index + 1])
            if index + 1 < len(clusters)
            else min(cluster_bottom + 160, height)
        )
        top = max((previous_bottom + cluster_top) // 2, 0)
        bottom = min((cluster_bottom + next_top) // 2, height)
        if bottom <= top:
            top = max(cluster_top - CHAT_LIST_ROW_PAD, 0)
            bottom = min(cluster_bottom + CHAT_LIST_ROW_PAD, height)
        preview_text = " ".join(preview_parts).strip()
        digest = chat_list_preview_digest(preview_text, timestamp)
        has_unread = unread_ocr
        if pixel_sample is not None:
            pixels, pixel_width, pixel_height = pixel_sample
            if not digest:
                digest = chat_list_row_visual_digest(
                    pixels,
                    width=pixel_width,
                    height=pixel_height,
                    row_bounds=(0, top, width, bottom),
                    title_top=cluster_top,
                )
            has_unread = has_unread or chat_list_row_has_unread(
                pixels,
                width=pixel_width,
                height=pixel_height,
                row_bounds=(0, top, width, bottom),
            )
        rows.append(
            ChatListRow(
                chat_name=canonical_chat_name(title),
                left=0,
                top=top,
                right=width,
                bottom=bottom,
                has_unread=has_unread,
                preview_digest=digest,
                preview_text=preview_text,
                timestamp_text=timestamp,
            )
        )
    return rows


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
        title = correct_chat_group_prefix(line.text, group_prefixes)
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
            and height <= 68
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
                duration_seconds=video_duration_seconds_from_text(reply_text),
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
                duration_seconds=video_duration_seconds_from_text(reply_text),
                downloading=bubble.is_downloading,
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
        self.notification_surface.allow_all_private_chats = settings.allow_all_private_chats
        self.chat_surface_factory = chat_surface_factory
        self.clock = clock or (lambda: datetime.now(UTC))
        self.quota = quota
        self.reply_enqueue = reply_enqueue

    def persist_messages(self, messages: list[IncomingMessage]) -> list[str]:
        return self._persist(messages)

    def collect_notifications(self) -> list[IncomingMessage]:
        return self.notification_surface.collect(
            self.settings.allowlisted_chats,
            self.settings.self_display_names,
            self.settings.group_prefixes,
        )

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
                        note = getattr(surface, "note_tick_notifications", None)
                        if callable(note):
                            note([item.chat_name for item in messages])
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
        normalized_messages: list[IncomingMessage] = []
        for item in messages:
            corrected = correct_chat_group_prefix(
                item.chat_name,
                self.settings.group_prefixes,
                self.settings.allowlisted_chats,
            )
            normalized_messages.append(
                replace(item, chat_name=corrected) if corrected != item.chat_name else item
            )
        messages = normalized_messages
        skipped = self._scroll_shift_duplicates(messages)
        visual_seen: dict[str, list[IncomingMessage]] = {}
        had_previous_snapshot: dict[str, bool] = {}
        batch_event_ids: set[str] = set()
        for item in messages:
            if _is_visual_message(item) and not item.outgoing:
                visual_seen.setdefault(item.chat_name, []).append(item)
                if item.chat_name not in had_previous_snapshot:
                    had_previous_snapshot[item.chat_name] = bool(
                        self.ledger.get_visual_snapshot(item.chat_name)
                    )
            prepared = self._prepare_inbound(item)
            if prepared is None:
                continue
            if id(item) in skipped or id(prepared) in skipped:
                continue
            base_event_id = build_event_id(
                chat_name=prepared.chat_name,
                sender=prepared.sender,
                message_type=prepared.message_type,
                text=prepared.text,
                received_at=prepared.fingerprint or prepared.received_at,
                fingerprint=prepared.fingerprint,
            )
            event_id = base_event_id
            status = self._initial_status(prepared)
            inbound_payload = {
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
                "bubble_left": prepared.left,
                "bubble_top": prepared.top,
                "bubble_right": prepared.right,
                "bubble_bottom": prepared.bottom,
                "duration_seconds": prepared.duration_seconds,
            }
            outcome, _row = self.ledger.record_inbound(inbound_payload)
            if (
                outcome == "duplicate"
                and _is_visual_message(prepared)
                and had_previous_snapshot.get(prepared.chat_name, False)
                and base_event_id not in batch_event_ids
            ):
                event_id, outcome = self._record_reappeared_visual_inbound(
                    prepared,
                    inbound_payload,
                )
            if outcome == "duplicate":
                LOGGER.info(
                    "dropped inbound chat=%s reason=duplicate type=%s",
                    prepared.chat_name,
                    prepared.message_type,
                )
                continue
            batch_event_ids.add(base_event_id)
            batch_event_ids.add(event_id)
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
            snapshot = [
                {
                    "text": bubble.text,
                    "message_type": bubble.message_type,
                    "sender": bubble.sender,
                    "left": bubble.left,
                    "right": bubble.right,
                    "top": bubble.top,
                    "bottom": bubble.bottom,
                }
                for bubble in bubbles
            ]
            if not snapshot:
                continue
            self.ledger.set_visual_snapshot(chat_name, snapshot)
            self.ledger.append_visual_history(chat_name, snapshot)
        return recorded

    def _record_reappeared_visual_inbound(
        self,
        prepared: IncomingMessage,
        base_payload: dict[str, Any],
    ) -> tuple[str, str]:
        """Disambiguate a genuinely new visual bubble whose coords/text match old history."""
        for attempt in range(1, 33):
            suffix = (
                f"{prepared.received_at}:{prepared.fingerprint}"
                if attempt == 1
                else f"{prepared.received_at}:{prepared.fingerprint}:reappear:{attempt}"
            )
            candidate_id = build_event_id(
                chat_name=prepared.chat_name,
                sender=prepared.sender,
                message_type=prepared.message_type,
                text=prepared.text,
                received_at=suffix,
                fingerprint=prepared.fingerprint,
            )
            outcome, _row = self.ledger.record_inbound({**base_payload, "event_id": candidate_id})
            if outcome != "duplicate":
                return candidate_id, outcome
        return str(base_payload["event_id"]), "duplicate"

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
        if not chat_is_monitored(
            item.chat_name,
            self.settings.allowlisted_chats,
            self.settings.group_prefixes,
            allow_all_private_chats=self.settings.allow_all_private_chats,
        ):
            LOGGER.info(
                "dropped inbound chat=%s reason=not_allowlisted",
                item.chat_name,
            )
            return None
        if (
            self.settings.allow_all_private_chats
            and item.fingerprint.startswith("notification:")
            and is_dynamic_private_chat_candidate(
                item.chat_name,
                self.settings.allowlisted_chats,
                self.settings.group_prefixes,
            )
        ):
            # Notification text cannot prove the chat is not an unnamed group or an
            # official account; the chat is opened and header-checked instead.
            LOGGER.info(
                "deferred inbound chat=%s reason=dynamic_private_notification",
                item.chat_name,
            )
            return None
        if self._dynamic_chat_marked_excluded(item.chat_name):
            LOGGER.info(
                "dropped inbound chat=%s reason=excluded_dynamic_chat",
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

    def _dynamic_chat_marked_excluded(self, chat_name: str) -> bool:
        if not self.settings.allow_all_private_chats:
            return False
        if not is_dynamic_private_chat_candidate(
            chat_name,
            self.settings.allowlisted_chats,
            self.settings.group_prefixes,
        ):
            return False
        getter = getattr(self.ledger, "get_chat_list_scan_state", None)
        if not callable(getter):
            return False
        stored = getter(chat_name)
        if not stored:
            return False
        return str(stored.get("preview_digest") or "").startswith(EXCLUDED_CHAT_DIGEST_PREFIX)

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
        admitted = self._admit_video(row)
        if admitted and item.downloading:
            retry_at = video_download_retry_at(1)
            self.ledger.update_inbound(
                event_id,
                last_error="VideoDownloadingError",
                next_attempt_at=retry_at,
            )
            LOGGER.info(
                "video detected still downloading; deferring initial export event_id=%s next_attempt_at=%s",
                event_id[:12],
                retry_at,
            )

    def _admit_video(self, row: dict) -> bool:
        current = self.ledger.get_inbound(str(row["event_id"])) or row
        if self.quota is None:
            self.ledger.open_video_session(
                chat_name=str(current["chat_name"]),
                sender=str(current["sender"]),
                event_id=str(current["event_id"]),
                ttl_seconds=self.settings.video_session_ttl_seconds,
            )
            self._attach_or_supersede_pre_video_texts(current)
            current = self.ledger.get_inbound(str(current["event_id"])) or current
            self._issue_task_lease(current)
            log_video_pipeline_stage(
                LOGGER,
                "pending_export",
                event_id=str(current["event_id"]),
                chat_name=str(current.get("chat_name") or ""),
                created_at=current.get("created_at"),
            )
            return True
        user_key = normalize_user_key(
            chat_name=str(current["chat_name"]),
            sender=str(current["sender"]),
            is_group=bool(current.get("is_group")),
            event_id=str(current["event_id"]),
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
                is_group=bool(current.get("is_group")),
                sender=str(current.get("sender") or ""),
            )
            LOGGER.info("blocked video after quota exhaustion chat=%s", current.get("chat_name"))
            return False
        self.ledger.open_video_session(
            chat_name=str(current["chat_name"]),
            sender=str(current["sender"]),
            event_id=str(current["event_id"]),
            ttl_seconds=self.settings.video_session_ttl_seconds,
        )
        self._attach_or_supersede_pre_video_texts(current)
        current = self.ledger.get_inbound(str(current["event_id"])) or current
        self._issue_task_lease(current)
        if not result.replayed:
            self._enqueue_notice(
                receiver=str(current["chat_name"]),
                text=VIDEO_RECEIVED_ACK,
                idempotency_key=f"video-ack:{current['event_id']}",
                is_group=bool(current.get("is_group")),
                sender=str(current.get("sender") or ""),
            )
        log_video_pipeline_stage(
            LOGGER,
            "pending_export",
            event_id=str(current["event_id"]),
            chat_name=str(current.get("chat_name") or ""),
            created_at=current.get("created_at"),
        )
        return True

    def _attach_or_supersede_pre_video_texts(self, row: dict) -> None:
        if is_ephemeral_group_identity(
            is_group=bool(row.get("is_group")),
            sender=str(row.get("sender") or ""),
        ):
            LOGGER.info(
                "skipped unknown-sender video pairing chat=%s event_id=%s",
                row.get("chat_name"),
                str(row.get("event_id") or "")[:12],
            )
            return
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
        else:
            backfill_window = max(
                int(self.settings.pre_video_text_backfill_window_seconds),
                int(window),
            )
            backfilled = self.ledger.backfill_recent_delivered_pre_video_text(
                chat_name=str(row["chat_name"]),
                sender=str(row["sender"]),
                video_event_id=str(row["event_id"]),
                video_received_at=str(row.get("received_at") or ""),
                window_seconds=backfill_window,
                is_group=bool(row.get("is_group")),
            )
            if backfilled:
                LOGGER.info(
                    "backfilled pre-video text chat=%s sender=%s chars=%s",
                    row.get("chat_name"),
                    row.get("sender"),
                    len(backfilled),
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
        current = self.ledger.get_inbound(str(row["event_id"])) or row
        instruction = str(current.get("paired_text") or row.get("paired_text") or "").strip()
        self.ledger.issue_task_lease(
            chat_name=str(current["chat_name"]),
            sender=str(current["sender"]),
            event_id=str(current["event_id"]),
            ttl_seconds=self.settings.task_lease_ttl_seconds,
            max_turns=self.settings.task_max_turns,
            state="processing" if instruction else "awaiting_option",
        )
        if instruction:
            self.ledger.promote_task_lease_to_processing(str(current["event_id"]))

    def _enqueue_notice(
        self,
        *,
        receiver: str,
        text: str,
        idempotency_key: str,
        is_group: bool = False,
        sender: str | None = None,
    ) -> None:
        if self.reply_enqueue is None:
            return
        message = format_group_reply_text(
            brief_reply(text),
            is_group=is_group,
            sender=sender,
            chat_name=receiver,
        )
        self.reply_enqueue(
            receiver=receiver,
            messages=[message],
            device_name=self.settings.device_name,
            idempotency_key=idempotency_key,
        )

    def _scroll_shift_duplicates(self, messages: list[IncomingMessage]) -> set[int]:
        skipped: set[int] = set()
        by_chat: dict[str, list[IncomingMessage]] = {}
        for item in messages:
            if not _is_visual_message(item) or item.outgoing:
                continue
            by_chat.setdefault(item.chat_name, []).append(item)
        for chat_name, bubbles in by_chat.items():
            previous = self.ledger.get_visual_snapshot(chat_name)
            history = self.ledger.get_visual_history(chat_name)
            skipped.update(_align_visual_duplicates(bubbles, previous, history))
        return skipped

    def pair_group_videos(self) -> list[str]:
        paired: list[str] = []
        window = self.settings.group_video_pair_window_seconds
        now = self.clock()
        pending_videos = self.ledger.due_inbound(("pending_pair",), limit=50)
        for video in pending_videos:
            if is_ephemeral_group_identity(
                is_group=True,
                sender=str(video.get("sender") or ""),
            ):
                continue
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
        if best is not None:
            return best
        backfill_window = max(
            int(self.settings.pre_video_text_backfill_window_seconds),
            int(window_seconds),
        )
        delivered_candidates = self.ledger.recent_delivered_unpaired_group_mentions(
            chat_name=video["chat_name"],
            sender=video["sender"],
            before_event_id=str(video.get("event_id") or ""),
        )
        for mention in delivered_candidates:
            mention_created = _parse_timestamp(mention.get("created_at") or "") or now
            delta = (video_created - mention_created).total_seconds()
            if delta < 0 or delta > backfill_window:
                continue
            return mention
        return None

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

    def _cleanup_failed_video_context(self, event_id: str, *, reason: str) -> None:
        self.ledger.close_video_session_for_event(event_id)
        task = self.ledger.get_task_lease_by_event(event_id)
        if task is not None and str(task.get("state") or "") in {"awaiting_option", "processing"}:
            self.ledger.expire_task_lease(str(task["task_id"]), reason=reason)

    def _export_video(self, row: dict, surface: ChatSurface) -> None:
        event_id = row["event_id"]
        export_started = time.monotonic()
        LOGGER.info(
            "video export started event_id=%s chat=%s",
            event_id[:12],
            row.get("chat_name"),
        )
        log_video_pipeline_stage(
            LOGGER,
            "export_started",
            event_id=event_id,
            chat_name=str(row.get("chat_name") or ""),
            created_at=row.get("created_at"),
        )
        raw_duration = row.get("duration_seconds")
        duration_seconds = int(raw_duration) if raw_duration not in {None, ""} else None
        timeout_seconds = resolve_video_export_timeout_seconds(
            self.settings.video_export_timeout_seconds,
            duration_seconds=duration_seconds,
        )
        bubble_width = max(int(row.get("bubble_right") or 0) - int(row.get("bubble_left") or 0), 0)
        bubble_height = max(int(row.get("bubble_bottom") or 0) - int(row.get("bubble_top") or 0), 0)
        duplicate = self.ledger.find_recent_exported_video(
            chat_name=str(row.get("chat_name") or ""),
            sender=str(row.get("sender") or ""),
            exclude_event_id=event_id,
            duration_seconds=duration_seconds,
            bubble_width=bubble_width,
            bubble_height=bubble_height,
        )
        duplicate_probe = duplicate is not None
        if duplicate_probe:
            timeout_seconds = min(timeout_seconds, DUPLICATE_VIDEO_EXPORT_PROBE_TIMEOUT_SECONDS)
            LOGGER.info(
                "video export matched recent exported video event_id=%s duplicate_of=%s probe_timeout=%ss",
                event_id[:12],
                str(duplicate["event_id"])[:12],
                timeout_seconds,
            )
        try:
            local_path = export_video(
                device_name=self.settings.device_name,
                media_paths=self.settings.video_media_paths,
                destination_dir=self.settings.media_dir,
                event_id=event_id,
                timeout_seconds=timeout_seconds,
                save_video=lambda: self._save_target_video(surface, row),
                duplicate_probe=duplicate_probe,
            )
        except VideoAlreadyExportedError:
            duplicate_id = str(duplicate["event_id"])[:12] if duplicate is not None else "unknown"
            self.ledger.update_inbound(
                event_id,
                last_error=f"duplicate_of:{duplicate_id}",
                delivery_status="ignored",
                next_attempt_at=None,
            )
            self._cleanup_failed_video_context(event_id, reason="duplicate_video_export")
            LOGGER.info(
                "skipped duplicate video export event_id=%s duplicate_of=%s chat=%s",
                event_id[:12],
                duplicate_id,
                row.get("chat_name"),
            )
            return
        except VideoDownloadingError:
            attempt_count = int(row.get("attempt_count") or 0) + 1
            max_wait_attempts = max(
                int(self.settings.video_download_max_wait_attempts),
                int(self.settings.video_export_max_attempts),
            )
            if attempt_count >= max_wait_attempts:
                self.ledger.update_inbound(
                    event_id,
                    last_error="VideoDownloadingError",
                    delivery_status="export_failed",
                    attempt_count=attempt_count,
                    next_attempt_at=None,
                )
                self._cleanup_failed_video_context(event_id, reason="video_download_wait_cap")
                LOGGER.info(
                    "video export failed after download wait cap event_id=%s attempt=%s",
                    event_id[:12],
                    attempt_count,
                )
                return
            retry_at = video_download_retry_at(attempt_count)
            self.ledger.update_inbound(
                event_id,
                last_error="VideoDownloadingError",
                delivery_status="pending_export",
                attempt_count=attempt_count,
                next_attempt_at=retry_at,
            )
            LOGGER.info(
                "video still downloading; deferring export event_id=%s attempt=%s next_attempt_at=%s",
                event_id[:12],
                attempt_count,
                retry_at,
            )
            return
        except Exception as exc:
            LOGGER.error(
                "video export failed event_id=%s error=%s", event_id[:12], type(exc).__name__
            )
            attempt_count = int(row.get("attempt_count") or 0) + 1
            unrecoverable = isinstance(exc, VideoBubbleAmbiguityError)
            exhausted = attempt_count >= self.settings.video_export_max_attempts
            if unrecoverable or exhausted:
                self.ledger.update_inbound(
                    event_id,
                    last_error=type(exc).__name__,
                    delivery_status="export_failed",
                    attempt_count=attempt_count,
                    next_attempt_at=None,
                )
                self._cleanup_failed_video_context(event_id, reason="video_export_failed")
                LOGGER.info(
                    "video export failed permanently event_id=%s attempt=%s reason=%s",
                    event_id[:12],
                    attempt_count,
                    type(exc).__name__,
                )
                return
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
        export_ms = max(int((time.monotonic() - export_started) * 1000), 0)
        LOGGER.info(
            "video export completed event_id=%s chat=%s status=%s",
            event_id[:12],
            row.get("chat_name"),
            next_status,
        )
        log_video_pipeline_stage(
            LOGGER,
            "uploading" if next_status == "pending_upload" else "pending_webhook",
            event_id=event_id,
            chat_name=str(row.get("chat_name") or ""),
            created_at=row.get("created_at"),
            duration_ms=export_ms,
            extra={"next_status": next_status},
        )

    def _save_target_video(self, surface: ChatSurface, row: dict) -> None:
        save_target = getattr(surface, "save_target_video", None)
        duration = row.get("duration_seconds")
        duration_seconds = int(duration) if duration not in {None, ""} else None
        if callable(save_target):
            save_target(
                str(row["chat_name"]),
                sender=str(row.get("sender") or ""),
                is_group=bool(row.get("is_group")),
                left=int(row.get("bubble_left") or 0),
                top=int(row.get("bubble_top") or 0),
                right=int(row.get("bubble_right") or 0),
                bottom=int(row.get("bubble_bottom") or 0),
                duration_seconds=duration_seconds,
            )
            return
        surface.save_latest_video(str(row["chat_name"]))


_BOUNDS_PATTERN = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _bounds_value(bounds: str, index: int) -> int:
    match = _BOUNDS_PATTERN.search(bounds or "")
    if match is None:
        return 0
    return int(match.group(index + 1))


_VISUAL_JITTER_STRIP_RE = re.compile(r"[\s.,，。…!?！？:：'\"·•~～\-_]+")


def normalize_visual_text(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def _normalize_visual_text_loose(text: str) -> str:
    return _VISUAL_JITTER_STRIP_RE.sub("", normalize_visual_text(text))


def _text_bounds_compatible_for_scroll_shift(bubble: IncomingMessage, snapshot: dict) -> bool:
    bw = max(bubble.right - bubble.left, 0)
    bh = max(bubble.bottom - bubble.top, 0)
    snap_left = int(snapshot.get("left") or 0)
    snap_top = int(snapshot.get("top") or 0)
    sw = max(int(snapshot.get("right") or 0) - snap_left, 0)
    sh = max(int(snapshot.get("bottom") or 0) - snap_top, 0)
    if bw == 0 or bh == 0 or sw == 0 or sh == 0:
        return False
    if abs(bubble.left - snap_left) > 24:
        return False
    if abs(bw - sw) > 28 or abs(bh - sh) > 28:
        return False
    return bubble.top <= snap_top + 40


def _text_sender_compatible(bubble: IncomingMessage, snapshot: dict) -> bool:
    b_sender = (bubble.sender or "").strip()
    s_sender = str(snapshot.get("sender") or "").strip()
    if b_sender and s_sender and b_sender != "unknown" and s_sender != "unknown":
        return b_sender.casefold() == s_sender.casefold()
    return True


def _text_ocr_jitter_matches(bubble: IncomingMessage, snapshot: dict) -> bool:
    if bubble.message_type != "text" or str(snapshot.get("message_type") or "text") != "text":
        return False
    if not _text_sender_compatible(bubble, snapshot):
        return False
    if not _text_bounds_compatible_for_scroll_shift(bubble, snapshot):
        return False
    left_loose = _normalize_visual_text_loose(bubble.text)
    right_loose = _normalize_visual_text_loose(str(snapshot.get("text") or ""))
    if not left_loose or not right_loose:
        return False
    if left_loose == right_loose:
        return True
    if min(len(left_loose), len(right_loose)) < 8:
        return False
    return SequenceMatcher(None, left_loose, right_loose).ratio() >= 0.88


def _visual_identity(message_type: str, text: str) -> tuple[str, str]:
    return (message_type or "text", normalize_visual_text(text))


def _snapshot_identity(item: dict) -> tuple[str, str]:
    return _visual_identity(str(item.get("message_type") or "text"), str(item.get("text") or ""))


def _video_placeholder_matches_duration(left_text: str, right_text: str) -> bool:
    left_norm = normalize_visual_text(left_text)
    right_norm = normalize_visual_text(right_text)
    if left_norm == right_norm:
        return False
    return (left_norm == "[视频]" and is_duration_badge(right_norm)) or (
        right_norm == "[视频]" and is_duration_badge(left_norm)
    )


def _video_bounds_compatible(bubble: IncomingMessage, snapshot: dict) -> bool:
    bw = max(bubble.right - bubble.left, 0)
    bh = max(bubble.bottom - bubble.top, 0)
    sw = max(int(snapshot.get("right") or 0) - int(snapshot.get("left") or 0), 0)
    sh = max(int(snapshot.get("bottom") or 0) - int(snapshot.get("top") or 0), 0)
    if bw == 0 or bh == 0 or sw == 0 or sh == 0:
        return True
    return abs(bw - sw) <= 24 and abs(bh - sh) <= 24


def _align_visual_duplicates(
    bubbles: list[IncomingMessage],
    previous: list[dict],
    history: list[dict],
) -> set[int]:
    current = sorted(bubbles, key=lambda item: (item.top, item.left))
    previous_ordered = sorted(
        previous,
        key=lambda item: (int(item.get("top") or 0), int(item.get("left") or 0)),
    )
    skipped: set[int] = set()
    baseline = previous_ordered or history
    if not baseline:
        return skipped
    unmatched_baseline = list(baseline)
    unmatched_current: list[IncomingMessage] = []
    for bubble in current:
        identity = _visual_identity(bubble.message_type, bubble.text)
        matched_idx: int | None = None
        for idx, item in enumerate(unmatched_baseline):
            if _snapshot_identity(item) == identity:
                matched_idx = idx
                break
        if matched_idx is not None:
            unmatched_baseline.pop(matched_idx)
            skipped.add(id(bubble))
        else:
            unmatched_current.append(bubble)
    for bubble in unmatched_current:
        if bubble.message_type == "video":
            matched_idx = None
            for idx, item in enumerate(unmatched_baseline):
                if str(item.get("message_type") or "") != "video":
                    continue
                if _video_placeholder_matches_duration(
                    bubble.text, str(item.get("text") or "")
                ) and _video_bounds_compatible(bubble, item):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                unmatched_baseline.pop(matched_idx)
                skipped.add(id(bubble))
            continue
        if bubble.message_type == "text":
            matched_idx = None
            for idx, item in enumerate(unmatched_baseline):
                if _text_ocr_jitter_matches(bubble, item):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                unmatched_baseline.pop(matched_idx)
                skipped.add(id(bubble))
    return skipped


def _message_text_key(item: IncomingMessage) -> tuple[str, str, str, str]:
    return (item.chat_name, item.sender, item.message_type, item.text)


def _is_visual_message(item: IncomingMessage) -> bool:
    return item.fingerprint.startswith("ocr:") or item.fingerprint.startswith("ui:")


def chat_should_open(
    *,
    visible_row: ChatListRow | None,
    previous_digest: str | None,
    last_scanned_at: datetime | None,
    now: datetime,
    full_scan_interval_seconds: int,
    has_notification: bool,
    has_pending_video: bool,
) -> tuple[bool, str]:
    if full_scan_interval_seconds <= 0:
        return True, "full_scan_disabled"
    if has_notification:
        return True, "notification"
    if has_pending_video:
        return True, "pending_video"
    if visible_row is not None and visible_row.has_unread:
        return True, "unread"
    if visible_row is not None:
        current_digest = (visible_row.preview_digest or "").strip()
        if not current_digest or current_digest == EMPTY_CHAT_LIST_PREVIEW_DIGEST:
            return True, "preview_unreadable"
        if (
            previous_digest is None
            or not previous_digest.strip()
            or previous_digest == EMPTY_CHAT_LIST_PREVIEW_DIGEST
            or current_digest != previous_digest
        ):
            return True, "preview_changed"
    if last_scanned_at is None:
        return True, "never_scanned"
    elapsed = (now - last_scanned_at).total_seconds()
    if elapsed >= full_scan_interval_seconds:
        return True, "full_scan_interval"
    if visible_row is None:
        return False, "chat_not_visible_recently_scanned"
    return False, "chat_list_unchanged"


def dynamic_private_chat_should_open(
    *,
    visible_row: ChatListRow | None,
    previous_digest: str | None,
    has_notification: bool,
    has_pending_video: bool,
) -> tuple[bool, str]:
    """Open policy for dynamically discovered private chats.

    Never opens on first sight without an unread badge, never opens on the periodic
    full-scan interval, and never opens when the chat list cannot be read.
    """
    if previous_digest and previous_digest.startswith(EXCLUDED_CHAT_DIGEST_PREFIX):
        return False, "excluded_dynamic_chat"
    if has_notification:
        return True, "notification"
    if has_pending_video:
        return True, "pending_video"
    if visible_row is None:
        return False, "dynamic_chat_not_visible"
    if visible_row.has_unread:
        return True, "unread"
    baseline = (previous_digest or "").strip()
    if not baseline or baseline == EMPTY_CHAT_LIST_PREVIEW_DIGEST:
        return False, "dynamic_baseline_seeded"
    current = (visible_row.preview_digest or "").strip()
    if not current or current == EMPTY_CHAT_LIST_PREVIEW_DIGEST:
        return False, "dynamic_preview_unreadable"
    if current != baseline:
        return True, "preview_changed"
    return False, "chat_list_unchanged"


def merge_notified_target_chats(
    chats: Sequence[str],
    notified_chat_names: Sequence[str],
    allowlisted_chats: tuple[str, ...] = (),
    group_prefixes: tuple[str, ...] = (),
    allow_all_private_chats: bool = False,
) -> list[str]:
    merged = list(chats)
    seen = {canonical_chat_name(chat).casefold() for chat in merged}
    notified_chat_names = [
        correct_chat_group_prefix(name, group_prefixes, allowlisted_chats)
        for name in notified_chat_names
    ]
    for name in notified_chat_names:
        canonical = canonical_chat_name(name)
        key = canonical.casefold()
        if not canonical or key in seen:
            continue
        if chat_is_monitored(
            name,
            allowlisted_chats,
            group_prefixes,
            allow_all_private_chats=allow_all_private_chats,
        ):
            merged.append(canonical)
            seen.add(key)
    return prioritize_notified_chats(merged, notified_chat_names)


def prioritize_notified_chats(
    chats: Sequence[str],
    notified_chat_names: Sequence[str],
) -> list[str]:
    notified_keys = [
        canonical_chat_name(name).casefold() for name in notified_chat_names if str(name).strip()
    ]
    ordered: list[str] = []
    seen: set[str] = set()
    by_key = {canonical_chat_name(chat).casefold(): chat for chat in chats}
    for key in notified_keys:
        chat = by_key.get(key)
        if chat is None or key in seen:
            continue
        seen.add(key)
        ordered.append(chat)
    for chat in chats:
        key = canonical_chat_name(chat).casefold()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(chat)
    return ordered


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
