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


_OCR_CONFUSABLE_GROUPS = (
    frozenset("z2"),
    frozenset("o0"),
    frozenset("s5"),
    frozenset("1il"),
    frozenset("b8"),
    frozenset("g6"),
)
OCR_CONFUSABLE_PREFIX_MIN_LENGTH = 3


def is_ocr_confusable(left: str, right: str) -> bool:
    a, b = left.casefold(), right.casefold()
    return a != b and any(a in group and b in group for group in _OCR_CONFUSABLE_GROUPS)


def _exact_matches_group_prefix(chat_name: str, group_prefixes: tuple[str, ...]) -> bool:
    candidates = (_folded(chat_name), _folded(canonical_chat_name(chat_name)))
    for prefix in group_prefixes:
        cleaned = _folded(prefix)
        if cleaned and any(candidate.startswith(cleaned) for candidate in candidates):
            return True
    return False


def correct_chat_group_prefix(
    chat_name: str,
    group_prefixes: tuple[str, ...],
    allowlisted_chats: tuple[str, ...] = (),
) -> str:
    """Restore a configured group prefix after one generic OCR confusable misread.

    Names that already match a configured prefix, and explicitly allowlisted chats,
    retain their original spelling. Only the prefix itself is eligible for correction.
    """
    name = chat_name.strip()
    if not name or not group_prefixes or _exact_matches_group_prefix(name, group_prefixes):
        return chat_name
    if allowlisted_chats and chat_is_allowlisted(name, allowlisted_chats):
        return chat_name
    corrections: dict[str, str] = {}
    for prefix in group_prefixes:
        cleaned = prefix.strip()
        if len(cleaned) < OCR_CONFUSABLE_PREFIX_MIN_LENGTH or len(name) < len(cleaned):
            continue
        differences: list[int] = []
        matched_letters = 0
        valid = True
        for index, expected in enumerate(cleaned):
            actual = name[index]
            if actual.casefold() == expected.casefold():
                if expected.isascii() and expected.isalpha():
                    matched_letters += 1
                continue
            if is_ocr_confusable(actual, expected) and not differences:
                differences.append(index)
                continue
            valid = False
            break
        if not valid or len(differences) != 1 or not matched_letters:
            continue
        corrected = cleaned + name[len(cleaned) :]
        corrections.setdefault(corrected.casefold(), corrected)
    if len(corrections) != 1:
        return chat_name
    return next(iter(corrections.values()))


def matches_group_prefix(chat_name: str, group_prefixes: tuple[str, ...]) -> bool:
    candidates = (_folded(chat_name), _folded(canonical_chat_name(chat_name)))
    for prefix in group_prefixes:
        cleaned = _folded(prefix)
        if not cleaned:
            continue
        if any(candidate.startswith(cleaned) for candidate in candidates):
            return True
    return correct_chat_group_prefix(chat_name, group_prefixes) != chat_name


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


SYSTEM_CHAT_NAMES = frozenset(
    {
        "服务号",
        "订阅号",
        "订阅号消息",
        "微信支付",
        "微信团队",
        "微信运动",
        "腾讯新闻",
        "文件传输助手",
        "公众号",
        "折叠置顶聊天",
        "折叠的群聊",
        "折叠置顶的聊天",
        "微信游戏",
        "微信安全中心",
        "微信收款助手",
        "企业微信通知",
        "服务通知",
        "小程序",
        "视频号",
        "新的朋友",
        "群聊",
        "语音记事本",
        "qq邮箱提醒",
        "漂流瓶",
        "摇一摇",
        "搜一搜",
        "看一看",
        "微信转账助手",
        "腾讯客服",
        "微信",
        "通讯录",
        "发现",
        "我",
        "搜索",
    }
)
# Folder-style system rows may carry a suffix such as "订阅号消息".
SYSTEM_CHAT_PREFIXES = ("订阅号", "服务号", "公众号", "折叠的", "折叠置顶")
_CHAT_LIST_TIMESTAMP_TITLE = re.compile(
    r"^(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|"
    r"(?:上午|下午|晚上|凌晨|中午)?\s*\d{1,2}[:：]\d{2}|"
    r"\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日)$"
)
_CJK_CHAR = re.compile(r"[\u3400-\u9fff]")
EXCLUDED_CHAT_DIGEST_PREFIX = "excluded:"


def is_system_chat_name(chat_name: str) -> bool:
    """True for WeChat system, official-account, and folder rows."""
    canonical = canonical_chat_name(chat_name).casefold()
    if not canonical:
        return False
    if canonical in SYSTEM_CHAT_NAMES or chat_name.strip().casefold() in SYSTEM_CHAT_NAMES:
        return True
    return any(canonical.startswith(prefix) for prefix in SYSTEM_CHAT_PREFIXES)


def is_noise_chat_title(chat_name: str) -> bool:
    """True for empty, timestamp-only, punctuation-only, or OCR-garbage titles."""
    stripped = chat_name.strip()
    if not stripped:
        return True
    if _CHAT_LIST_TIMESTAMP_TITLE.fullmatch(stripped):
        return True
    if not any(character.isalnum() for character in stripped):
        return True
    if _CJK_CHAR.search(stripped) is None:
        tokens = stripped.split()
        # Chat-list OCR of an icon/avatar row yields many short uppercase Latin tokens.
        if len(tokens) >= 4 and all(
            token.isascii() and token.isalpha() and token.isupper() and len(token) <= 5
            for token in tokens
        ):
            return True
    return False


def is_dynamic_private_chat_candidate(
    chat_name: str,
    allowlisted_chats: tuple[str, ...],
    group_prefixes: tuple[str, ...] = (),
) -> bool:
    """True when a chat may be treated as an ordinary friend private chat.

    Explicit allowlist entries and prefix groups keep their existing handling and are
    not dynamic candidates. System chats, group-looking titles, and OCR noise are not.
    """
    if not chat_name.strip():
        return False
    if chat_is_allowlisted(chat_name, allowlisted_chats, group_prefixes):
        return False
    if is_system_chat_name(chat_name):
        return False
    if title_has_member_count(chat_name):
        return False
    if is_noise_chat_title(chat_name):
        return False
    return True


def chat_is_monitored(
    chat_name: str,
    allowlisted_chats: tuple[str, ...],
    group_prefixes: tuple[str, ...] = (),
    *,
    allow_all_private_chats: bool = False,
) -> bool:
    if chat_is_allowlisted(chat_name, allowlisted_chats, group_prefixes):
        return True
    if not allow_all_private_chats:
        return False
    return is_dynamic_private_chat_candidate(chat_name, allowlisted_chats, group_prefixes)


def outbound_receiver_allowed(
    receiver: str,
    allowlisted_chats: tuple[str, ...],
    group_prefixes: tuple[str, ...] = (),
    *,
    allow_all_private_chats: bool = False,
) -> bool:
    """Gate replies/video callbacks.

    With the toggle off, behaviour is unchanged. With it on, ordinary private chats are
    allowed, while system chats and group-looking titles outside the allowlist/prefixes
    are rejected.
    """
    if not allow_all_private_chats:
        return True
    if chat_is_allowlisted(receiver, allowlisted_chats, group_prefixes):
        return True
    return is_dynamic_private_chat_candidate(receiver, allowlisted_chats, group_prefixes)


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
