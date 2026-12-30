"""Normalize WeChat outbound text into brief, human-like Chinese replies."""

from __future__ import annotations

import re

_URL_PATTERN = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_DRIVE_ID_PATTERN = re.compile(r"\b[A-Za-z0-9_-]{20,}\b")
_MULTI_SPACE = re.compile(r"[ \t]+")
_MULTI_NEWLINE = re.compile(r"\n{2,}")
_BULLET_PREFIX = re.compile(r"^\s*(?:[-*•]|\d+[.)、])\s+")
MAX_OUTBOUND_CHARS = 80
MAX_OUTBOUND_SENTENCES = 2

QUOTA_EXHAUSTED_REPLY = "你的免费视频分析已经用过啦，付费开通很快就来，先发文字问我也行。"
VIDEO_RECEIVED_ACK = "收到视频了，我先看一下。"
COMPANION_FALLBACK_REPLY = "我在呢。想看动作的话，直接发一段打球视频给我就行。"
COMPANION_ERROR_REPLY = "刚才没回上，你再说一次，或者直接发段打球视频给我。"
VIDEO_CALLBACK_ERROR_REPLY = "视频这会儿没发出去，我稍后再试一次。"


def _strip_machine_artifacts(text: str) -> str:
    cleaned = _URL_PATTERN.sub("", text)
    cleaned = _DRIVE_ID_PATTERN.sub("", cleaned)
    lines = []
    for raw_line in cleaned.splitlines():
        line = _BULLET_PREFIX.sub("", raw_line).strip()
        if line:
            lines.append(line)
    return " ".join(lines)


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?])", text)
    return [part.strip() for part in parts if part.strip()]


def normalize_outbound_text(
    text: str,
    *,
    max_chars: int = MAX_OUTBOUND_CHARS,
    max_sentences: int = MAX_OUTBOUND_SENTENCES,
) -> str:
    original = (text or "").strip()
    if not original:
        return ""
    had_artifacts = bool(_URL_PATTERN.search(original) or "\n" in original)
    cleaned = _strip_machine_artifacts(original) if had_artifacts else original
    cleaned = _MULTI_NEWLINE.sub("\n", cleaned)
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip()
    if not cleaned:
        return COMPANION_ERROR_REPLY
    if not had_artifacts and len(cleaned) <= max_chars and "http" not in cleaned.casefold():
        return cleaned
    sentences = _split_sentences(cleaned)
    if sentences:
        cleaned = "".join(sentences[: max(max_sentences, 1)])
    if len(cleaned) > max_chars:
        clipped = cleaned[:max_chars].rstrip("，,;； ")
        cleaned = clipped + ("。" if clipped and clipped[-1] not in "。！？" else "")
    return cleaned.strip() or COMPANION_ERROR_REPLY


def brief_reply(text: str) -> str:
    return normalize_outbound_text(text)
