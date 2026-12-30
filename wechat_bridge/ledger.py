"""Durable inbound event ledger and generic reply queue. Deduped, never double-delivered."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

INBOUND_STATUSES = {
    "pending_pair",
    "pending_export",
    "pending_upload",
    "pending_webhook",
    "delivering",
    "delivered",
    "failed",
    "ignored",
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
SENT_REPLY_ECHO_STATUSES = ("sent", "dispatching", "submission_unknown")


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def video_export_backoff_seconds(attempt_count: int) -> int:
    index = min(max(int(attempt_count), 1), len(VIDEO_EXPORT_RETRY_BACKOFF_SECONDS)) - 1
    return VIDEO_EXPORT_RETRY_BACKOFF_SECONDS[index]


def video_export_retry_at(attempt_count: int, *, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)) + timedelta(
        seconds=video_export_backoff_seconds(attempt_count)
    )
    return stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")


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


def event_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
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
        "is_group": bool(_row_value(row, "is_group")),
        "mentioned_bot": bool(_row_value(row, "mentioned_bot")),
        "paired_text": _row_value(row, "paired_text"),
    }


class BridgeLedger:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise RuntimeError("bridge ledger path must be absolute")
        self.path.parent.mkdir(parents=True, exist_ok=True)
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
                    paired_event_id TEXT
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
                """
            )
            self._ensure_inbound_columns(database)
        os.chmod(self.path, 0o600)

    def _ensure_inbound_columns(self, database: sqlite3.Connection) -> None:
        existing = {row[1] for row in database.execute("PRAGMA table_info(inbound_events)")}
        additions = {
            "is_group": "INTEGER NOT NULL DEFAULT 0",
            "mentioned_bot": "INTEGER NOT NULL DEFAULT 0",
            "paired_text": "TEXT",
            "paired_event_id": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in existing:
                database.execute(f"ALTER TABLE inbound_events ADD COLUMN {name} {declaration}")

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
                        is_group, mentioned_bot, paired_text, paired_event_id
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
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
                  AND delivery_status NOT IN ('ignored', 'failed')
                ORDER BY created_at
                """,
                (chat_name, sender),
            ).fetchall()
        return [dict(row) for row in rows]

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
