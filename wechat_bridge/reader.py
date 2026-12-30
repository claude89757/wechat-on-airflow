"""Monitor allowlisted WeChat chats for inbound text and video."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from wechat_bridge.adb import AdbError, adb_ok
from wechat_bridge.ledger import BridgeLedger, build_event_id, utc_now
from wechat_bridge.matching import (
    canonical_chat_name,
    chat_is_allowlisted,
    chat_is_group,
    mentions_bot,
    title_has_member_count,
)
from wechat_bridge.notifications import ChatNotification, parse_wechat_notifications
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_export import export_video

LOGGER = logging.getLogger(__name__)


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

    def __init__(self, appium_url: str, device_name: str):
        from wechat_sender.appium_text_sender import TextWeChatOperator

        self.operator = TextWeChatOperator(appium_url, device_name)
        self.device_name = device_name

    def collect(
        self,
        allowlisted_chats: tuple[str, ...],
        self_display_names: tuple[str, ...],
        group_prefixes: tuple[str, ...] = (),
    ) -> list[IncomingMessage]:
        messages: list[IncomingMessage] = []
        received_at = utc_now()
        for chat_name in self._target_chats(allowlisted_chats, group_prefixes):
            try:
                opened = self.operator.is_contact_in_recent_chats(chat_name)
                if not opened:
                    self.operator._search_and_open_chat(chat_name)
                messages.extend(
                    self._read_open_chat(
                        chat_name,
                        self_display_names,
                        received_at,
                        allowlisted_chats,
                        group_prefixes,
                    )
                )
                self.operator.return_to_chats()
            except Exception as exc:
                LOGGER.warning("chat sweep failed chat=%s error=%s", chat_name, type(exc).__name__)
                try:
                    self.operator.return_to_chats()
                except Exception:
                    pass
        return messages

    def _target_chats(
        self,
        allowlisted_chats: tuple[str, ...],
        group_prefixes: tuple[str, ...],
    ) -> list[str]:
        targets: list[str] = []
        seen: set[str] = set()
        for name in allowlisted_chats:
            canonical = canonical_chat_name(name)
            if canonical and canonical not in seen:
                seen.add(canonical)
                targets.append(canonical)
        if not group_prefixes:
            return targets
        for name in self._recent_chat_names():
            canonical = canonical_chat_name(name)
            if (
                canonical
                and canonical not in seen
                and chat_is_allowlisted(name, allowlisted_chats, group_prefixes)
            ):
                seen.add(canonical)
                targets.append(canonical)
        return targets

    def _recent_chat_names(self) -> list[str]:
        source = ""
        try:
            if not self.operator.is_at_main_page():
                self.operator.return_to_chats()
            source = self.operator.driver.page_source or ""
        except Exception:
            return []
        return parse_recent_chat_names(source)

    def _read_open_chat(
        self,
        chat_name: str,
        self_display_names: tuple[str, ...],
        received_at: str,
        allowlisted_chats: tuple[str, ...],
        group_prefixes: tuple[str, ...],
    ) -> list[IncomingMessage]:
        source = ""
        try:
            source = self.operator.driver.page_source or ""
        except Exception:
            source = ""
        title = parse_open_chat_title(source, chat_name=chat_name)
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
            return [
                item
                for item in parsed
                if not item.outgoing and item.sender not in self_display_names
            ]
        ocr_text = self._ocr_chat_text()
        if not ocr_text:
            return []
        message_type = "video" if "视频" in ocr_text else "text"
        return [
            IncomingMessage(
                chat_name=chat_name,
                sender=chat_name,
                message_type=message_type,
                text=ocr_text[:500],
                received_at=received_at,
                fingerprint=f"ocr:{chat_name}:{ocr_text[:80]}",
                is_group=is_group,
            )
        ]

    def _ocr_chat_text(self) -> str:
        try:
            png = self.operator.driver.get_screenshot_as_png()
        except Exception:
            return ""
        try:
            import subprocess
            import tempfile
            from pathlib import Path

            with tempfile.TemporaryDirectory() as tmp:
                image = Path(tmp) / "chat.png"
                image.write_bytes(png)
                result = subprocess.run(
                    ["tesseract", str(image), "stdout", "-l", "chi_sim+eng"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
            return " ".join(result.stdout.split())
        except Exception:
            return ""

    def save_latest_video(self, chat_name: str) -> None:
        opened = self.operator.is_contact_in_recent_chats(chat_name)
        if not opened:
            self.operator._search_and_open_chat(chat_name)
        driver = self.operator.driver
        size = driver.get_window_size()
        # Latest inbound media sits above the input row, left of center.
        driver.tap([(int(size["width"] * 0.32), int(size["height"] * 0.62))])
        time.sleep(1.2)
        try:
            driver.tap([(int(size["width"] * 0.90), int(size["height"] * 0.08))])
            time.sleep(0.6)
        except Exception:
            LOGGER.info("video more-menu tap skipped")
        for label in ("保存视频", "保存到手机", "保存"):
            try:
                from appium.webdriver.common.appiumby import AppiumBy

                elements = driver.find_elements(AppiumBy.XPATH, f"//*[@text='{label}']")
                if elements:
                    elements[0].click()
                    time.sleep(1.0)
                    break
            except Exception:
                continue
        try:
            driver.press_keycode(4)
        except Exception:
            pass
        self.operator.return_to_chats()

    def close(self) -> None:
        try:
            self.operator.close()
        except Exception:
            LOGGER.warning("failed to close reader Appium session")


def parse_recent_chat_names(source: str) -> list[str]:
    if not source.strip():
        return []
    import xml.etree.ElementTree as ET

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


def parse_open_chat_title(source: str, *, chat_name: str) -> str:
    if not source.strip():
        return chat_name
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(source)
    except ET.ParseError:
        return chat_name
    canonical = canonical_chat_name(chat_name)
    for node in root.iter():
        text = (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
        if not text:
            continue
        if canonical_chat_name(text) == canonical or title_has_member_count(text):
            if canonical_chat_name(text) == canonical or text.startswith(canonical):
                return text
    return chat_name


def parse_chat_page_source(
    source: str,
    *,
    chat_name: str,
    is_group: bool = False,
) -> list[IncomingMessage]:
    if not source.strip():
        return []
    import xml.etree.ElementTree as ET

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
    messages: list[IncomingMessage] = []
    received_at = utc_now()
    pending_sender = chat_name
    skip = {chat_name, canonical_chat_name(chat_name), "微信", "通讯录", "发现", "我"}
    for node in root.iter():
        text = (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
        if not text or text in skip or title_has_member_count(text):
            continue
        bounds = node.attrib.get("bounds") or ""
        outgoing = False
        left = 0
        try:
            left = int(bounds.split("[")[1].split(",")[0])
            outgoing = left > width * 0.55
        except (IndexError, ValueError):
            outgoing = False
        if (
            is_group
            and not outgoing
            and left < width * 0.28
            and len(text) <= 32
            and "视频" not in text
        ):
            pending_sender = text
            continue
        sender = pending_sender if is_group else chat_name
        message_type = "video" if "视频" in text else "text"
        messages.append(
            IncomingMessage(
                chat_name=chat_name,
                sender=sender,
                message_type=message_type,
                text=text,
                received_at=received_at,
                fingerprint=f"ui:{bounds}:{text}",
                outgoing=outgoing,
                is_group=is_group,
            )
        )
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
    ):
        self.settings = settings
        self.ledger = ledger
        self.notification_surface = notification_surface or NotificationSurface(
            settings.device_name
        )
        self.chat_surface_factory = chat_surface_factory
        self.clock = clock or (lambda: datetime.now(UTC))

    def sweep(self, *, deadline: float) -> list[str]:
        recorded: list[str] = []
        messages = self.notification_surface.collect(
            self.settings.allowlisted_chats,
            self.settings.self_display_names,
            self.settings.group_prefixes,
        )
        surface: ChatSurface | None = None
        try:
            needs_ui = (not messages) or any(
                item.message_type == "video" and not item.is_group for item in messages
            )
            if needs_ui and self.chat_surface_factory and time.monotonic() < deadline:
                surface = self.chat_surface_factory()
                ui_messages = surface.collect(
                    self.settings.allowlisted_chats,
                    self.settings.self_display_names,
                    self.settings.group_prefixes,
                )
                messages = _merge_messages(messages, ui_messages)
            recorded.extend(self._persist(messages))
            self.pair_group_videos()
            self.expire_unpaired_group_videos()
            pending_video = self.ledger.due_inbound(("pending_export",), limit=1)
            if pending_video and self.chat_surface_factory and time.monotonic() < deadline:
                if surface is None:
                    surface = self.chat_surface_factory()
                self.export_pending(surface, deadline=deadline)
        finally:
            if surface is not None:
                surface.close()
        return recorded

    def _persist(self, messages: list[IncomingMessage]) -> list[str]:
        recorded: list[str] = []
        for item in messages:
            prepared = self._prepare_inbound(item)
            if prepared is None:
                continue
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
                continue
            recorded.append(event_id)
            LOGGER.info(
                "recorded inbound event type=%s chat=%s group=%s",
                prepared.message_type,
                prepared.chat_name,
                prepared.is_group,
            )
        return recorded

    def _prepare_inbound(self, item: IncomingMessage) -> IncomingMessage | None:
        if item.outgoing:
            return None
        if item.sender in self.settings.self_display_names:
            return None
        if item.chat_name in self.settings.self_display_names:
            return None
        if not chat_is_allowlisted(
            item.chat_name,
            self.settings.allowlisted_chats,
            self.settings.group_prefixes,
        ):
            return None
        is_group = item.is_group or chat_is_group(
            item.chat_name,
            group_prefixes=self.settings.group_prefixes,
            allowlisted_chats=self.settings.allowlisted_chats,
        )
        mentioned = mentions_bot(item.text, self.settings.mention_names)
        if is_group and item.message_type == "text" and not mentioned:
            return None
        return replace(item, is_group=is_group, mentioned_bot=mentioned)

    def _initial_status(self, item: IncomingMessage) -> str:
        if item.message_type != "video":
            return "pending_webhook"
        if item.is_group:
            return "pending_pair"
        return "pending_export"

    def pair_group_videos(self) -> list[str]:
        paired: list[str] = []
        window = self.settings.group_video_pair_window_seconds
        now = self.clock()
        pending_videos = self.ledger.due_inbound(("pending_pair",), limit=50)
        for video in pending_videos:
            mention = self._matching_mention(video, window_seconds=window, now=now)
            if mention is None:
                continue
            self.ledger.update_inbound(
                video["event_id"],
                delivery_status="pending_export",
                paired_text=mention.get("text") or "",
                paired_event_id=mention["event_id"],
                mentioned_bot=1,
                last_error=None,
            )
            self.ledger.update_inbound(
                mention["event_id"],
                paired_event_id=video["event_id"],
            )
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
            if time.monotonic() >= deadline:
                LOGGER.info("video export yielded phone lock for tennis-court alerts")
                return
            self._export_video(row, surface)

    def _export_video(self, row: dict, surface: ChatSurface) -> None:
        event_id = row["event_id"]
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
            self.ledger.update_inbound(
                event_id,
                last_error=type(exc).__name__,
                delivery_status="pending_export",
            )
            return
        next_status = "pending_upload" if self.settings.drive_configured else "pending_webhook"
        self.ledger.update_inbound(
            event_id,
            local_file_path=str(local_path),
            delivery_status=next_status,
            last_error=None,
        )


def _merge_messages(
    first: list[IncomingMessage],
    second: list[IncomingMessage],
) -> list[IncomingMessage]:
    merged: list[IncomingMessage] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in [*first, *second]:
        key = (item.chat_name, item.sender, item.message_type, item.text)
        if key in seen:
            continue
        seen.add(key)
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


def minute_stamp(value: str | None = None) -> str:
    if value:
        return value[:16]
    return datetime.now(UTC).replace(microsecond=0).isoformat()[:16]
