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
VIDEO_PROGRESS_REPLY = "视频已上传完成，已分配处理中，完成后第一时间发给你。"
COMPANION_FALLBACK_REPLY = "在的，有视频可以发过来。"
COMPANION_ERROR_REPLY = "刚才没回上，你再说一次。"
VIDEO_CALLBACK_ERROR_REPLY = "视频这会儿没发出去，我稍后再试一次。"
TASK_CANCELLED_REPLY = "这个视频任务先停了。"
MEDIA_HINT_REPLIES = {
    "voice": "语音我这边暂时听不了，直接打字或者发视频给我就行。",
    "image": "图片暂时分析不了，直接发视频或打字就行。",
    "sticker": "表情我这边看不了，直接打字或者发视频就行。",
    "file": "文件我这边暂时打不开，直接发视频或打字就行。",
    "link": "链接我这边暂时打不开，直接发视频或打字就行。",
}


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
    cleaned = original
    if (
        _URL_PATTERN.search(cleaned)
        or "\n" in cleaned
        or _BULLET_PREFIX.search(cleaned)
        or _DRIVE_ID_PATTERN.search(cleaned)
    ):
        cleaned = _strip_machine_artifacts(cleaned)
    cleaned = _MULTI_NEWLINE.sub("\n", cleaned)
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip()
    if not cleaned:
        return COMPANION_ERROR_REPLY
    sentences = _split_sentences(cleaned)
    if sentences:
        cleaned = "".join(sentences[: max(max_sentences, 1)])
    if len(cleaned) > max_chars:
        clipped = cleaned[:max_chars].rstrip("，,;； ")
        cleaned = clipped + ("。" if clipped and clipped[-1] not in "。！？" else "")
    return cleaned.strip() or COMPANION_ERROR_REPLY


def brief_reply(text: str) -> str:
    return normalize_outbound_text(text)


def format_group_reply_text(
    text: str,
    *,
    is_group: bool,
    sender: str | None,
    chat_name: str | None = None,
) -> str:
    cleaned = (text or "").strip()
    if not cleaned or not is_group:
        return cleaned
    cleaned_sender = (sender or "").strip()
    if not cleaned_sender or cleaned_sender.casefold() == "unknown":
        return cleaned
    if chat_name and cleaned_sender.casefold() == chat_name.strip().casefold():
        return cleaned
    prefix = f"@{cleaned_sender}"
    if cleaned.startswith(prefix):
        return cleaned
    return f"{prefix} {cleaned}"
