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


UNKNOWN_SENDER_NAMES = frozenset({"", "unknown"})
CANCEL_PHRASES = ("取消任务", "结束任务", "不用了", "取消")


def canonical_chat_name(name: str) -> str:
    stripped = MEMBER_COUNT_PATTERN.sub("", name.strip()).strip()
    return stripped or name.strip()


def is_unknown_sender(sender: str | None) -> bool:
    return (sender or "").strip().casefold() in UNKNOWN_SENDER_NAMES


def is_ephemeral_group_identity(*, is_group: bool, sender: str | None) -> bool:
    """Unknown group members must never share history, pairing, tasks, or quota."""
    return bool(is_group) and is_unknown_sender(sender)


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
    if len(lines) >= 2 and (lines[0].startswith("引用") or "的聊天记录" in lines[0]):
        return "\n".join(lines[1:]).strip() or lines[-1]
    return stripped


def strip_bot_mentions(text: str, mention_names: tuple[str, ...]) -> str:
    """Drop leading or trailing @bot mentions so group cancel phrases still match."""
    value = (text or "").replace(FULLWIDTH_AT, "@").strip()
    names = sorted(
        {name.strip() for name in mention_names if name.strip()},
        key=len,
        reverse=True,
    )
    if not value or not names:
        return value
    changed = True
    while changed and value:
        changed = False
        folded = value.casefold()
        for name in names:
            needle = "@" + name.replace(FULLWIDTH_AT, "@").casefold()
            if folded.startswith(needle):
                end = len(needle)
                if end == len(folded) or not _is_ascii_identifier_continue(folded[end]):
                    value = value[end:].lstrip(" \u2005:：,，")
                    changed = True
                    break
            if folded.endswith(needle):
                start = len(folded) - len(needle)
                if start == 0 or folded[start - 1] not in EMAIL_LOCAL_CHARS:
                    value = value[:start].rstrip(" \u2005:：,，")
                    changed = True
                    break
    return value.strip()


def is_cancel_phrase(text: str, mention_names: tuple[str, ...] = ()) -> bool:
    cleaned = strip_bot_mentions(extract_user_reply_text(text), mention_names)
    return cleaned in CANCEL_PHRASES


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
