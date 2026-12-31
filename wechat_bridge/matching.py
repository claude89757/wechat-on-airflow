"""Chat allowlisting, group detection, and @mention matching for the WeChat bridge."""

from __future__ import annotations

import re

MEMBER_COUNT_PATTERN = re.compile(r"\s*[\(（]\d+[\)）]\s*$")
UNREAD_PREFIX_PATTERN = re.compile(r"^\[\d+条\]")
DEFAULT_BOT_MENTION_NAME = "Zacks"
FULLWIDTH_AT = "＠"
EMAIL_LOCAL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
IGNORED_MENTION_NAMES = frozenset({"所有人", "all"})
ASCII_IDENTIFIER_CONTINUE = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
)


def canonical_chat_name(name: str) -> str:
    stripped = MEMBER_COUNT_PATTERN.sub("", name.strip()).strip()
    return stripped or name.strip()


def strip_unread_prefix(text: str) -> str:
    return UNREAD_PREFIX_PATTERN.sub("", text.strip()).strip()


def default_mention_names(self_display_names: tuple[str, ...]) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for item in (*self_display_names, DEFAULT_BOT_MENTION_NAME):
        cleaned = item.strip()
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            names.append(cleaned)
    return tuple(names)


def _folded(value: str) -> str:
    return value.strip().casefold()


def matches_group_prefix(chat_name: str, group_prefixes: tuple[str, ...]) -> bool:
    candidates = (_folded(chat_name), _folded(canonical_chat_name(chat_name)))
    for prefix in group_prefixes:
        cleaned = _folded(prefix)
        if not cleaned:
            continue
        if any(candidate.startswith(cleaned) for candidate in candidates):
            return True
    return False


def chat_is_allowlisted(
    chat_name: str,
    allowlisted_chats: tuple[str, ...],
    group_prefixes: tuple[str, ...] = (),
) -> bool:
    names = {_folded(chat_name), _folded(canonical_chat_name(chat_name))}
    if names & {_folded(item) for item in allowlisted_chats if item.strip()}:
        return True
    return matches_group_prefix(chat_name, group_prefixes)


def title_has_member_count(title: str) -> bool:
    return bool(MEMBER_COUNT_PATTERN.search(title.strip()))


def chat_is_group(
    chat_name: str,
    *,
    group_prefixes: tuple[str, ...] = (),
    title: str = "",
    allowlisted_chats: tuple[str, ...] = (),
) -> bool:
    if matches_group_prefix(chat_name, group_prefixes):
        return True
    if title and matches_group_prefix(title, group_prefixes):
        return True
    if title_has_member_count(chat_name) or (title and title_has_member_count(title)):
        return True
    canonical = canonical_chat_name(chat_name)
    if _folded(canonical) in {_folded(item) for item in allowlisted_chats if item.strip()}:
        return False
    return False


def names_contain(value: str, names: tuple[str, ...]) -> bool:
    key = value.strip().casefold()
    if not key:
        return False
    return any(item.strip().casefold() == key for item in names if item.strip())


def extract_user_reply_text(text: str) -> str:
    """Return the user's own reply, dropping a quoted snippet when it is obvious."""
    stripped = (text or "").strip()
    if not stripped:
        return ""
    quoted = re.match(r"^[「\"“](.+?)[」\"”]\s*(.+)$", stripped, flags=re.DOTALL)
    if quoted and quoted.group(2).strip():
        return quoted.group(2).strip()
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) >= 2 and (
        lines[0].startswith("引用")
        or "的聊天记录" in lines[0]
        or (lines[0].startswith("@") and mentions_bot(lines[0], (DEFAULT_BOT_MENTION_NAME,)))
    ):
        return lines[-1]
    return stripped


def mentions_bot(text: str, mention_names: tuple[str, ...]) -> bool:
    if not text or not mention_names:
        return False
    haystack = text.replace(FULLWIDTH_AT, "@")
    folded = haystack.casefold()
    ordered = sorted(
        {name.strip() for name in mention_names if name.strip()},
        key=len,
        reverse=True,
    )
    for name in ordered:
        needle = name.replace(FULLWIDTH_AT, "@").casefold()
        if not needle or needle in IGNORED_MENTION_NAMES:
            continue
        start = 0
        while True:
            index = folded.find("@", start)
            if index < 0:
                break
            if index > 0 and haystack[index - 1] in EMAIL_LOCAL_CHARS:
                start = index + 1
                continue
            cursor = index + 1
            if cursor < len(folded) and folded[cursor] == " ":
                cursor += 1
            if folded.startswith(needle, cursor):
                end = cursor + len(needle)
                if end == len(folded) or not _is_ascii_identifier_continue(folded[end]):
                    return True
            start = index + 1
    return False


def _is_ascii_identifier_continue(character: str) -> bool:
    return character in ASCII_IDENTIFIER_CONTINUE
