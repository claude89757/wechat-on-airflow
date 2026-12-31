"""Canonical per-user naming for GPT sessions, Drive files, and webhook metadata."""

from __future__ import annotations

import re
from typing import Any

PRIVATE_CHAT_PREFIX = "私聊"
GROUP_CHAT_PREFIX = "群聊"
DEFAULT_GPT_PROJECT_NAME = "Zacks-on-Astra"
DEFAULT_TASK_LABEL = "视频分析"
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_MULTI_SPACE = re.compile(r"\s+")
_SHORT_ID_SAFE = re.compile(r"[^A-Za-z0-9]+")


def sanitize_display_name(name: str, *, fallback: str = "用户") -> str:
    cleaned = _UNSAFE_FILENAME.sub("", (name or "").strip())
    cleaned = cleaned.replace("..", "")
    cleaned = _MULTI_SPACE.sub("", cleaned)
    cleaned = cleaned.strip(".-_ ")
    return cleaned or fallback


def naming_prefix(*, is_group: bool, username: str) -> str:
    kind = GROUP_CHAT_PREFIX if is_group else PRIVATE_CHAT_PREFIX
    return f"{kind}-{sanitize_display_name(username)}"


def short_task_label(task: str | None, *, fallback: str = DEFAULT_TASK_LABEL) -> str:
    cleaned = _MULTI_SPACE.sub(" ", (task or "").strip())
    cleaned = cleaned.replace("@Zacks", "").replace("@zacks", "").strip(" \u2005")
    if not cleaned:
        return fallback
    return cleaned[:16]


def short_id(value: str, *, length: int = 16) -> str:
    compact = _SHORT_ID_SAFE.sub("", value or "")
    if not compact:
        compact = "task"
    return compact[: max(length, 4)]


def drive_filename(
    *,
    is_group: bool,
    username: str,
    event_id: str,
    suffix: str = ".mp4",
) -> str:
    extension = suffix if suffix.startswith(".") else f".{suffix}"
    extension = _UNSAFE_FILENAME.sub("", extension) or ".mp4"
    return f"{naming_prefix(is_group=is_group, username=username)}_{short_id(event_id)}{extension}"


def session_title(
    *,
    is_group: bool,
    username: str,
    task: str | None = None,
) -> str:
    prefix = naming_prefix(is_group=is_group, username=username)
    label = short_task_label(task)
    return f"{prefix} {label}"


def task_label(
    *,
    is_group: bool,
    username: str,
    task: str | None = None,
) -> str:
    prefix = naming_prefix(is_group=is_group, username=username)
    label = short_task_label(task)
    return f"{prefix}-{label}"


def username_for_event(*, chat_name: str, sender: str, is_group: bool) -> str:
    if is_group:
        return sender or chat_name
    return chat_name or sender


def naming_metadata(
    *,
    chat_name: str,
    sender: str,
    is_group: bool,
    event_id: str,
    task: str | None = None,
    gpt_project_name: str = DEFAULT_GPT_PROJECT_NAME,
    suffix: str = ".mp4",
) -> dict[str, Any]:
    username = username_for_event(chat_name=chat_name, sender=sender, is_group=is_group)
    prefix = naming_prefix(is_group=is_group, username=username)
    project = (gpt_project_name or DEFAULT_GPT_PROJECT_NAME).strip() or DEFAULT_GPT_PROJECT_NAME
    return {
        "naming_prefix": prefix,
        "session_title": session_title(is_group=is_group, username=username, task=task),
        "task_label": task_label(is_group=is_group, username=username, task=task),
        "drive_filename": drive_filename(
            is_group=is_group,
            username=username,
            event_id=event_id,
            suffix=suffix,
        ),
        "group_name": chat_name if is_group else None,
        "gpt_session_group": project,
        "gpt_project_name": project,
    }
