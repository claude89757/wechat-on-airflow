"""Durable inbound event ledger and generic reply queue. Deduped, never double-delivered."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from wechat_bridge.matching import canonical_chat_name
from wechat_bridge.naming import naming_metadata

INBOUND_STATUSES = {
    "pending_pair",
    "pending_export",
    "pending_upload",
    "pending_webhook",
    "pending_companion",
    "delivering",
    "delivered",
    "failed",
    "ignored",
    "quota_blocked",
    "superseded",
    "consumed",
    "rate_limited",
    "export_failed",
}
CHAT_OPEN_BACKOFF_SECONDS = (120, 300, 900, 3600)
COMPANION_HISTORY_TURNS = 6
VISUAL_HISTORY_LIMIT = 40
CALLBACK_STATUSES = {
    "queued",
    "downloading",
    "sending",
    "sent",
    "not_submitted",
    "submission_unknown",
    "failed",
}
REPLY_STATUSES = {
    "queued",
    "dispatching",
    "sent",
    "not_submitted",
    "submission_unknown",
    "failed",
}
VIDEO_EXPORT_RETRY_BACKOFF_SECONDS = (30, 60, 120, 300)
VIDEO_DOWNLOAD_RETRY_BACKOFF_SECONDS = (15, 20, 30)
_BACKFILL_LEADING_MENTION_RE = re.compile(r"^(?:@[^\s\u2005]+[\s\u2005]+)+")
_BACKFILL_NON_ALNUM_CJK_RE = re.compile(r"[^\w\u4e00-\u9fff]+")
_BACKFILL_IGNORED_TEXTS = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "ok",
        "okay",
        "yes",
        "no",
        "yo",
        "thx",
        "thanks",
        "ty",
        "tea",
        "ji",
        "test",
        "cancel",
        "stop",
        "取消",
        "算了",
        "不用了",
        "好的",
        "好",
        "嗯",
        "嗯嗯",
        "哦",
        "噢",
        "哈哈",
        "哈哈哈",
        "哈哈哈哈",
        "呵呵",
        "谢谢",
        "感谢",
        "在吗",
        "在么",
        "你好",
        "您好",
        "收到",
        "可以",
        "行",
        "行吧",
        "没事",
        "拜拜",
        "早安",
        "晚安",
    }
)
_BACKFILL_SHORT_ALLOWED_ASCII = frozenset({"bgm"})
SENT_REPLY_ECHO_STATUSES = ("sent", "dispatching", "submission_unknown")
TASK_LEASE_STATES = {
    "awaiting_option",
    "processing",
    "completed",
    "expired",
}
ACTIVE_TASK_LEASE_STATES = ("awaiting_option", "processing")
LOGGER = logging.getLogger(__name__)
VIDEO_PROGRESS_SUFFIX = ":progress-processing"
_PROGRESS_TERMINAL_INBOUND = {
    "failed",
    "ignored",
    "quota_blocked",
    "superseded",
    "consumed",
    "rate_limited",
    "export_failed",
    "canceled",
    "cancelled",
    "completed",
    "done",
}


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _chat_open_key(chat_name: str) -> str:
    return canonical_chat_name(chat_name).strip().casefold()


def parse_received_at(value: str) -> datetime | None:
    raw = (value or "").strip()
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


def received_at_sort_key(value: str) -> tuple[int, float, str]:
    parsed = parse_received_at(value)
    if parsed is None:
        return (1, 0.0, value)
    return (0, parsed.timestamp(), value)


def received_at_strictly_before(left: str, right: str) -> bool:
    left_parsed = parse_received_at(left)
    right_parsed = parse_received_at(right)
    if left_parsed is not None and right_parsed is not None:
        return left_parsed < right_parsed
    return (left or "") < (right or "")


def coalesce_pending_text_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(
        rows,
        key=lambda row: (
            received_at_sort_key(str(row.get("received_at") or "")),
            str(row.get("created_at") or ""),
            int(row.get("inbound_rowid") or 0),
            str(row.get("event_id") or ""),
        ),
    )
    lines: list[str] = []
    seen: set[str] = set()
    for row in ordered:
        text = str(row.get("text") or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        lines.append(text)
    combined = dict(ordered[0])
    combined["text"] = "\n".join(lines)
    combined["received_at"] = ordered[-1]["received_at"]
    return combined


def video_export_backoff_seconds(attempt_count: int) -> int:
    index = min(max(int(attempt_count), 1), len(VIDEO_EXPORT_RETRY_BACKOFF_SECONDS)) - 1
    return VIDEO_EXPORT_RETRY_BACKOFF_SECONDS[index]


def video_export_retry_at(attempt_count: int, *, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)) + timedelta(
        seconds=video_export_backoff_seconds(attempt_count)
    )
    return stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def video_download_backoff_seconds(attempt_count: int) -> int:
    index = min(max(int(attempt_count) - 1, 0), len(VIDEO_DOWNLOAD_RETRY_BACKOFF_SECONDS) - 1)
    return VIDEO_DOWNLOAD_RETRY_BACKOFF_SECONDS[index]


def video_download_retry_at(attempt_count: int, *, now: datetime | None = None) -> str:
    base = now or datetime.now(UTC)
    target = base + timedelta(seconds=video_download_backoff_seconds(attempt_count))
    return target.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_backfill_instruction_text(text: str) -> bool:
    stripped = _BACKFILL_LEADING_MENTION_RE.sub("", (text or "").strip()).strip()
    if not stripped:
        return False
    compact = _BACKFILL_NON_ALNUM_CJK_RE.sub("", stripped).casefold()
    if len(compact) < 2:
        return False
    if compact in _BACKFILL_IGNORED_TEXTS:
        return False
    if compact.isascii() and len(compact) <= 3 and compact not in _BACKFILL_SHORT_ALLOWED_ASCII:
        return False
    return True


def hash_lease_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_lease_token() -> str:
    return secrets.token_urlsafe(32)


def payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def build_event_id(
    *,
    chat_name: str,
    sender: str,
    message_type: str,
    text: str,
    received_at: str,
    fingerprint: str = "",
) -> str:
    material = "\0".join([chat_name, sender, message_type, text, received_at, fingerprint])
    return hashlib.sha256(material.encode()).hexdigest()


def _row_value(row: dict[str, Any], key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _event_type_for_row(row: dict[str, Any]) -> str:
    message_type = str(row.get("message_type") or "")
    if message_type == "video":
        return "video_task_created"
    if message_type == "text" and (
        _row_value(row, "paired_event_id")
        or str(row.get("delivery_status") or "") == "pending_webhook"
    ):
        if str(row.get("task_id") or ""):
            return "video_follow_up"
    return "text"


def event_payload(
    row: dict[str, Any],
    *,
    gpt_project_name: str = "Zacks-on-Astra",
) -> dict[str, Any]:
    is_group = bool(_row_value(row, "is_group"))
    task = _row_value(row, "paired_text") or row.get("text")
    payload = {
        "event_id": row["event_id"],
        "chat_name": row["chat_name"],
        "sender": row["sender"],
        "message_type": row["message_type"],
        "text": row["text"],
        "received_at": row["received_at"],
        "local_file_path": row["local_file_path"],
        "google_drive_file_id": row["google_drive_file_id"],
        "google_drive_web_view_link": row["google_drive_web_view_link"],
        "delivery_status": row["delivery_status"],
        "is_group": is_group,
        "mentioned_bot": bool(_row_value(row, "mentioned_bot")),
        "paired_text": _row_value(row, "paired_text"),
        "event_type": _event_type_for_row(row),
    }
    payload.update(
        naming_metadata(
            chat_name=str(row["chat_name"]),
            sender=str(row["sender"]),
            is_group=is_group,
            event_id=str(row["event_id"]),
            task=str(task) if task else None,
            gpt_project_name=gpt_project_name,
        )
    )
    return payload


def utc_now_iso_ms(now: datetime | None = None) -> str:
    current = (now or datetime.now(UTC)).astimezone(UTC)
    return current.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def elapsed_since_iso_ms(
    iso_timestamp: str | None,
    *,
    now: datetime | None = None,
) -> int | None:
    raw = str(iso_timestamp or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    current = (now or datetime.now(UTC)).astimezone(UTC)
    return max(int((current - parsed.astimezone(UTC)).total_seconds() * 1000), 0)


def log_video_pipeline_stage(
    logger: logging.Logger,
    stage: str,
    *,
    event_id: str,
    chat_name: str,
    created_at: str | None = None,
    duration_ms: int | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    now = datetime.now(UTC)
    parts = [
        f"stage={stage}",
        f"event_id={str(event_id or '')[:12]}",
        f"chat={chat_name}",
        f"at={utc_now_iso_ms(now)}",
    ]
    if duration_ms is not None:
        parts.append(f"duration_ms={max(int(duration_ms), 0)}")
    since_created = elapsed_since_iso_ms(created_at, now=now)
    if since_created is not None:
        parts.append(f"since_created_ms={since_created}")
    if extra:
        for key, value in extra.items():
            if value is not None and str(value) != "":
                parts.append(f"{key}={value}")
    logger.info("video pipeline %s", " ".join(parts))


class BridgeLedger:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise RuntimeError("bridge ledger path must be absolute")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._issued_lease_tokens: dict[str, str] = {}
        with self.connection() as database:
            database.executescript(
                """
                CREATE TABLE IF NOT EXISTS inbound_events (
                    event_id TEXT PRIMARY KEY,
                    chat_name TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    message_type TEXT NOT NULL,
                    text TEXT,
                    received_at TEXT NOT NULL,
                    local_file_path TEXT,
                    google_drive_file_id TEXT,
                    google_drive_web_view_link TEXT,
                    drive_upload_session_uri TEXT,
                    delivery_status TEXT NOT NULL,
                    fingerprint TEXT NOT NULL DEFAULT '',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    is_group INTEGER NOT NULL DEFAULT 0,
                    mentioned_bot INTEGER NOT NULL DEFAULT 0,
                    paired_text TEXT,
                    paired_event_id TEXT,
                    bubble_left INTEGER NOT NULL DEFAULT 0,
                    bubble_top INTEGER NOT NULL DEFAULT 0,
                    bubble_right INTEGER NOT NULL DEFAULT 0,
                    bubble_bottom INTEGER NOT NULL DEFAULT 0,
                    duration_seconds INTEGER
                );
                CREATE INDEX IF NOT EXISTS inbound_events_status_idx
                    ON inbound_events(delivery_status, next_attempt_at, created_at);
                CREATE TABLE IF NOT EXISTS replies (
                    idempotency_key TEXT PRIMARY KEY,
                    payload_hash TEXT NOT NULL,
                    receiver TEXT NOT NULL,
                    messages_json TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS replies_status_idx
                    ON replies(status, next_attempt_at, created_at);
                CREATE TABLE IF NOT EXISTS video_callbacks (
                    idempotency_key TEXT PRIMARY KEY,
                    payload_hash TEXT NOT NULL,
                    receiver TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    caption TEXT,
                    filename TEXT,
                    status TEXT NOT NULL,
                    local_file_path TEXT,
                    remote_file_path TEXT,
                    result_json TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS video_callbacks_status_idx
                    ON video_callbacks(status, next_attempt_at, created_at);
                CREATE TABLE IF NOT EXISTS user_video_quota (
                    user_key TEXT PRIMARY KEY,
                    free_limit INTEGER NOT NULL,
                    free_used_count INTEGER NOT NULL DEFAULT 0,
                    paid_credits INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS quota_events (
                    event_id TEXT PRIMARY KEY,
                    user_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS video_sessions (
                    session_key TEXT PRIMARY KEY,
                    chat_name TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS companion_state (
                    chat_name TEXT PRIMARY KEY,
                    last_reply_at TEXT,
                    last_reply_text TEXT,
                    hour_window_start TEXT,
                    hour_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS chat_visual_snapshots (
                    chat_name TEXT PRIMARY KEY,
                    bubbles_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_visual_history (
                    chat_name TEXT PRIMARY KEY,
                    bubbles_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_leases (
                    task_id TEXT PRIMARY KEY,
                    chat_name TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    event_id TEXT NOT NULL UNIQUE,
                    token_hash TEXT NOT NULL UNIQUE,
                    max_uses INTEGER NOT NULL DEFAULT 1,
                    uses_count INTEGER NOT NULL DEFAULT 0,
                    reserved INTEGER NOT NULL DEFAULT 0,
                    expires_at TEXT NOT NULL,
                    state TEXT NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    max_turns INTEGER NOT NULL DEFAULT 2,
                    last_turn_event_id TEXT,
                    consumed_idempotency_key TEXT,
                    consumed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS task_leases_chat_idx
                    ON task_leases(chat_name, sender, state, expires_at);
                CREATE TABLE IF NOT EXISTS companion_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    context_key TEXT NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS companion_history_context_idx
                    ON companion_history(context_key, id);
                CREATE TABLE IF NOT EXISTS chat_open_failures (
                    chat_name TEXT PRIMARY KEY,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    last_error TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS video_progress_updates (
                    reply_key TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    worker_queue_path TEXT NOT NULL,
                    suppressed INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS video_progress_updates_task_idx
                    ON video_progress_updates(task_id);
                CREATE INDEX IF NOT EXISTS video_progress_updates_event_idx
                    ON video_progress_updates(event_id);
                CREATE TABLE IF NOT EXISTS chat_list_scan_state (
                    chat_name TEXT PRIMARY KEY,
                    preview_digest TEXT NOT NULL DEFAULT '',
                    last_scanned_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._ensure_inbound_columns(database)
            self._ensure_callback_columns(database)
        os.chmod(self.path, 0o600)

    def _ensure_inbound_columns(self, database: sqlite3.Connection) -> None:
        existing = {row[1] for row in database.execute("PRAGMA table_info(inbound_events)")}
        additions = {
            "is_group": "INTEGER NOT NULL DEFAULT 0",
            "mentioned_bot": "INTEGER NOT NULL DEFAULT 0",
            "paired_text": "TEXT",
            "paired_event_id": "TEXT",
            "bubble_left": "INTEGER NOT NULL DEFAULT 0",
            "bubble_top": "INTEGER NOT NULL DEFAULT 0",
            "bubble_right": "INTEGER NOT NULL DEFAULT 0",
            "bubble_bottom": "INTEGER NOT NULL DEFAULT 0",
            "duration_seconds": "INTEGER",
            "drive_upload_session_uri": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in existing:
                database.execute(f"ALTER TABLE inbound_events ADD COLUMN {name} {declaration}")

    def _ensure_callback_columns(self, database: sqlite3.Connection) -> None:
        existing = {row[1] for row in database.execute("PRAGMA table_info(video_callbacks)")}
        additions = {
            "task_id": "TEXT",
            "sender": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in existing:
                database.execute(f"ALTER TABLE video_callbacks ADD COLUMN {name} {declaration}")

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        database = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        database.row_factory = sqlite3.Row
        try:
            database.execute("PRAGMA journal_mode=WAL")
            database.execute("PRAGMA synchronous=FULL")
            yield database
        finally:
            database.close()

    def ready(self) -> bool:
        try:
            with self.connection() as database:
                return database.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except (OSError, sqlite3.Error):
            return False

    def record_inbound(self, event: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        event_id = str(event["event_id"])
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                existing = database.execute(
                    "SELECT * FROM inbound_events WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                if existing:
                    database.execute("COMMIT")
                    return "duplicate", dict(existing)
                status = str(event.get("delivery_status") or "pending_webhook")
                if status not in INBOUND_STATUSES:
                    raise ValueError("invalid inbound delivery status")
                database.execute(
                    """
                    INSERT INTO inbound_events(
                        event_id, chat_name, sender, message_type, text, received_at,
                        local_file_path, google_drive_file_id, google_drive_web_view_link,
                        delivery_status, fingerprint, created_at, updated_at,
                        is_group, mentioned_bot, paired_text, paired_event_id,
                        bubble_left, bubble_top, bubble_right, bubble_bottom, duration_seconds
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        event_id,
                        event["chat_name"],
                        event["sender"],
                        event["message_type"],
                        event.get("text"),
                        event["received_at"],
                        event.get("local_file_path"),
                        event.get("google_drive_file_id"),
                        event.get("google_drive_web_view_link"),
                        status,
                        event.get("fingerprint") or "",
                        now,
                        now,
                        1 if event.get("is_group") else 0,
                        1 if event.get("mentioned_bot") else 0,
                        event.get("paired_text"),
                        event.get("paired_event_id"),
                        int(event.get("bubble_left") or event.get("left") or 0),
                        int(event.get("bubble_top") or event.get("top") or 0),
                        int(event.get("bubble_right") or event.get("right") or 0),
                        int(event.get("bubble_bottom") or event.get("bottom") or 0),
                        event.get("duration_seconds"),
                    ),
                )
                row = database.execute(
                    "SELECT * FROM inbound_events WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                database.execute("COMMIT")
                return "inserted", dict(row)
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def get_inbound(self, event_id: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM inbound_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
        return dict(row) if row else None

    def inbound_for_pair(
        self,
        *,
        chat_name: str,
        sender: str,
        message_type: str,
        statuses: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        with self.connection() as database:
            rows = database.execute(
                f"""
                SELECT * FROM inbound_events
                WHERE chat_name=? AND sender=? AND message_type=?
                  AND is_group=1
                  AND delivery_status IN ({placeholders})
                ORDER BY created_at
                """,
                (chat_name, sender, message_type, *statuses),
            ).fetchall()
        return [dict(row) for row in rows]

    def unpaired_group_mentions(self, *, chat_name: str, sender: str) -> list[dict[str, Any]]:
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT * FROM inbound_events
                WHERE chat_name=? AND sender=? AND is_group=1
                  AND message_type='text' AND mentioned_bot=1
                  AND (paired_event_id IS NULL OR paired_event_id='')
                  AND delivery_status NOT IN ('ignored', 'failed', 'superseded', 'consumed', 'delivered')
                ORDER BY created_at
                """,
                (chat_name, sender),
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_inbound_texts(
        self,
        *,
        chat_name: str | None = None,
        sender: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = [
            "message_type='text'",
            "delivery_status='pending_webhook'",
            "(next_attempt_at IS NULL OR next_attempt_at <= ?)",
        ]
        params: list[Any] = [utc_now()]
        if chat_name is not None:
            clauses.append("chat_name=?")
            params.append(chat_name)
        if sender is not None:
            clauses.append("sender=?")
            params.append(sender)
        with self.connection() as database:
            rows = database.execute(
                f"""
                SELECT rowid AS inbound_rowid, * FROM inbound_events
                WHERE {" AND ".join(clauses)}
                """,
                params,
            ).fetchall()
        pending = [dict(row) for row in rows]
        pending.sort(
            key=lambda row: (
                received_at_sort_key(str(row.get("received_at") or "")),
                str(row.get("created_at") or ""),
                int(row.get("inbound_rowid") or 0),
                str(row.get("event_id") or ""),
            )
        )
        return pending

    def mark_inbound_events(
        self,
        event_ids: list[str],
        *,
        delivery_status: str,
        last_error: str | None = None,
        next_attempt_at: str | None = None,
        attempt_count: int | None = None,
    ) -> None:
        for event_id in event_ids:
            fields: dict[str, Any] = {
                "delivery_status": delivery_status,
                "last_error": last_error,
            }
            if next_attempt_at is not None or delivery_status != "pending_webhook":
                fields["next_attempt_at"] = next_attempt_at
            if attempt_count is not None:
                fields["attempt_count"] = attempt_count
            self.update_inbound(event_id, **fields)

    def supersede_pending_texts_before(
        self,
        *,
        chat_name: str,
        sender: str,
        received_at: str,
    ) -> list[str]:
        superseded: list[str] = []
        for row in self.pending_inbound_texts(chat_name=chat_name, sender=sender):
            if not received_at_strictly_before(str(row.get("received_at") or ""), received_at):
                continue
            self.update_inbound(
                str(row["event_id"]),
                delivery_status="superseded",
                last_error="stale_before_video",
            )
            superseded.append(str(row["event_id"]))
        return superseded

    def get_chat_list_scan_state(self, chat_name: str) -> dict[str, Any] | None:
        key = _chat_open_key(chat_name)
        if not key:
            return None
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM chat_list_scan_state WHERE chat_name=?",
                (key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def record_chat_list_scan(
        self,
        chat_name: str,
        *,
        preview_digest: str,
        last_scanned_at: datetime | None = None,
    ) -> None:
        key = _chat_open_key(chat_name)
        if not key:
            return
        stamp = (last_scanned_at or datetime.now(UTC)).astimezone(UTC)
        scanned = stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        updated = utc_now()
        with self.connection() as database:
            database.execute(
                """
                INSERT INTO chat_list_scan_state(
                    chat_name, preview_digest, last_scanned_at, updated_at
                ) VALUES (?,?,?,?)
                ON CONFLICT(chat_name) DO UPDATE SET
                    preview_digest=excluded.preview_digest,
                    last_scanned_at=excluded.last_scanned_at,
                    updated_at=excluded.updated_at
                """,
                (key, preview_digest, scanned, updated),
            )

    def chat_has_pending_video(self, chat_name: str) -> bool:
        key = canonical_chat_name(chat_name).casefold()
        if not key:
            return False
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT chat_name FROM inbound_events
                WHERE delivery_status IN ('pending_export', 'pending_pair')
                """
            ).fetchall()
        return any(
            canonical_chat_name(str(row["chat_name"] or "")).casefold() == key for row in rows
        )

    def find_recent_exported_video(
        self,
        *,
        chat_name: str,
        sender: str,
        exclude_event_id: str,
        duration_seconds: int | None = None,
        bubble_width: int = 0,
        bubble_height: int = 0,
        within_seconds: int = 7200,
    ) -> dict[str, Any] | None:
        cutoff = (
            (datetime.now(UTC) - timedelta(seconds=max(int(within_seconds), 0)))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT * FROM inbound_events
                WHERE message_type='video'
                  AND chat_name=?
                  AND sender=?
                  AND event_id != ?
                  AND created_at >= ?
                  AND (
                      delivery_status IN ('pending_upload', 'pending_webhook', 'delivered')
                      OR COALESCE(local_file_path, '') != ''
                      OR COALESCE(google_drive_file_id, '') != ''
                  )
                ORDER BY created_at DESC, rowid DESC
                LIMIT 10
                """,
                (chat_name, sender, exclude_event_id, cutoff),
            ).fetchall()
        for raw in rows:
            candidate = dict(raw)
            cand_dur_raw = candidate.get("duration_seconds")
            cand_dur = int(cand_dur_raw) if cand_dur_raw not in {None, ""} else None
            if duration_seconds is not None and cand_dur is not None:
                if duration_seconds == cand_dur:
                    return candidate
                continue
            cand_w = max(
                int(candidate.get("bubble_right") or 0) - int(candidate.get("bubble_left") or 0),
                0,
            )
            cand_h = max(
                int(candidate.get("bubble_bottom") or 0) - int(candidate.get("bubble_top") or 0),
                0,
            )
            if (
                bubble_width > 0
                and bubble_height > 0
                and cand_w > 0
                and cand_h > 0
                and abs(bubble_width - cand_w) <= 24
                and abs(bubble_height - cand_h) <= 24
            ):
                return candidate
        return None

    def due_inbound(self, statuses: tuple[str, ...], *, limit: int = 10) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        now = utc_now()
        with self.connection() as database:
            rows = database.execute(
                f"""
                SELECT * FROM inbound_events
                WHERE delivery_status IN ({placeholders})
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY created_at
                LIMIT ?
                """,
                (*statuses, now, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_inbound(self, event_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            row = self.get_inbound(event_id)
            if row is None:
                raise KeyError(event_id)
            return row
        allowed = {
            "text",
            "local_file_path",
            "google_drive_file_id",
            "google_drive_web_view_link",
            "drive_upload_session_uri",
            "delivery_status",
            "attempt_count",
            "next_attempt_at",
            "last_error",
            "mentioned_bot",
            "paired_text",
            "paired_event_id",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unsupported inbound fields: {sorted(unknown)}")
        if "delivery_status" in fields and fields["delivery_status"] not in INBOUND_STATUSES:
            raise ValueError("invalid inbound delivery status")
        assignments = ", ".join(f"{name}=?" for name in fields)
        values = list(fields.values())
        values.extend([utc_now(), event_id])
        with self.connection() as database:
            database.execute(
                f"UPDATE inbound_events SET {assignments}, updated_at=? WHERE event_id=?",
                values,
            )
        row = self.get_inbound(event_id)
        if row is None:
            raise KeyError(event_id)
        return row

    def claim_reply(
        self,
        *,
        idempotency_key: str,
        payload_hash_value: str,
        receiver: str,
        messages: list[str],
        device_name: str,
    ) -> tuple[str, dict[str, Any]]:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT * FROM replies WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if row:
                    current = dict(row)
                    if current["payload_hash"] != payload_hash_value:
                        database.execute("COMMIT")
                        return "conflict", current
                    database.execute("COMMIT")
                    return current["status"], current
                database.execute(
                    """
                    INSERT INTO replies(
                        idempotency_key, payload_hash, receiver, messages_json, device_name,
                        status, created_at, updated_at
                    ) VALUES (?,?,?,?,?,'queued',?,?)
                    """,
                    (
                        idempotency_key,
                        payload_hash_value,
                        receiver,
                        json.dumps(messages, ensure_ascii=False),
                        device_name,
                        now,
                        now,
                    ),
                )
                inserted = database.execute(
                    "SELECT * FROM replies WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                database.execute("COMMIT")
                return "queued", dict(inserted)
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def get_reply(self, idempotency_key: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM replies WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return dict(row) if row else None

    def recover_interrupted_replies(self) -> int:
        with self.connection() as database:
            changed = database.execute(
                """
                UPDATE replies
                SET status='submission_unknown', last_error='interrupted_dispatch',
                    updated_at=?
                WHERE status='dispatching'
                """,
                (utc_now(),),
            ).rowcount
        return int(changed or 0)

    def recent_sent_replies(
        self,
        chat_name: str,
        *,
        since: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in SENT_REPLY_ECHO_STATUSES)
        with self.connection() as database:
            rows = database.execute(
                f"""
                SELECT * FROM replies
                WHERE receiver=?
                  AND status IN ({placeholders})
                  AND updated_at >= ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (chat_name, *SENT_REPLY_ECHO_STATUSES, since, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def inbound_file_paths(self, statuses: tuple[str, ...]) -> list[str]:
        placeholders = ",".join("?" for _ in statuses)
        with self.connection() as database:
            rows = database.execute(
                f"""
                SELECT local_file_path FROM inbound_events
                WHERE delivery_status IN ({placeholders})
                  AND local_file_path IS NOT NULL
                  AND local_file_path != ''
                """,
                statuses,
            ).fetchall()
        return [str(row["local_file_path"]) for row in rows]

    def due_replies(self, *, limit: int = 5) -> list[dict[str, Any]]:
        now = utc_now()
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT * FROM replies
                WHERE status IN ('queued', 'not_submitted')
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY created_at
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_reply(
        self,
        idempotency_key: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        retry_at: str | None = None,
    ) -> dict[str, Any]:
        if status not in REPLY_STATUSES:
            raise ValueError("invalid reply status")
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT status FROM replies WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if row is None:
                    raise KeyError(idempotency_key)
                current = row["status"]
                if current in {"sent", "submission_unknown", "failed"} and status != current:
                    database.execute("COMMIT")
                    stored = self.get_reply(idempotency_key)
                    assert stored is not None
                    return stored
                if current == "dispatching" and status == "queued":
                    database.execute("COMMIT")
                    stored = self.get_reply(idempotency_key)
                    assert stored is not None
                    return stored
                database.execute(
                    """
                    UPDATE replies
                    SET status=?, result_json=?, last_error=?, next_attempt_at=?,
                        attempt_count=attempt_count+1, updated_at=?
                    WHERE idempotency_key=?
                    """,
                    (
                        status,
                        json.dumps(result, ensure_ascii=False) if result is not None else None,
                        error,
                        retry_at,
                        utc_now(),
                        idempotency_key,
                    ),
                )
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        stored = self.get_reply(idempotency_key)
        assert stored is not None
        return stored

    def begin_reply_dispatch(self, idempotency_key: str) -> dict[str, Any] | None:
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT * FROM replies WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if row is None:
                    database.execute("COMMIT")
                    return None
                current = dict(row)
                if current["status"] not in {"queued", "not_submitted"}:
                    database.execute("COMMIT")
                    return current
                database.execute(
                    """
                    UPDATE replies SET status='dispatching', updated_at=?
                    WHERE idempotency_key=? AND status IN ('queued', 'not_submitted')
                    """,
                    (utc_now(), idempotency_key),
                )
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        return self.get_reply(idempotency_key)

    def _video_progress_stale_reason(
        self,
        database: sqlite3.Connection,
        *,
        event_id: str,
        task_id: str,
        worker_queue_path: str,
        for_enqueue: bool,
    ) -> str | None:
        queue = sqlite3.connect(
            Path(worker_queue_path).resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=2,
        )
        queue.row_factory = sqlite3.Row
        try:
            tasks = queue.execute(
                "SELECT event_id, task_id, status, message_type, event_type FROM worker_tasks "
                "WHERE event_id=? OR task_id=?",
                (event_id, task_id),
            ).fetchall()
        finally:
            queue.close()
        current = next((task for task in tasks if task["event_id"] == event_id), None)
        if current is None or str(current["task_id"]) != task_id:
            return "task_missing"
        status = str(current["status"])
        allowed = {"claimed", "processing"} if for_enqueue else {"queued", "claimed", "processing"}
        if status not in allowed:
            return "task_" + status
        for task in tasks:
            if task["event_id"] != event_id and (
                task["event_type"] == "video_task_created" or task["message_type"] == "video"
            ):
                if str(task["status"]) not in {"queued", "claimed", "processing"}:
                    return "related_task_terminal"

        leases = database.execute(
            "SELECT * FROM task_leases WHERE task_id=? OR event_id=?",
            (task_id, event_id),
        ).fetchall()
        now = utc_now()
        for lease in leases:
            if str(lease["state"]) not in ACTIVE_TASK_LEASE_STATES:
                return "lease_" + str(lease["state"])
            if str(lease["expires_at"]) <= now:
                return "lease_expired"
            if int(lease["reserved"] or 0):
                return "callback_in_flight"
            if int(lease["uses_count"] or 0) > 0 or lease["consumed_idempotency_key"]:
                return "lease_consumed"

        inbound = database.execute(
            "SELECT delivery_status, message_type FROM inbound_events WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if inbound is not None:
            inbound_status = str(inbound["delivery_status"])
            if inbound_status in _PROGRESS_TERMINAL_INBOUND:
                return "inbound_" + inbound_status
            if str(inbound["message_type"]) != "video":
                return "inbound_not_video"
            if for_enqueue and inbound_status in {
                "pending_pair",
                "pending_export",
                "pending_upload",
            }:
                return "video_not_uploaded"

        sessions = database.execute(
            "SELECT status FROM video_sessions WHERE event_id=?",
            (event_id,),
        ).fetchall()
        if sessions and all(str(item["status"]) == "closed" for item in sessions):
            return "video_session_closed"

        keys = (
            task_id,
            event_id,
            task_id,
            f"worker-result:{event_id}",
            f"worker-result:{task_id}",
        )
        callback = database.execute(
            """
            SELECT 1 FROM video_callbacks
            WHERE task_id=? OR idempotency_key IN (?, ?, ?, ?) LIMIT 1
            """,
            keys,
        ).fetchone()
        if callback is not None:
            return "video_callback_exists"
        result = database.execute(
            "SELECT 1 FROM replies WHERE idempotency_key IN (?, ?) LIMIT 1",
            (f"worker-result:{event_id}", f"worker-result:{task_id}"),
        ).fetchone()
        if result is not None:
            return "result_reply_exists"
        return None

    def enqueue_video_progress(
        self,
        *,
        event_id: str,
        task_id: str,
        worker_queue_path: str,
        idempotency_key: str,
        payload_hash_value: str,
        receiver: str,
        messages: list[str],
        device_name: str,
    ) -> dict[str, Any] | None:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                existing = database.execute(
                    """
                    SELECT * FROM video_progress_updates
                    WHERE reply_key=? OR event_id=? OR task_id=? LIMIT 1
                    """,
                    (idempotency_key, event_id, task_id),
                ).fetchone()
                reply = database.execute(
                    "SELECT * FROM replies WHERE idempotency_key=?",
                    (str(existing["reply_key"]) if existing is not None else idempotency_key,),
                ).fetchone()
                if existing is not None or reply is not None:
                    database.execute("COMMIT")
                    return dict(reply) if reply is not None else None
                reason = self._video_progress_stale_reason(
                    database,
                    event_id=event_id,
                    task_id=task_id,
                    worker_queue_path=worker_queue_path,
                    for_enqueue=True,
                )
                if reason is not None:
                    database.execute("COMMIT")
                    LOGGER.info(
                        "skipped video progress event_id=%s reason=%s",
                        event_id[:12],
                        reason,
                    )
                    return None
                database.execute(
                    """
                    INSERT INTO video_progress_updates(
                        reply_key, event_id, task_id, worker_queue_path
                    ) VALUES (?,?,?,?)
                    """,
                    (idempotency_key, event_id, task_id, worker_queue_path),
                )
                database.execute(
                    """
                    INSERT INTO replies(
                        idempotency_key, payload_hash, receiver, messages_json, device_name,
                        status, created_at, updated_at
                    ) VALUES (?,?,?,?,?,'queued',?,?)
                    """,
                    (
                        idempotency_key,
                        payload_hash_value,
                        receiver,
                        json.dumps(messages, ensure_ascii=False),
                        device_name,
                        now,
                        now,
                    ),
                )
                inserted = database.execute(
                    "SELECT * FROM replies WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                database.execute("COMMIT")
                return dict(inserted)
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def get_video_progress(self, idempotency_key: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM video_progress_updates WHERE reply_key=?",
                (idempotency_key,),
            ).fetchone()
        return dict(row) if row else None

    def check_video_progress(
        self, idempotency_key: str, *, enabled: bool = True
    ) -> dict[str, Any] | None:
        """Recheck a progress reply immediately before delivery; suppress stale ones."""
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                progress = database.execute(
                    "SELECT * FROM video_progress_updates WHERE reply_key=?",
                    (idempotency_key,),
                ).fetchone()
                reply = database.execute(
                    "SELECT status FROM replies WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if (
                    progress is None
                    or reply is None
                    or reply["status"] not in {"queued", "not_submitted", "dispatching"}
                ):
                    database.execute("COMMIT")
                    return None
                reason = None
                deferred = False
                if not enabled:
                    reason = "disabled"
                elif int(progress["suppressed"] or 0):
                    reason = "result_submitted"
                else:
                    try:
                        reason = self._video_progress_stale_reason(
                            database,
                            event_id=str(progress["event_id"]),
                            task_id=str(progress["task_id"]),
                            worker_queue_path=str(progress["worker_queue_path"]),
                            for_enqueue=False,
                        )
                    except (sqlite3.Error, OSError):
                        LOGGER.warning("video progress state unavailable", exc_info=True)
                        reason = "check_failed"
                        deferred = True
                if reason is None:
                    ack = database.execute(
                        "SELECT status FROM replies WHERE idempotency_key=?",
                        (f"video-ack:{progress['event_id']}",),
                    ).fetchone()
                    if ack is not None and ack["status"] in {
                        "queued",
                        "not_submitted",
                        "dispatching",
                    }:
                        reason = "waiting_for_initial_ack"
                        deferred = True
                if reason is None:
                    database.execute("COMMIT")
                    return None
                now = utc_now()
                if deferred:
                    retry_at = (
                        (datetime.now(UTC) + timedelta(seconds=2))
                        .replace(microsecond=0)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                    result = {
                        "success": False,
                        "queued": True,
                        "error": reason,
                        "safe_to_retry": True,
                    }
                    database.execute(
                        """
                        UPDATE replies SET status='not_submitted', next_attempt_at=?,
                            last_error=?, updated_at=?
                        WHERE idempotency_key=?
                        """,
                        (retry_at, reason, now, idempotency_key),
                    )
                else:
                    result = {
                        "success": False,
                        "error": "video_progress_suppressed",
                        "reason": reason,
                    }
                    database.execute(
                        """
                        UPDATE replies SET status='failed', result_json=?, next_attempt_at=NULL,
                            last_error='video_progress_suppressed', updated_at=?
                        WHERE idempotency_key=?
                        """,
                        (json.dumps(result), now, idempotency_key),
                    )
                    LOGGER.info(
                        "suppressed video progress event_id=%s reason=%s",
                        str(progress["event_id"])[:12],
                        reason,
                    )
                database.execute("COMMIT")
                return result
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def suppress_video_progress(self, *, event_id: str, task_id: str) -> None:
        """Prevent progress notices once the worker starts submitting its result."""
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                rows = database.execute(
                    "SELECT reply_key FROM video_progress_updates WHERE event_id=? OR task_id=?",
                    (event_id, task_id),
                ).fetchall()
                if not rows:
                    database.execute(
                        """
                        INSERT INTO video_progress_updates(
                            reply_key, event_id, task_id, worker_queue_path, suppressed
                        ) VALUES (?,?,?,'',1)
                        """,
                        (f"{task_id}{VIDEO_PROGRESS_SUFFIX}", event_id, task_id),
                    )
                result = {
                    "success": False,
                    "error": "video_progress_suppressed",
                    "reason": "result_submitted",
                }
                for row in rows:
                    key = str(row["reply_key"])
                    database.execute(
                        "UPDATE video_progress_updates SET suppressed=1 WHERE reply_key=?",
                        (key,),
                    )
                    database.execute(
                        """
                        UPDATE replies SET status='failed', result_json=?, next_attempt_at=NULL,
                            last_error='video_progress_suppressed', updated_at=?
                        WHERE idempotency_key=? AND status IN ('queued', 'not_submitted')
                        """,
                        (json.dumps(result), utc_now(), key),
                    )
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def claim_video_callback(
        self,
        *,
        idempotency_key: str,
        payload_hash_value: str,
        receiver: str,
        file_id: str,
        caption: str | None,
        filename: str | None,
        task_id: str | None = None,
        sender: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT * FROM video_callbacks WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if row:
                    current = dict(row)
                    if current["payload_hash"] != payload_hash_value:
                        database.execute("COMMIT")
                        return "conflict", current
                    database.execute("COMMIT")
                    return current["status"], current
                database.execute(
                    """
                    INSERT INTO video_callbacks(
                        idempotency_key, payload_hash, receiver, file_id, caption, filename,
                        status, created_at, updated_at, task_id, sender
                    ) VALUES (?,?,?,?,?,?,'queued',?,?,?,?)
                    """,
                    (
                        idempotency_key,
                        payload_hash_value,
                        receiver,
                        file_id,
                        caption,
                        filename,
                        now,
                        now,
                        task_id,
                        sender,
                    ),
                )
                inserted = database.execute(
                    "SELECT * FROM video_callbacks WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                database.execute("COMMIT")
                return "queued", dict(inserted)
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def get_video_callback(self, idempotency_key: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM video_callbacks WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return dict(row) if row else None

    def due_video_callbacks(self, *, limit: int = 3) -> list[dict[str, Any]]:
        now = utc_now()
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT * FROM video_callbacks
                WHERE status IN ('queued', 'not_submitted')
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY created_at
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def has_due_outbound_work(self) -> bool:
        now = utc_now()
        with self.connection() as database:
            reply_row = database.execute(
                """
                SELECT 1 FROM replies
                WHERE status IN ('queued', 'not_submitted')
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            if reply_row is not None:
                return True
            callback_row = database.execute(
                """
                SELECT 1 FROM video_callbacks
                WHERE status IN ('queued', 'not_submitted')
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            return callback_row is not None

    def active_video_callback_file_paths(self) -> list[str]:
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT local_file_path FROM video_callbacks
                WHERE status IN ('queued', 'not_submitted', 'downloading', 'sending')
                  AND local_file_path IS NOT NULL
                  AND local_file_path != ''
                """
            ).fetchall()
        return [str(row["local_file_path"]) for row in rows if row["local_file_path"]]

    def mark_video_callback(
        self,
        idempotency_key: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        retry_at: str | None = None,
        local_file_path: str | None = None,
        remote_file_path: str | None = None,
        clear_local_file_path: bool = False,
        increment_attempt: bool | None = None,
    ) -> dict[str, Any]:
        if status not in CALLBACK_STATUSES:
            raise ValueError("invalid callback status")
        # Intermediate download/send markers must not burn the attempt budget.
        # Only terminal or retryable outcomes count unless callers override.
        if increment_attempt is None:
            increment_attempt = status in {
                "not_submitted",
                "failed",
                "sent",
                "submission_unknown",
            }
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT status FROM video_callbacks WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if row is None:
                    raise KeyError(idempotency_key)
                current = row["status"]
                if current in {"sent", "submission_unknown", "failed"} and status != current:
                    database.execute("COMMIT")
                    stored = self.get_video_callback(idempotency_key)
                    assert stored is not None
                    return stored
                if clear_local_file_path:
                    path_sql = "local_file_path=NULL"
                    path_params: tuple[Any, ...] = ()
                else:
                    path_sql = "local_file_path=COALESCE(?, local_file_path)"
                    path_params = (local_file_path,)
                attempt_sql = (
                    "attempt_count=attempt_count+1" if increment_attempt else "attempt_count=attempt_count"
                )
                database.execute(
                    f"""
                    UPDATE video_callbacks
                    SET status=?, result_json=?, last_error=?, next_attempt_at=?,
                        {path_sql},
                        remote_file_path=COALESCE(?, remote_file_path),
                        {attempt_sql}, updated_at=?
                    WHERE idempotency_key=?
                    """,
                    (
                        status,
                        json.dumps(result, ensure_ascii=False) if result is not None else None,
                        error,
                        retry_at,
                        *path_params,
                        remote_file_path,
                        utc_now(),
                        idempotency_key,
                    ),
                )
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        stored = self.get_video_callback(idempotency_key)
        assert stored is not None
        return stored

    def recover_interrupted_callbacks(self) -> int:
        now = utc_now()
        stale_paths: list[str] = []
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT idempotency_key, status, task_id, local_file_path FROM video_callbacks
                WHERE status IN ('downloading', 'sending')
                """
            ).fetchall()
            if not rows:
                return 0
            for row in rows:
                status = str(row["status"] or "")
                next_status = "queued" if status == "downloading" else "submission_unknown"
                last_error = (
                    "interrupted_download" if status == "downloading" else "interrupted_dispatch"
                )
                # Drop any in-progress path so a partial download cannot be reused.
                local_path = str(row["local_file_path"] or "").strip()
                if local_path and status == "downloading":
                    stale_paths.append(local_path)
                clear_path_sql = (
                    ", local_file_path=NULL" if status == "downloading" else ""
                )
                database.execute(
                    f"""
                    UPDATE video_callbacks
                    SET status=?, last_error=?, updated_at=?{clear_path_sql}
                    WHERE idempotency_key=?
                    """,
                    (next_status, last_error, now, row["idempotency_key"]),
                )
                task_id = str(row["task_id"] or "")
                if task_id:
                    database.execute(
                        """
                        UPDATE task_leases
                        SET reserved=0, updated_at=?
                        WHERE task_id=? AND state IN ('awaiting_option', 'processing')
                        """,
                        (now, task_id),
                    )
        for raw in stale_paths:
            try:
                Path(raw).unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("interrupted callback partial cleanup failed path=%s", raw)
        return len(rows)

    def get_user_quota(self, user_key: str, *, free_limit: int) -> dict[str, Any]:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT * FROM user_video_quota WHERE user_key=?",
                    (user_key,),
                ).fetchone()
                if row is None:
                    database.execute(
                        """
                        INSERT INTO user_video_quota(
                            user_key, free_limit, free_used_count, paid_credits, created_at, updated_at
                        ) VALUES (?,?,0,0,?,?)
                        """,
                        (user_key, free_limit, now, now),
                    )
                    row = database.execute(
                        "SELECT * FROM user_video_quota WHERE user_key=?",
                        (user_key,),
                    ).fetchone()
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        assert row is not None
        return dict(row)

    def consume_user_quota(
        self,
        user_key: str,
        event_id: str,
        *,
        free_limit: int,
    ) -> tuple[str, dict[str, Any], str]:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                existing = database.execute(
                    "SELECT * FROM quota_events WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                row = database.execute(
                    "SELECT * FROM user_video_quota WHERE user_key=?",
                    (user_key,),
                ).fetchone()
                if row is None:
                    database.execute(
                        """
                        INSERT INTO user_video_quota(
                            user_key, free_limit, free_used_count, paid_credits, created_at, updated_at
                        ) VALUES (?,?,0,0,?,?)
                        """,
                        (user_key, free_limit, now, now),
                    )
                    row = database.execute(
                        "SELECT * FROM user_video_quota WHERE user_key=?",
                        (user_key,),
                    ).fetchone()
                assert row is not None
                current = dict(row)
                if existing:
                    database.execute("COMMIT")
                    return "replayed", current, str(existing["source"])
                free_used = int(current["free_used_count"])
                paid = int(current["paid_credits"])
                limit = int(current["free_limit"] or free_limit)
                source = ""
                if free_used < limit:
                    source = "free"
                    database.execute(
                        """
                        UPDATE user_video_quota
                        SET free_used_count=free_used_count+1, updated_at=?
                        WHERE user_key=?
                        """,
                        (now, user_key),
                    )
                elif paid > 0:
                    source = "paid"
                    database.execute(
                        """
                        UPDATE user_video_quota
                        SET paid_credits=paid_credits-1, updated_at=?
                        WHERE user_key=?
                        """,
                        (now, user_key),
                    )
                else:
                    database.execute("COMMIT")
                    return "exhausted", current, "exhausted"
                database.execute(
                    """
                    INSERT INTO quota_events(event_id, user_key, source, created_at)
                    VALUES (?,?,?,?)
                    """,
                    (event_id, user_key, source, now),
                )
                updated = database.execute(
                    "SELECT * FROM user_video_quota WHERE user_key=?",
                    (user_key,),
                ).fetchone()
                database.execute("COMMIT")
                assert updated is not None
                return "consumed", dict(updated), source
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def grant_paid_credits(
        self,
        user_key: str,
        credits: int,
        *,
        free_limit: int,
        reason: str,
    ) -> dict[str, Any]:
        _ = reason
        self.get_user_quota(user_key, free_limit=free_limit)
        now = utc_now()
        with self.connection() as database:
            database.execute(
                """
                UPDATE user_video_quota
                SET paid_credits=paid_credits+?, updated_at=?
                WHERE user_key=?
                """,
                (max(int(credits), 0), now, user_key),
            )
        return self.get_user_quota(user_key, free_limit=free_limit)

    def reset_user_quota(self, user_key: str, *, free_limit: int) -> dict[str, Any]:
        now = utc_now()
        with self.connection() as database:
            database.execute(
                """
                INSERT INTO user_video_quota(
                    user_key, free_limit, free_used_count, paid_credits, created_at, updated_at
                ) VALUES (?,?,0,0,?,?)
                ON CONFLICT(user_key) DO UPDATE SET
                    free_limit=excluded.free_limit,
                    free_used_count=0,
                    paid_credits=0,
                    updated_at=excluded.updated_at
                """,
                (user_key, free_limit, now, now),
            )
        return self.get_user_quota(user_key, free_limit=free_limit)

    def open_video_session(
        self,
        *,
        chat_name: str,
        sender: str,
        event_id: str,
        ttl_seconds: int,
    ) -> None:
        now = datetime.now(UTC)
        expires = (now + timedelta(seconds=max(ttl_seconds, 60))).replace(microsecond=0)
        stamp = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        session_key = event_id or f"{chat_name}\0{sender}"
        with self.connection() as database:
            database.execute(
                """
                INSERT INTO video_sessions(
                    session_key, chat_name, sender, event_id, status, expires_at, created_at, updated_at
                ) VALUES (?,?,?,?, 'active', ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    chat_name=excluded.chat_name,
                    sender=excluded.sender,
                    event_id=excluded.event_id,
                    status='active',
                    expires_at=excluded.expires_at,
                    updated_at=excluded.updated_at
                """,
                (
                    session_key,
                    chat_name,
                    sender,
                    event_id,
                    expires.isoformat().replace("+00:00", "Z"),
                    stamp,
                    stamp,
                ),
            )

    def get_active_video_session(self, *, chat_name: str, sender: str) -> dict[str, Any] | None:
        now = utc_now()
        with self.connection() as database:
            row = database.execute(
                """
                SELECT * FROM video_sessions
                WHERE chat_name=? AND sender=? AND status='active' AND expires_at > ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (chat_name, sender, now),
            ).fetchone()
        if row is None:
            return None
        return dict(row)

    def get_video_session_by_event(self, event_id: str) -> dict[str, Any] | None:
        now = utc_now()
        with self.connection() as database:
            row = database.execute(
                """
                SELECT * FROM video_sessions
                WHERE event_id=? AND status='active' AND expires_at > ?
                """,
                (event_id, now),
            ).fetchone()
        return dict(row) if row else None

    def has_active_video_session(self, *, chat_name: str, sender: str) -> bool:
        return self.get_active_video_session(chat_name=chat_name, sender=sender) is not None

    def close_video_session_for_task(self, task_id: str) -> None:
        task = self.get_task_lease(task_id)
        if task is None:
            return
        self.close_video_session_for_event(str(task["event_id"]))

    def close_video_session_for_event(self, event_id: str) -> None:
        if not event_id:
            return
        with self.connection() as database:
            database.execute(
                """
                UPDATE video_sessions
                SET status='closed', updated_at=?
                WHERE event_id=? AND status='active'
                """,
                (utc_now(), event_id),
            )

    def close_video_sessions_for_chat(self, chat_name: str) -> None:
        with self.connection() as database:
            database.execute(
                """
                UPDATE video_sessions
                SET status='closed', updated_at=?
                WHERE chat_name=? AND status='active'
                """,
                (utc_now(), chat_name),
            )

    def close_video_session(self, *, chat_name: str, sender: str) -> None:
        session_key = f"{chat_name}\0{sender}"
        with self.connection() as database:
            database.execute(
                """
                UPDATE video_sessions
                SET status='closed', updated_at=?
                WHERE session_key=? AND status='active'
                """,
                (utc_now(), session_key),
            )

    def issued_lease_token(self, task_id: str) -> str | None:
        return self._issued_lease_tokens.get(task_id)

    def forget_issued_lease_token(self, task_id: str) -> None:
        self._issued_lease_tokens.pop(task_id, None)

    def _remember_lease_token(self, task_id: str, token: str) -> None:
        self._issued_lease_tokens[task_id] = token

    def get_task_lease(self, task_id: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM task_leases WHERE task_id=?",
                (task_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_task_lease_by_event(self, event_id: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM task_leases WHERE event_id=?",
                (event_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_task_lease_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM task_leases WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
        return dict(row) if row else None

    def get_latest_task_lease(self, *, chat_name: str, sender: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                """
                SELECT * FROM task_leases
                WHERE chat_name=? AND sender=?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (chat_name, sender),
            ).fetchone()
        return dict(row) if row else None

    def get_active_task_lease(self, *, chat_name: str, sender: str) -> dict[str, Any] | None:
        now = utc_now()
        placeholders = ",".join("?" for _ in ACTIVE_TASK_LEASE_STATES)
        with self.connection() as database:
            row = database.execute(
                f"""
                SELECT * FROM task_leases
                WHERE chat_name=? AND sender=?
                  AND state IN ({placeholders})
                  AND expires_at > ?
                  AND uses_count < max_uses
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (chat_name, sender, *ACTIVE_TASK_LEASE_STATES, now),
            ).fetchone()
        return dict(row) if row else None

    def expire_stale_task_leases(self) -> int:
        now = utc_now()
        placeholders = ",".join("?" for _ in ACTIVE_TASK_LEASE_STATES)
        with self.connection() as database:
            rows = database.execute(
                f"""
                SELECT task_id, chat_name, sender, event_id FROM task_leases
                WHERE state IN ({placeholders})
                  AND expires_at <= ?
                """,
                (*ACTIVE_TASK_LEASE_STATES, now),
            ).fetchall()
            if not rows:
                return 0
            database.execute(
                f"""
                UPDATE task_leases
                SET state='expired', reserved=0, updated_at=?
                WHERE state IN ({placeholders})
                  AND expires_at <= ?
                """,
                (now, *ACTIVE_TASK_LEASE_STATES, now),
            )
        for row in rows:
            event_id = str(row["event_id"] or "")
            if event_id:
                self.close_video_session_for_event(event_id)
            else:
                self.close_video_session(chat_name=str(row["chat_name"]), sender=str(row["sender"]))
            self.forget_issued_lease_token(str(row["task_id"]))
        return len(rows)

    def expire_task_lease(self, task_id: str, *, reason: str) -> dict[str, Any] | None:
        _ = reason
        now = utc_now()
        with self.connection() as database:
            database.execute(
                """
                UPDATE task_leases
                SET state='expired', reserved=0, updated_at=?
                WHERE task_id=? AND state IN ('awaiting_option', 'processing')
                """,
                (now, task_id),
            )
        self.forget_issued_lease_token(task_id)
        return self.get_task_lease(task_id)

    def complete_active_task_leases_for_chat(self, chat_name: str) -> None:
        now = utc_now()
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT task_id FROM task_leases
                WHERE chat_name=? AND state IN ('awaiting_option', 'processing')
                """,
                (chat_name,),
            ).fetchall()
            database.execute(
                """
                UPDATE task_leases
                SET state='completed', reserved=0, uses_count=CASE
                        WHEN uses_count < max_uses THEN max_uses ELSE uses_count
                    END,
                    consumed_at=COALESCE(consumed_at, ?),
                    updated_at=?
                WHERE chat_name=? AND state IN ('awaiting_option', 'processing')
                """,
                (now, now, chat_name),
            )
        for row in rows:
            self.forget_issued_lease_token(str(row["task_id"]))

    def issue_task_lease(
        self,
        *,
        chat_name: str,
        sender: str,
        event_id: str,
        ttl_seconds: int,
        max_turns: int,
        state: str,
        replace_existing: bool = False,
    ) -> tuple[dict[str, Any], str]:
        if state not in TASK_LEASE_STATES:
            raise ValueError("invalid task lease state")
        existing = self.get_task_lease_by_event(event_id)
        if existing is not None and not replace_existing:
            token = self.issued_lease_token(str(existing["task_id"]))
            if token is None and str(existing["state"]) in ACTIVE_TASK_LEASE_STATES:
                rotated, token = self.rotate_task_lease_token(str(existing["task_id"]))
                return rotated, token
            return existing, token or ""
        token = generate_lease_token()
        token_hash = hash_lease_token(token)
        now_dt = datetime.now(UTC)
        stamp = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        expires = (
            (now_dt + timedelta(seconds=max(int(ttl_seconds), 60)))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        task_id = hashlib.sha256(f"{event_id}\0{stamp}\0{token_hash}".encode()).hexdigest()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                if replace_existing:
                    database.execute(
                        """
                        UPDATE task_leases
                        SET state='expired', reserved=0, updated_at=?
                        WHERE chat_name=? AND sender=?
                          AND state IN ('awaiting_option', 'processing')
                        """,
                        (stamp, chat_name, sender),
                    )
                    if existing is not None:
                        database.execute(
                            "DELETE FROM task_leases WHERE event_id=?",
                            (event_id,),
                        )
                database.execute(
                    """
                    INSERT INTO task_leases(
                        task_id, chat_name, sender, event_id, token_hash, max_uses, uses_count,
                        reserved, expires_at, state, turn_count, max_turns, created_at, updated_at
                    ) VALUES (?,?,?,?,?,1,0,0,?,?,0,?,?,?)
                    """,
                    (
                        task_id,
                        chat_name,
                        sender,
                        event_id,
                        token_hash,
                        expires,
                        state,
                        max(int(max_turns), 0),
                        stamp,
                        stamp,
                    ),
                )
                row = database.execute(
                    "SELECT * FROM task_leases WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        assert row is not None
        self._remember_lease_token(task_id, token)
        return dict(row), token

    def rotate_task_lease_token(self, task_id: str) -> tuple[dict[str, Any], str]:
        token = generate_lease_token()
        token_hash = hash_lease_token(token)
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT * FROM task_leases WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    database.execute("COMMIT")
                    raise KeyError(task_id)
                current = dict(row)
                if current["state"] not in ACTIVE_TASK_LEASE_STATES:
                    database.execute("COMMIT")
                    return current, ""
                database.execute(
                    """
                    UPDATE task_leases
                    SET token_hash=?, reserved=0, updated_at=?
                    WHERE task_id=?
                    """,
                    (token_hash, now, task_id),
                )
                updated = database.execute(
                    "SELECT * FROM task_leases WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        assert updated is not None
        self._remember_lease_token(task_id, token)
        return dict(updated), token

    def promote_task_lease_to_processing(self, event_id: str) -> dict[str, Any] | None:
        now = utc_now()
        with self.connection() as database:
            database.execute(
                """
                UPDATE task_leases
                SET state='processing', updated_at=?
                WHERE event_id=? AND state='awaiting_option'
                """,
                (now, event_id),
            )
        return self.get_task_lease_by_event(event_id)

    def record_task_follow_up(self, task_id: str, *, event_id: str) -> dict[str, Any]:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT * FROM task_leases WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    database.execute("COMMIT")
                    raise KeyError(task_id)
                current = dict(row)
                if str(current.get("last_turn_event_id") or "") == event_id:
                    database.execute("COMMIT")
                    return current
                next_state = (
                    "processing" if current["state"] == "awaiting_option" else current["state"]
                )
                database.execute(
                    """
                    UPDATE task_leases
                    SET turn_count=turn_count+1, state=?, last_turn_event_id=?, updated_at=?
                    WHERE task_id=?
                    """,
                    (next_state, event_id, now, task_id),
                )
                updated = database.execute(
                    "SELECT * FROM task_leases WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        assert updated is not None
        return dict(updated)

    def reserve_task_lease(
        self,
        token_hash: str,
        *,
        idempotency_key: str,
    ) -> tuple[str, dict[str, Any] | None]:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT * FROM task_leases WHERE token_hash=?",
                    (token_hash,),
                ).fetchone()
                if row is None:
                    database.execute("COMMIT")
                    return "missing", None
                current = dict(row)
                if (
                    current["state"] == "completed"
                    and str(current.get("consumed_idempotency_key") or "") == idempotency_key
                ):
                    database.execute("COMMIT")
                    return "replay", current
                if (
                    str(current["expires_at"]) <= now
                    or current["state"] in {"completed", "expired"}
                    or int(current["uses_count"]) >= int(current["max_uses"])
                ):
                    expired_now = (
                        current["state"] in ACTIVE_TASK_LEASE_STATES
                        and str(current["expires_at"]) <= now
                    )
                    if expired_now:
                        database.execute(
                            """
                            UPDATE task_leases
                            SET state='expired', reserved=0, updated_at=?
                            WHERE task_id=?
                            """,
                            (now, current["task_id"]),
                        )
                        current["state"] = "expired"
                    database.execute("COMMIT")
                    return "expired", current
                if int(current["reserved"] or 0):
                    database.execute("COMMIT")
                    return "busy", current
                database.execute(
                    """
                    UPDATE task_leases
                    SET reserved=1, updated_at=?
                    WHERE task_id=? AND reserved=0
                    """,
                    (now, current["task_id"]),
                )
                updated = database.execute(
                    "SELECT * FROM task_leases WHERE task_id=?",
                    (current["task_id"],),
                ).fetchone()
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        return "reserved", dict(updated) if updated else current

    def release_task_lease_reservation(self, task_id: str) -> None:
        with self.connection() as database:
            database.execute(
                """
                UPDATE task_leases
                SET reserved=0, updated_at=?
                WHERE task_id=? AND state IN ('awaiting_option', 'processing')
                """,
                (utc_now(), task_id),
            )

    def consume_task_lease(self, task_id: str, *, idempotency_key: str) -> dict[str, Any] | None:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                row = database.execute(
                    "SELECT * FROM task_leases WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    database.execute("COMMIT")
                    return None
                current = dict(row)
                if current["state"] == "completed":
                    if not current.get("consumed_idempotency_key"):
                        database.execute(
                            """
                            UPDATE task_leases
                            SET consumed_idempotency_key=?, reserved=0, updated_at=?
                            WHERE task_id=?
                            """,
                            (idempotency_key, now, task_id),
                        )
                    database.execute("COMMIT")
                else:
                    database.execute(
                        """
                        UPDATE task_leases
                        SET uses_count=uses_count+1,
                            reserved=0,
                            state='completed',
                            consumed_at=?,
                            consumed_idempotency_key=?,
                            updated_at=?
                        WHERE task_id=?
                        """,
                        (now, idempotency_key, now, task_id),
                    )
                    database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        self.forget_issued_lease_token(task_id)
        return self.get_task_lease(task_id)

    def companion_allowed(
        self,
        chat_name: str,
        *,
        cooldown_seconds: int,
        hourly_limit: int,
    ) -> bool:
        now = datetime.now(UTC)
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM companion_state WHERE chat_name=?",
                (chat_name,),
            ).fetchone()
        if row is None:
            return True
        last_reply_at = str(row["last_reply_at"] or "")
        if last_reply_at:
            try:
                last = datetime.fromisoformat(last_reply_at.replace("Z", "+00:00"))
            except ValueError:
                last = None
            if last is not None and (now - last).total_seconds() < cooldown_seconds:
                return False
        window_start = str(row["hour_window_start"] or "")
        hour_count = int(row["hour_count"] or 0)
        if window_start:
            try:
                started = datetime.fromisoformat(window_start.replace("Z", "+00:00"))
            except ValueError:
                started = now
            if (now - started).total_seconds() < 3600 and hour_count >= hourly_limit:
                return False
        return True

    def record_companion_reply(self, chat_name: str, text: str) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        stamp = now.isoformat().replace("+00:00", "Z")
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM companion_state WHERE chat_name=?",
                (chat_name,),
            ).fetchone()
            hour_count = 1
            window_start = stamp
            if row is not None:
                previous_start = str(row["hour_window_start"] or "")
                try:
                    started = datetime.fromisoformat(previous_start.replace("Z", "+00:00"))
                except ValueError:
                    started = now
                if (now - started).total_seconds() < 3600:
                    hour_count = int(row["hour_count"] or 0) + 1
                    window_start = previous_start or stamp
            database.execute(
                """
                INSERT INTO companion_state(
                    chat_name, last_reply_at, last_reply_text, hour_window_start, hour_count
                ) VALUES (?,?,?,?,?)
                ON CONFLICT(chat_name) DO UPDATE SET
                    last_reply_at=excluded.last_reply_at,
                    last_reply_text=excluded.last_reply_text,
                    hour_window_start=excluded.hour_window_start,
                    hour_count=excluded.hour_count
                """,
                (chat_name, stamp, text, window_start, hour_count),
            )

    def last_companion_reply(self, chat_name: str) -> str:
        with self.connection() as database:
            row = database.execute(
                "SELECT last_reply_text FROM companion_state WHERE chat_name=?",
                (chat_name,),
            ).fetchone()
        if row is None:
            return ""
        return str(row["last_reply_text"] or "")

    def get_visual_snapshot(self, chat_name: str) -> list[dict[str, Any]]:
        folded = _chat_open_key(chat_name)
        keys = [folded] if folded else []
        if chat_name and chat_name not in keys:
            keys.append(chat_name)
        row = None
        with self.connection() as database:
            for key in keys:
                row = database.execute(
                    "SELECT bubbles_json FROM chat_visual_snapshots WHERE chat_name=?",
                    (key,),
                ).fetchone()
                if row is not None:
                    break
        if row is None:
            return []
        try:
            payload = json.loads(row["bubbles_json"])
        except (TypeError, json.JSONDecodeError):
            return []
        if not isinstance(payload, list):
            return []
        return [item for item in payload if isinstance(item, dict)]

    def set_visual_snapshot(self, chat_name: str, bubbles: list[dict[str, Any]]) -> None:
        folded = _chat_open_key(chat_name)
        with self.connection() as database:
            database.execute(
                """
                INSERT INTO chat_visual_snapshots(chat_name, bubbles_json, updated_at)
                VALUES (?,?,?)
                ON CONFLICT(chat_name) DO UPDATE SET
                    bubbles_json=excluded.bubbles_json,
                    updated_at=excluded.updated_at
                """,
                (folded, json.dumps(bubbles, ensure_ascii=False), utc_now()),
            )
            if chat_name and chat_name != folded:
                database.execute(
                    "DELETE FROM chat_visual_snapshots WHERE chat_name=?",
                    (chat_name,),
                )

    def get_visual_history(self, chat_name: str) -> list[dict[str, Any]]:
        with self.connection() as database:
            row = database.execute(
                "SELECT bubbles_json FROM chat_visual_history WHERE chat_name=?",
                (_chat_open_key(chat_name),),
            ).fetchone()
        if row is None:
            return []
        try:
            payload = json.loads(row["bubbles_json"])
        except (TypeError, json.JSONDecodeError):
            return []
        if not isinstance(payload, list):
            return []
        return [item for item in payload if isinstance(item, dict)]

    def append_visual_history(self, chat_name: str, bubbles: list[dict[str, Any]]) -> None:
        history = self.get_visual_history(chat_name)
        current_keys = {
            (
                str(item.get("message_type") or "text"),
                str(item.get("text") or ""),
            )
            for item in bubbles
        }
        retained = [
            item
            for item in history
            if (
                str(item.get("message_type") or "text"),
                str(item.get("text") or ""),
            )
            not in current_keys
        ]
        trimmed = (retained + bubbles)[-VISUAL_HISTORY_LIMIT:]
        with self.connection() as database:
            database.execute(
                """
                INSERT INTO chat_visual_history(chat_name, bubbles_json, updated_at)
                VALUES (?,?,?)
                ON CONFLICT(chat_name) DO UPDATE SET
                    bubbles_json=excluded.bubbles_json,
                    updated_at=excluded.updated_at
                """,
                (_chat_open_key(chat_name), json.dumps(trimmed, ensure_ascii=False), utc_now()),
            )

    def pair_group_video_with_mention(
        self,
        *,
        video_event_id: str,
        mention_event_id: str,
        paired_text: str,
    ) -> None:
        now = utc_now()
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                database.execute(
                    """
                    UPDATE inbound_events
                    SET delivery_status='pending_export',
                        paired_text=?,
                        paired_event_id=?,
                        mentioned_bot=1,
                        last_error=NULL,
                        updated_at=?
                    WHERE event_id=?
                    """,
                    (paired_text, mention_event_id, now, video_event_id),
                )
                database.execute(
                    """
                    UPDATE inbound_events
                    SET delivery_status=CASE
                            WHEN delivery_status='delivered' THEN 'delivered'
                            ELSE 'consumed'
                        END,
                        paired_event_id=?,
                        last_error=CASE
                            WHEN delivery_status='delivered' THEN last_error
                            ELSE 'paired_with_video'
                        END,
                        updated_at=?
                    WHERE event_id=?
                    """,
                    (video_event_id, now, mention_event_id),
                )
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def consume_recent_pre_video_texts(
        self,
        *,
        chat_name: str,
        sender: str,
        video_event_id: str,
        video_received_at: str,
        window_seconds: int,
        is_group: bool,
    ) -> str:
        video_time = parse_received_at(video_received_at)
        pending = self.pending_inbound_texts(chat_name=chat_name, sender=sender)
        selected: list[dict[str, Any]] = []
        for row in pending:
            if is_group and not bool(row.get("mentioned_bot")):
                continue
            text_time = parse_received_at(str(row.get("received_at") or ""))
            if video_time is not None and text_time is not None:
                delta = (video_time - text_time).total_seconds()
                if delta < 0 or delta > window_seconds:
                    continue
            elif not received_at_strictly_before(
                str(row.get("received_at") or ""), video_received_at
            ):
                continue
            selected.append(row)
        if not selected:
            return ""
        combined = coalesce_pending_text_rows(selected)
        paired_text = str(combined.get("text") or "").strip()
        current = self.get_inbound(video_event_id) or {}
        existing = str(current.get("paired_text") or "").strip()
        merged = "\n".join(part for part in (existing, paired_text) if part)
        self.update_inbound(video_event_id, paired_text=merged or None)
        for row in selected:
            self.update_inbound(
                str(row["event_id"]),
                delivery_status="consumed",
                paired_event_id=video_event_id,
                last_error="paired_with_video",
            )
        return merged

    def _text_event_already_independently_handled(
        self,
        database: sqlite3.Connection,
        *,
        row: dict[str, Any],
        chat_name: str,
        exclude_video_event_id: str = "",
    ) -> bool:
        event_id = str(row.get("event_id") or "").strip()
        if not event_id:
            return False
        direct_reply = database.execute(
            """
            SELECT 1 FROM replies
            WHERE idempotency_key IN (?, ?)
              AND status IN ('queued', 'dispatching', 'sent', 'submission_unknown')
            LIMIT 1
            """,
            (f"companion:{event_id}", f"cancel:{event_id}"),
        ).fetchone()
        if direct_reply is not None:
            return True
        lease_turn = database.execute(
            """
            SELECT 1 FROM task_leases
            WHERE last_turn_event_id=?
            LIMIT 1
            """,
            (event_id,),
        ).fetchone()
        if lease_turn is not None:
            return True
        if str(row.get("last_error") or "").strip() == "group_companion_disabled":
            return False
        created_at = str(row.get("created_at") or "").strip()
        if created_at and chat_name:
            exclude_ack = f"video-ack:{exclude_video_event_id}" if exclude_video_event_id else ""
            subsequent_reply = database.execute(
                """
                SELECT 1 FROM replies
                WHERE receiver=?
                  AND status IN ('sent', 'dispatching', 'submission_unknown')
                  AND created_at >= ?
                  AND idempotency_key != ?
                  AND idempotency_key NOT IN (SELECT reply_key FROM video_progress_updates)
                LIMIT 1
                """,
                (chat_name, created_at, exclude_ack),
            ).fetchone()
            if subsequent_reply is not None:
                return True
        return False

    def recent_delivered_unpaired_group_mentions(
        self,
        *,
        chat_name: str,
        sender: str,
        before_event_id: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT rowid AS inbound_rowid, * FROM inbound_events
                WHERE chat_name=? AND sender=? AND is_group=1
                  AND event_id != ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (chat_name, sender, before_event_id, max(int(limit), 1)),
            ).fetchall()
            for raw in rows:
                row = dict(raw)
                if str(row.get("message_type") or "") == "video":
                    break
                if str(row.get("message_type") or "") != "text":
                    continue
                if not bool(row.get("mentioned_bot")):
                    continue
                if str(row.get("delivery_status") or "") != "delivered":
                    continue
                if str(row.get("paired_event_id") or "").strip():
                    continue
                if str(
                    row.get("last_error") or ""
                ).strip() != "group_companion_disabled" and not is_backfill_instruction_text(
                    str(row.get("text") or "")
                ):
                    continue
                if self._text_event_already_independently_handled(
                    database,
                    row=row,
                    chat_name=chat_name,
                    exclude_video_event_id=before_event_id,
                ):
                    continue
                candidates.append(row)
        return candidates

    def backfill_recent_delivered_pre_video_text(
        self,
        *,
        chat_name: str,
        sender: str,
        video_event_id: str,
        video_received_at: str,
        window_seconds: int,
        is_group: bool,
    ) -> str:
        current = self.get_inbound(video_event_id) or {}
        if str(current.get("paired_text") or "").strip():
            return ""
        video_time = parse_received_at(video_received_at) or parse_received_at(
            str(current.get("created_at") or "")
        )
        matched: dict[str, Any] | None = None
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT rowid AS inbound_rowid, * FROM inbound_events
                WHERE chat_name=? AND sender=? AND event_id != ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 25
                """,
                (chat_name, sender, video_event_id),
            ).fetchall()
            for raw in rows:
                row = dict(raw)
                msg_type = str(row.get("message_type") or "")
                row_time = parse_received_at(
                    str(row.get("received_at") or "")
                ) or parse_received_at(str(row.get("created_at") or ""))
                if video_time is not None and row_time is not None:
                    delta = (video_time - row_time).total_seconds()
                    if delta < 0:
                        continue
                    if delta > window_seconds:
                        if msg_type == "video":
                            break
                        continue
                elif not received_at_strictly_before(
                    str(row.get("received_at") or ""), video_received_at
                ):
                    continue
                # Never look past an earlier video from the same sender in the same chat.
                if msg_type == "video":
                    break
                if msg_type != "text":
                    continue
                if str(row.get("delivery_status") or "") != "delivered":
                    continue
                if is_group and not bool(row.get("mentioned_bot")):
                    continue
                if str(row.get("paired_event_id") or "").strip():
                    continue
                text = str(row.get("text") or "").strip()
                if not is_backfill_instruction_text(text):
                    continue
                if self._text_event_already_independently_handled(
                    database,
                    row=row,
                    chat_name=chat_name,
                    exclude_video_event_id=video_event_id,
                ):
                    continue
                matched = row
                break
        if matched is None:
            return ""
        paired_text = str(matched.get("text") or "").strip()
        matched_id = str(matched["event_id"])
        self.update_inbound(
            video_event_id,
            paired_text=paired_text,
            paired_event_id=matched_id,
        )
        self.update_inbound(
            matched_id,
            paired_event_id=video_event_id,
        )
        return paired_text

    def _matching_chat_open_rows(
        self,
        database: sqlite3.Connection,
        chat_name: str,
    ) -> list[dict[str, Any]]:
        key = _chat_open_key(chat_name)
        rows = database.execute("SELECT * FROM chat_open_failures").fetchall()
        return [dict(row) for row in rows if _chat_open_key(str(row["chat_name"])) == key]

    def _normalize_chat_open_failure_rows(
        self,
        database: sqlite3.Connection,
        chat_name: str,
    ) -> dict[str, Any] | None:
        matches = self._matching_chat_open_rows(database, chat_name)
        if not matches:
            return None
        key = _chat_open_key(chat_name)
        fail_count = max(int(row.get("fail_count") or 0) for row in matches)
        next_attempt = max((str(row.get("next_attempt_at") or "") for row in matches), default="")
        latest = max(matches, key=lambda row: str(row.get("updated_at") or ""))
        last_error = str(latest.get("last_error") or "") or None
        updated_at = str(latest.get("updated_at") or utc_now())
        for row in matches:
            stored = str(row["chat_name"])
            if stored != key:
                database.execute("DELETE FROM chat_open_failures WHERE chat_name=?", (stored,))
        database.execute(
            """
            INSERT INTO chat_open_failures(
                chat_name, fail_count, next_attempt_at, last_error, updated_at
            ) VALUES (?,?,?,?,?)
            ON CONFLICT(chat_name) DO UPDATE SET
                fail_count=excluded.fail_count,
                next_attempt_at=excluded.next_attempt_at,
                last_error=excluded.last_error,
                updated_at=excluded.updated_at
            """,
            (key, fail_count, next_attempt or None, last_error, updated_at),
        )
        stored = database.execute(
            "SELECT * FROM chat_open_failures WHERE chat_name=?",
            (key,),
        ).fetchone()
        return dict(stored) if stored is not None else None

    def chat_open_allowed(self, chat_name: str, *, now: datetime | None = None) -> bool:
        stamp = (now or datetime.now(UTC)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with self.connection() as database:
            row = self._normalize_chat_open_failure_rows(database, chat_name)
        if row is None:
            return True
        next_attempt = str(row["next_attempt_at"] or "")
        return not next_attempt or next_attempt <= stamp

    def record_chat_open_failure(
        self,
        chat_name: str,
        *,
        reason: str,
        now: datetime | None = None,
    ) -> str:
        current = now or datetime.now(UTC)
        key = _chat_open_key(chat_name)
        with self.connection() as database:
            row = self._normalize_chat_open_failure_rows(database, chat_name)
            fail_count = int(row["fail_count"] or 0) + 1 if row is not None else 1
            index = min(fail_count, len(CHAT_OPEN_BACKOFF_SECONDS)) - 1
            retry_at = (
                (current + timedelta(seconds=CHAT_OPEN_BACKOFF_SECONDS[index]))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            stamp = current.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            database.execute(
                """
                INSERT INTO chat_open_failures(
                    chat_name, fail_count, next_attempt_at, last_error, updated_at
                ) VALUES (?,?,?,?,?)
                ON CONFLICT(chat_name) DO UPDATE SET
                    fail_count=excluded.fail_count,
                    next_attempt_at=excluded.next_attempt_at,
                    last_error=excluded.last_error,
                    updated_at=excluded.updated_at
                """,
                (key, fail_count, retry_at, reason, stamp),
            )
        return retry_at

    def record_chat_open_success(self, chat_name: str) -> None:
        with self.connection() as database:
            for row in self._matching_chat_open_rows(database, chat_name):
                database.execute(
                    "DELETE FROM chat_open_failures WHERE chat_name=?",
                    (str(row["chat_name"]),),
                )

    def append_companion_history(self, context_key: str, *, role: str, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        with self.connection() as database:
            database.execute(
                """
                INSERT INTO companion_history(context_key, role, text, created_at)
                VALUES (?,?,?,?)
                """,
                (context_key, role, cleaned[:500], utc_now()),
            )
            rows = database.execute(
                """
                SELECT id FROM companion_history
                WHERE context_key=?
                ORDER BY id DESC
                """,
                (context_key,),
            ).fetchall()
            extra = [int(row["id"]) for row in rows[COMPANION_HISTORY_TURNS * 2 :]]
            if extra:
                placeholders = ",".join("?" for _ in extra)
                database.execute(
                    f"DELETE FROM companion_history WHERE id IN ({placeholders})",
                    extra,
                )

    def companion_history(self, context_key: str) -> list[dict[str, str]]:
        with self.connection() as database:
            rows = database.execute(
                """
                SELECT role, text FROM companion_history
                WHERE context_key=?
                ORDER BY id ASC
                """,
                (context_key,),
            ).fetchall()
        history = [{"role": str(row["role"]), "text": str(row["text"])} for row in rows]
        return history[-(COMPANION_HISTORY_TURNS * 2) :]
