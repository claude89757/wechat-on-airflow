"""Parse WeChat notifications without opening an Appium session."""

from __future__ import annotations

import re
from dataclasses import dataclass

from wechat_bridge.matching import (
    canonical_chat_name,
    chat_is_allowlisted,
    chat_is_group,
    strip_unread_prefix,
)

VIDEO_MARKERS = ("[视频]", "[Video]", "视频", "[video]")
TITLE_PATTERN = re.compile(r"android\.title(?:String)?=([^\n]+)")
TEXT_PATTERN = re.compile(r"android\.text(?:String)?=([^\n]+)")
WHEN_PATTERN = re.compile(r"\bwhen=(\d+)")
PACKAGE_PATTERN = re.compile(r"pkg=com\.tencent\.mm\b")


@dataclass(frozen=True)
class ChatNotification:
    chat_name: str
    text: str
    message_type: str
    sender: str
    posted_at: str = ""
    is_group: bool = False


def _clean(value: str) -> str:
    cleaned = value.strip()
    if cleaned.startswith("String ("):
        cleaned = cleaned[len("String (") :]
        if cleaned.endswith(")"):
            cleaned = cleaned[:-1]
    return cleaned.strip().strip('"')


def classify_message_type(text: str) -> str:
    stripped = strip_unread_prefix(text)
    if stripped in VIDEO_MARKERS or stripped.startswith("[视频]"):
        return "video"
    return "text"


def parse_wechat_notifications(
    dumpsys_output: str,
    *,
    allowlisted_chats: tuple[str, ...],
    self_display_names: tuple[str, ...] = (),
    group_prefixes: tuple[str, ...] = (),
) -> list[ChatNotification]:
    self_names = set(self_display_names)
    records = re.split(r"NotificationRecord\(", dumpsys_output)
    found: list[ChatNotification] = []
    seen: set[tuple[str, str, str]] = set()
    for record in records:
        if not PACKAGE_PATTERN.search(record):
            continue
        title_match = TITLE_PATTERN.search(record)
        text_match = TEXT_PATTERN.search(record)
        if not title_match or not text_match:
            continue
        raw_title = _clean(title_match.group(1))
        body = strip_unread_prefix(_clean(text_match.group(1)))
        if not chat_is_allowlisted(raw_title, allowlisted_chats, group_prefixes) or not body:
            continue
        chat_name = canonical_chat_name(raw_title)
        is_group = chat_is_group(
            raw_title,
            group_prefixes=group_prefixes,
            title=raw_title,
            allowlisted_chats=allowlisted_chats,
        )
        sender = chat_name
        message_text = body
        if ":" in body:
            maybe_sender, remainder = body.split(":", 1)
            maybe_sender = maybe_sender.strip()
            remainder = remainder.strip()
            if maybe_sender and remainder and len(maybe_sender) <= 64:
                sender = maybe_sender
                message_text = remainder
        if sender in self_names or chat_name in self_names or raw_title in self_names:
            continue
        message_type = classify_message_type(message_text)
        when_match = WHEN_PATTERN.search(record)
        posted_at = when_match.group(1) if when_match else ""
        key = (chat_name, sender, message_text, posted_at)
        if key in seen:
            continue
        seen.add(key)
        found.append(
            ChatNotification(
                chat_name=chat_name,
                text=message_text,
                message_type=message_type,
                sender=sender,
                posted_at=posted_at,
                is_group=is_group,
            )
        )
    return found
