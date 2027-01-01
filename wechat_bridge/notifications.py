"""Parse WeChat notifications without opening an Appium session."""

from __future__ import annotations

import re
from dataclasses import dataclass

from wechat_bridge.matching import (
    canonical_chat_name,
    chat_is_group,
    chat_is_monitored,
    extract_user_reply_text,
    strip_unread_prefix,
)

VIDEO_MARKERS = ("[视频]", "[Video]", "视频", "[video]")
IMAGE_MARKERS = ("[图片]", "[Image]", "[照片]", "[image]")
VOICE_MARKERS = ("[语音]", "[Voice]", "[voice]")
STICKER_MARKERS = ("[动画表情]", "[表情]", "[Sticker]", "[emoji]")
FILE_MARKERS = ("[文件]", "[File]", "[file]")
LINK_MARKERS = ("[链接]", "[Link]", "[小程序]", "[link]")
VOICE_DURATION_PATTERN = re.compile(r"^\d{1,3}(?:\"|''|″|秒)$")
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


_TYPED_EXTRA_PATTERN = re.compile(r"^(?:String|CharSequence|SpannableString)\s*\((.*)\)$")
_REDACTED_PLACEHOLDERS = frozenset({"string", "null", "charsequence", "spannablestring"})


def _clean(value: str) -> str:
    cleaned = value.strip()
    match = _TYPED_EXTRA_PATTERN.match(cleaned)
    if match:
        cleaned = match.group(1).strip()
    elif cleaned.startswith("String ("):
        cleaned = cleaned[len("String (") :].rstrip(")").strip()
    cleaned = cleaned.strip().strip('"').strip()
    if cleaned.casefold() in _REDACTED_PLACEHOLDERS:
        return ""
    return cleaned


def classify_message_type(text: str) -> str:
    stripped = strip_unread_prefix(text)
    if stripped in VIDEO_MARKERS or stripped.startswith("[视频]"):
        return "video"
    if stripped in IMAGE_MARKERS or stripped.startswith("[图片]"):
        return "image"
    if (
        stripped in VOICE_MARKERS
        or stripped.startswith("[语音]")
        or VOICE_DURATION_PATTERN.fullmatch(stripped)
    ):
        return "voice"
    if stripped in STICKER_MARKERS or stripped.startswith("[动画表情]"):
        return "sticker"
    if stripped in FILE_MARKERS or stripped.startswith("[文件]"):
        return "file"
    if stripped in LINK_MARKERS or stripped.startswith("[链接]") or stripped.startswith("[小程序]"):
        return "link"
    return "text"


def parse_wechat_notifications(
    dumpsys_output: str,
    *,
    allowlisted_chats: tuple[str, ...],
    self_display_names: tuple[str, ...] = (),
    group_prefixes: tuple[str, ...] = (),
    allow_all_private_chats: bool = False,
) -> list[ChatNotification]:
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
        if (
            not raw_title
            or not chat_is_monitored(
                raw_title,
                allowlisted_chats,
                group_prefixes,
                allow_all_private_chats=allow_all_private_chats,
            )
            or not body
        ):
            continue
        chat_name = canonical_chat_name(raw_title)
        is_group = chat_is_group(
            raw_title,
            group_prefixes=group_prefixes,
            title=raw_title,
            allowlisted_chats=allowlisted_chats,
        )
        sender = "unknown" if is_group else chat_name
        message_text = extract_user_reply_text(body)
        if ":" in body:
            maybe_sender, remainder = body.split(":", 1)
            maybe_sender = maybe_sender.strip()
            remainder = remainder.strip()
            if maybe_sender and remainder and len(maybe_sender) <= 64:
                sender = maybe_sender
                message_text = extract_user_reply_text(remainder)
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
