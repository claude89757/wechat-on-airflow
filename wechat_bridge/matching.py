"""Chat allowlisting, group detection, and @mention matching for the WeChat bridge."""

from __future__ import annotations

import re

MEMBER_COUNT_PATTERN = re.compile(r"\s*[\(（]\d+[\)）]\s*$")
UNREAD_PREFIX_PATTERN = re.compile(r"^\[\d+条\]")
MENTION_SEPARATORS = frozenset(" \t\r\n\u00a0\u2005\u2006\u2009\u3000")
DEFAULT_BOT_MENTION_NAME = "Zacks"
FULLWIDTH_AT = "＠"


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


def mentions_bot(text: str, mention_names: tuple[str, ...]) -> bool:
    if not text or not mention_names:
        return False
    haystack = text.replace(FULLWIDTH_AT, "@").casefold()
    ordered = sorted(
        {name.strip() for name in mention_names if name.strip()},
        key=len,
        reverse=True,
    )
    for name in ordered:
        needle = "@" + name.replace(FULLWIDTH_AT, "@").casefold()
        start = 0
        while True:
            index = haystack.find(needle, start)
            if index < 0:
                break
            end = index + len(needle)
            if end == len(haystack) or _is_mention_boundary(haystack[end]):
                return True
            start = index + 1
    return False


def _is_mention_boundary(character: str) -> bool:
    if character in MENTION_SEPARATORS:
        return True
    return not character.isalnum()
