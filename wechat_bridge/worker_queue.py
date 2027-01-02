"""Independent Astra worker queue with atomic claim-by-task_id.

The queue lives in its own SQLite file. Runtime auto-enqueue stays off unless
``WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED`` is true; the env helpers below remain
the compatibility surface used by HTTP gating and older callers.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from wechat_bridge.ledger import VIDEO_PROGRESS_SUFFIX, BridgeLedger
from wechat_bridge.outbound import VIDEO_PROGRESS_REPLY, format_group_reply_text
from wechat_bridge.quota import normalize_user_key
from wechat_bridge.replies import ReplyService
from wechat_bridge.settings import WorkerWakeTarget, video_progress_updates_enabled
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.webhook import WebhookError, deliver_with_retry

LOGGER = logging.getLogger(__name__)

WORKER_QUEUE_STATUSES = frozenset({"queued", "claimed", "processing", "done", "failed"})
ACTIVE_CLAIM_STATUSES = frozenset({"claimed", "processing"})
ASTRA_EVENT_TYPES = frozenset({"video_task_created", "video_follow_up"})
DEFAULT_CLAIM_TTL_SECONDS = 300
MIN_CLAIM_TTL_SECONDS = 30
MAX_CLAIM_TTL_SECONDS = 3600
WORKER_QUEUE_WAKE_EVENT_TYPE = "worker_queue_wake"
WORKER_QUEUE_WAKE_MESSAGE_TYPE = "system_wake"
WAKE_WEBHOOK_TIMEOUT_SECONDS = 3.0
WAKE_WEBHOOK_ATTEMPTS = 1
WAKE_PAYLOAD_FORBIDDEN_FIELDS = frozenset(
    {
        "google_drive_file_id",
        "google_drive_web_view_link",
        "drive_filename",
        "callback_url",
        "callback_path",
        "text",
        "paired_text",
        "chat_name",
        "sender",
        "local_file_path",
        "task_lease_token",
    }
)


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return min(max(value, minimum), maximum)


def worker_dispatch_enabled() -> bool:
    """Worker dispatch stays off unless the operator sets the flag."""
    return _env_bool("WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED", False)


def is_video_progress_task(row: dict[str, Any]) -> bool:
    """Original video pipeline tasks only; text follow-ups never notify."""
    event_type = str(row.get("event_type") or "").strip()
    message_type = str(row.get("message_type") or "").strip()
    return (event_type == "video_task_created" and message_type in {"", "video"}) or (
        not event_type and message_type == "video"
    )


def worker_claim_ttl_seconds() -> int:
    return _env_int(
        "WECHAT_BRIDGE_WORKER_CLAIM_TTL_SECONDS",
        DEFAULT_CLAIM_TTL_SECONDS,
        minimum=MIN_CLAIM_TTL_SECONDS,
        maximum=MAX_CLAIM_TTL_SECONDS,
    )


def default_worker_queue_path(ledger_path: Path | None = None) -> Path:
    configured = _env("WECHAT_BRIDGE_WORKER_QUEUE_PATH")
    if configured:
        return Path(configured)
    if ledger_path is not None:
        return Path(ledger_path).with_name("worker_queue.sqlite3")
    ledger = Path(_env("WECHAT_BRIDGE_LEDGER_PATH", "/var/lib/wechat-bridge/ledger.sqlite3"))
    return ledger.with_name("worker_queue.sqlite3")


def resolve_worker_queue_path(
    *,
    configured_path: Path | str | None = None,
    ledger_path: Path | None = None,
) -> Path:
    if configured_path:
        return Path(configured_path)
    return default_worker_queue_path(ledger_path)


def astra_task_eligible(payload: dict[str, Any]) -> bool:
    """Only video analysis tasks and video follow-ups enter the worker queue.

    Private-chat plain text and group ``@zacks`` consultation without an active
    video task stay on the local presales path and are rejected here.
    """
    task_id = str(payload.get("task_id") or "").strip()
    if not task_id:
        return False
    event_type = str(payload.get("event_type") or "").strip()
    message_type = str(payload.get("message_type") or "").strip()
    if event_type in ASTRA_EVENT_TYPES:
        return True
    if message_type == "video":
        return True
    return message_type == "text" and event_type == "video_follow_up"


def _claim_expiry(ttl_seconds: int, *, now: datetime | None = None) -> str:
    ttl = max(int(ttl_seconds), MIN_CLAIM_TTL_SECONDS)
    stamp = (now or datetime.now(UTC)) + timedelta(seconds=ttl)
    return stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def wake_event_id(event_id: str) -> str:
    """Keep wake idempotency distinct from the original inbound event_id."""
    return f"wake:{event_id.strip()}"


def build_worker_queue_wake_payload(
    row: dict[str, Any],
    *,
    queued_count: int,
    worker_queue_counts: dict[str, int] | None = None,
    emitted_at: str | None = None,
) -> dict[str, Any]:
    """Build a lightweight wake event that cannot trigger inline video work."""
    stamp = emitted_at or utc_now()
    source_event_id = str(row.get("event_id") or "").strip()
    payload: dict[str, Any] = {
        "event_type": WORKER_QUEUE_WAKE_EVENT_TYPE,
        "event_id": wake_event_id(source_event_id),
        "task_id": str(row.get("task_id") or "").strip(),
        "queued_count": int(queued_count),
        "dispatch_mode": "worker_queue",
        "action": "wake_workers",
        "do_not_process_inline": True,
        "source_event_type": str(row.get("event_type") or "").strip(),
        "message_type": WORKER_QUEUE_WAKE_MESSAGE_TYPE,
        "created_at": stamp,
        "emitted_at": stamp,
    }
    if worker_queue_counts is not None:
        payload["worker_queue_counts"] = {
            str(status): int(total) for status, total in worker_queue_counts.items()
        }
    leaked = WAKE_PAYLOAD_FORBIDDEN_FIELDS.intersection(payload)
    if leaked:
        raise RuntimeError(f"wake payload must not include {sorted(leaked)}")
    return payload


def public_task_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": row["event_id"],
        "task_id": row["task_id"],
        "chat_name": row["chat_name"],
        "sender": row["sender"],
        "is_group": bool(row["is_group"]),
        "user_key": row["user_key"],
        "message_type": row["message_type"],
        "event_type": row["event_type"],
        "text": row.get("text"),
        "paired_text": row.get("paired_text"),
        "google_drive_file_id": row.get("google_drive_file_id"),
        "google_drive_web_view_link": row.get("google_drive_web_view_link"),
        "drive_filename": row.get("drive_filename"),
        "callback_path": row.get("callback_path"),
        "callback_url": row.get("callback_url"),
        "task_lease_expires_at": row.get("task_lease_expires_at"),
        "status": row["status"],
        "worker_id": row.get("worker_id"),
        "claim_expires_at": row.get("claim_expires_at"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class WorkerQueueStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise RuntimeError("worker queue path must be absolute")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as database:
            database.executescript(
                """
                CREATE TABLE IF NOT EXISTS worker_tasks (
                    event_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    chat_name TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    is_group INTEGER NOT NULL DEFAULT 0,
                    user_key TEXT NOT NULL,
                    message_type TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    text TEXT,
                    paired_text TEXT,
                    google_drive_file_id TEXT,
                    google_drive_web_view_link TEXT,
                    drive_filename TEXT,
                    callback_path TEXT,
                    callback_url TEXT,
                    task_lease_expires_at TEXT,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    worker_id TEXT,
                    claim_expires_at TEXT,
                    result_json TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS worker_tasks_status_idx
                    ON worker_tasks(status, created_at);
                CREATE INDEX IF NOT EXISTS worker_tasks_task_idx
                    ON worker_tasks(task_id, status);
                CREATE TABLE IF NOT EXISTS worker_affinity (
                    worker_id TEXT PRIMARY KEY,
                    user_key TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
        os.chmod(self.path, 0o600)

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

    def status_counts(self) -> dict[str, int]:
        counts = {status: 0 for status in sorted(WORKER_QUEUE_STATUSES)}
        try:
            self.reclaim_expired_claims()
            with self.connection() as database:
                rows = database.execute(
                    "SELECT status, COUNT(*) AS total FROM worker_tasks GROUP BY status"
                ).fetchall()
        except (OSError, sqlite3.Error):
            return counts
        for row in rows:
            status = str(row["status"])
            if status in counts:
                counts[status] = int(row["total"] or 0)
        return counts

    def get_by_event(self, event_id: str) -> dict[str, Any] | None:
        with self.connection() as database:
            row = database.execute(
                "SELECT * FROM worker_tasks WHERE event_id=?",
                (event_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_active_claim_for_task(self, task_id: str) -> dict[str, Any] | None:
        now = utc_now()
        placeholders = ",".join("?" for _ in ACTIVE_CLAIM_STATUSES)
        with self.connection() as database:
            row = database.execute(
                f"""
                SELECT * FROM worker_tasks
                WHERE task_id=? AND status IN ({placeholders})
                  AND claim_expires_at IS NOT NULL
                  AND claim_expires_at > ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (task_id, *ACTIVE_CLAIM_STATUSES, now),
            ).fetchone()
        return dict(row) if row else None

    def enqueue(self, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        event_id = str(payload.get("event_id") or "").strip()
        task_id = str(payload.get("task_id") or "").strip()
        chat_name = str(payload.get("chat_name") or "").strip()
        sender = str(payload.get("sender") or chat_name).strip()
        if not event_id or not task_id or not chat_name:
            raise ValueError("event_id, task_id, and chat_name are required")
        if not astra_task_eligible(payload):
            raise ValueError("only video analysis tasks and video follow-ups can be queued")
        now = utc_now()
        is_group = bool(payload.get("is_group"))
        user_key = str(payload.get("user_key") or "").strip() or normalize_user_key(
            chat_name=chat_name,
            sender=sender,
            is_group=is_group,
            event_id=event_id,
        )
        event_type = str(payload.get("event_type") or "").strip()
        message_type = str(payload.get("message_type") or "").strip() or (
            "video" if event_type == "video_task_created" else "text"
        )
        if not event_type:
            event_type = "video_task_created" if message_type == "video" else "video_follow_up"
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                existing = database.execute(
                    "SELECT * FROM worker_tasks WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                if existing:
                    database.execute("COMMIT")
                    return "duplicate", dict(existing)
                database.execute(
                    """
                    INSERT INTO worker_tasks(
                        event_id, task_id, chat_name, sender, is_group, user_key,
                        message_type, event_type, text, paired_text,
                        google_drive_file_id, google_drive_web_view_link, drive_filename,
                        callback_path, callback_url, task_lease_expires_at, payload_json,
                        status, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?)
                    """,
                    (
                        event_id,
                        task_id,
                        chat_name,
                        sender,
                        1 if is_group else 0,
                        user_key,
                        message_type,
                        event_type,
                        payload.get("text"),
                        payload.get("paired_text"),
                        payload.get("google_drive_file_id"),
                        payload.get("google_drive_web_view_link"),
                        payload.get("drive_filename"),
                        payload.get("callback_path"),
                        payload.get("callback_url"),
                        payload.get("task_lease_expires_at"),
                        encoded,
                        now,
                        now,
                    ),
                )
                row = database.execute(
                    "SELECT * FROM worker_tasks WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        assert row is not None
        return "inserted", dict(row)

    def reclaim_expired_claims(self, *, now: str | None = None) -> int:
        stamp = now or utc_now()
        placeholders = ",".join("?" for _ in ACTIVE_CLAIM_STATUSES)
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                cursor = database.execute(
                    f"""
                    UPDATE worker_tasks
                    SET status='queued', worker_id=NULL, claim_expires_at=NULL,
                        last_error='claim_expired', updated_at=?
                    WHERE status IN ({placeholders})
                      AND claim_expires_at IS NOT NULL
                      AND claim_expires_at <= ?
                    """,
                    (stamp, *ACTIVE_CLAIM_STATUSES, stamp),
                )
                reclaimed = int(cursor.rowcount or 0)
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        if reclaimed:
            LOGGER.info("reclaimed %s expired worker claims", reclaimed)
        return reclaimed

    def _affinity_user_key(self, database: sqlite3.Connection, worker_id: str) -> str | None:
        row = database.execute(
            "SELECT user_key FROM worker_affinity WHERE worker_id=?",
            (worker_id,),
        ).fetchone()
        if row is None:
            return None
        return str(row["user_key"] or "") or None

    def _remember_affinity(
        self, database: sqlite3.Connection, worker_id: str, user_key: str
    ) -> None:
        database.execute(
            """
            INSERT INTO worker_affinity(worker_id, user_key, updated_at)
            VALUES (?,?,?)
            ON CONFLICT(worker_id) DO UPDATE SET
                user_key=excluded.user_key,
                updated_at=excluded.updated_at
            """,
            (worker_id, user_key, utc_now()),
        )

    def _held_task_ids(self, database: sqlite3.Connection, *, now: str) -> set[str]:
        placeholders = ",".join("?" for _ in ACTIVE_CLAIM_STATUSES)
        rows = database.execute(
            f"""
            SELECT DISTINCT task_id FROM worker_tasks
            WHERE status IN ({placeholders})
              AND claim_expires_at IS NOT NULL
              AND claim_expires_at > ?
            """,
            (*ACTIVE_CLAIM_STATUSES, now),
        ).fetchall()
        return {str(row["task_id"]) for row in rows}

    def _select_queued_candidate(
        self,
        database: sqlite3.Connection,
        *,
        worker_id: str,
        task_id: str | None,
        now: str,
    ) -> dict[str, Any] | None:
        held = self._held_task_ids(database, now=now)
        if task_id:
            if task_id in held:
                existing = database.execute(
                    """
                    SELECT * FROM worker_tasks
                    WHERE task_id=? AND worker_id=? AND status IN ('claimed', 'processing')
                      AND claim_expires_at IS NOT NULL AND claim_expires_at > ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (task_id, worker_id, now),
                ).fetchone()
                return dict(existing) if existing else None
            row = database.execute(
                """
                SELECT * FROM worker_tasks
                WHERE task_id=? AND status='queued'
                ORDER BY created_at, rowid
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
            return dict(row) if row else None

        affinity = self._affinity_user_key(database, worker_id)
        params: list[Any] = []
        held_clause = ""
        if held:
            placeholders = ",".join("?" for _ in held)
            held_clause = f"AND task_id NOT IN ({placeholders})"
            params.extend(sorted(held))
        if affinity:
            sticky = database.execute(
                f"""
                SELECT * FROM worker_tasks
                WHERE status='queued' AND user_key=? {held_clause}
                ORDER BY created_at, rowid
                LIMIT 1
                """,
                (affinity, *params),
            ).fetchone()
            if sticky is not None:
                return dict(sticky)
        row = database.execute(
            f"""
            SELECT * FROM worker_tasks
            WHERE status='queued' {held_clause}
            ORDER BY created_at, rowid
            LIMIT 1
            """,
            params,
        ).fetchone()
        return dict(row) if row else None

    def claim(
        self,
        *,
        worker_id: str,
        task_id: str | None = None,
        ttl_seconds: int | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        worker = worker_id.strip()
        if not worker:
            raise ValueError("worker_id is required")
        requested_task = (task_id or "").strip() or None
        ttl = ttl_seconds if ttl_seconds is not None else worker_claim_ttl_seconds()
        now = utc_now()
        expires = _claim_expiry(ttl)
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                database.execute(
                    """
                    UPDATE worker_tasks
                    SET status='queued', worker_id=NULL, claim_expires_at=NULL,
                        last_error='claim_expired', updated_at=?
                    WHERE status IN ('claimed', 'processing')
                      AND claim_expires_at IS NOT NULL
                      AND claim_expires_at <= ?
                    """,
                    (now, now),
                )
                candidate = self._select_queued_candidate(
                    database,
                    worker_id=worker,
                    task_id=requested_task,
                    now=now,
                )
                if candidate is None:
                    database.execute("COMMIT")
                    if requested_task:
                        return "unavailable", None
                    return "empty", None
                if str(candidate["status"]) in ACTIVE_CLAIM_STATUSES:
                    database.execute("COMMIT")
                    if str(candidate.get("worker_id") or "") == worker:
                        return "held", candidate
                    return "unavailable", None
                cursor = database.execute(
                    """
                    UPDATE worker_tasks
                    SET status='claimed', worker_id=?, claim_expires_at=?,
                        last_error=NULL, updated_at=?
                    WHERE event_id=? AND status='queued'
                    """,
                    (worker, expires, now, candidate["event_id"]),
                )
                if int(cursor.rowcount or 0) != 1:
                    database.execute("COMMIT")
                    return "conflict", None
                row = database.execute(
                    "SELECT * FROM worker_tasks WHERE event_id=?",
                    (candidate["event_id"],),
                ).fetchone()
                self._remember_affinity(database, worker, str(candidate["user_key"]))
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        assert row is not None
        return "claimed", dict(row)

    def heartbeat(
        self,
        *,
        worker_id: str,
        task_id: str,
        ttl_seconds: int | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        worker = worker_id.strip()
        requested_task = task_id.strip()
        ttl = ttl_seconds if ttl_seconds is not None else worker_claim_ttl_seconds()
        now = utc_now()
        expires = _claim_expiry(ttl)
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                database.execute(
                    """
                    UPDATE worker_tasks
                    SET status='queued', worker_id=NULL, claim_expires_at=NULL,
                        last_error='claim_expired', updated_at=?
                    WHERE status IN ('claimed', 'processing')
                      AND claim_expires_at IS NOT NULL
                      AND claim_expires_at <= ?
                    """,
                    (now, now),
                )
                row = database.execute(
                    """
                    SELECT * FROM worker_tasks
                    WHERE task_id=? AND worker_id=? AND status IN ('claimed', 'processing')
                      AND claim_expires_at IS NOT NULL AND claim_expires_at > ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (requested_task, worker, now),
                ).fetchone()
                if row is None:
                    other = database.execute(
                        """
                        SELECT * FROM worker_tasks
                        WHERE task_id=? AND status IN ('claimed', 'processing', 'queued', 'done', 'failed')
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """,
                        (requested_task,),
                    ).fetchone()
                    database.execute("COMMIT")
                    if other is None:
                        return "missing", None
                    if str(other["status"]) == "queued":
                        return "expired", dict(other)
                    if str(other.get("worker_id") or "") != worker:
                        return "not_owner", dict(other)
                    return "expired", dict(other)
                database.execute(
                    """
                    UPDATE worker_tasks
                    SET status='processing', claim_expires_at=?, updated_at=?
                    WHERE event_id=? AND worker_id=? AND status IN ('claimed', 'processing')
                    """,
                    (expires, now, row["event_id"], worker),
                )
                updated = database.execute(
                    "SELECT * FROM worker_tasks WHERE event_id=?",
                    (row["event_id"],),
                ).fetchone()
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        assert updated is not None
        return "extended", dict(updated)

    def load_owned_claim(
        self,
        *,
        worker_id: str,
        task_id: str,
        event_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        worker = worker_id.strip()
        requested_task = task_id.strip()
        requested_event = (event_id or "").strip() or None
        now = utc_now()
        self.reclaim_expired_claims(now=now)
        with self.connection() as database:
            if requested_event:
                row = database.execute(
                    "SELECT * FROM worker_tasks WHERE event_id=?",
                    (requested_event,),
                ).fetchone()
            else:
                row = database.execute(
                    """
                    SELECT * FROM worker_tasks
                    WHERE task_id=? AND worker_id=? AND status IN ('claimed', 'processing')
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (requested_task, worker),
                ).fetchone()
                if row is None:
                    row = database.execute(
                        """
                        SELECT * FROM worker_tasks
                        WHERE task_id=?
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """,
                        (requested_task,),
                    ).fetchone()
        if row is None:
            return "missing", None
        task = dict(row)
        if str(task["task_id"]) != requested_task:
            return "task_mismatch", task
        if requested_event and str(task["event_id"]) != requested_event:
            return "task_mismatch", task
        if str(task["status"]) in {"done", "failed"}:
            if str(task.get("worker_id") or "") == worker:
                return "already_finished", task
            return "not_owner", task
        if str(task["status"]) == "queued":
            return "expired", task
        if str(task.get("worker_id") or "") != worker:
            return "not_owner", task
        expires = str(task.get("claim_expires_at") or "")
        if not expires or expires <= now:
            return "expired", task
        return "owned", task

    def finish(
        self,
        *,
        event_id: str,
        worker_id: str,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        if status not in {"done", "failed"}:
            raise ValueError("finish status must be done or failed")
        now = utc_now()
        encoded = json.dumps(
            result or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                cursor = database.execute(
                    """
                    UPDATE worker_tasks
                    SET status=?, result_json=?, last_error=?, claim_expires_at=NULL, updated_at=?
                    WHERE event_id=? AND worker_id=? AND status IN ('claimed', 'processing')
                    """,
                    (status, encoded, error, now, event_id, worker_id),
                )
                if int(cursor.rowcount or 0) != 1:
                    database.execute("COMMIT")
                    return self.get_by_event(event_id)
                row = database.execute(
                    "SELECT * FROM worker_tasks WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise
        return dict(row) if row else None


class WorkerQueueService:
    def __init__(
        self,
        store: WorkerQueueStore,
        *,
        replies: ReplyService | None = None,
        callbacks: VideoCallbackService | None = None,
        device_name: str = "",
        ledger: BridgeLedger | None = None,
        worker_dispatch_enabled: bool = False,
        webhook_url: str = "",
        webhook_secret: str = "",
        wake_timeout_seconds: float = WAKE_WEBHOOK_TIMEOUT_SECONDS,
        worker_wake_targets: tuple[WorkerWakeTarget, ...] = (),
    ):
        self.worker_wake_targets = tuple(worker_wake_targets)
        self.store = store
        self.replies = replies
        self.callbacks = callbacks
        self.device_name = device_name
        self.ledger = ledger
        self.worker_dispatch_enabled = bool(worker_dispatch_enabled)
        self.webhook_url = (webhook_url or "").strip()
        self.webhook_secret = webhook_secret or ""
        self.wake_timeout_seconds = min(
            max(float(wake_timeout_seconds), 1.0),
            WAKE_WEBHOOK_TIMEOUT_SECONDS,
        )

    @classmethod
    def from_runtime(cls, runtime: Any) -> WorkerQueueService:
        settings = runtime.settings
        store = WorkerQueueStore(
            resolve_worker_queue_path(
                configured_path=getattr(settings, "worker_queue_path", None),
                ledger_path=settings.ledger_path,
            )
        )
        http_timeout = float(
            getattr(settings, "http_timeout_seconds", WAKE_WEBHOOK_TIMEOUT_SECONDS)
        )
        return cls(
            store,
            replies=runtime.replies,
            callbacks=runtime.callbacks,
            device_name=settings.device_name,
            ledger=getattr(runtime, "ledger", None),
            worker_dispatch_enabled=bool(getattr(settings, "worker_dispatch_enabled", False)),
            webhook_url=str(getattr(settings, "webhook_url", "") or ""),
            webhook_secret=str(getattr(settings, "webhook_secret", "") or ""),
            wake_timeout_seconds=min(http_timeout, WAKE_WEBHOOK_TIMEOUT_SECONDS),
            worker_wake_targets=tuple(getattr(settings, "worker_wake_targets", ()) or ()),
        )

    def _promote_task_lease(self, task_id: str) -> None:
        if self.ledger is None:
            return
        task = self.ledger.get_task_lease(task_id)
        if task is None:
            return
        self.ledger.promote_task_lease_to_processing(str(task["event_id"]))

    def enqueue_task(self, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Insert a queue row and emit exactly one wake for a new event_id."""
        outcome, row = self.store.enqueue(payload)
        if outcome == "inserted":
            self.emit_worker_queue_wake(row)
        return outcome, row

    def _emit_direct_worker_wakes(self, row: dict[str, Any]) -> None:
        event_id = str(row.get("event_id") or "")
        task_id = str(row.get("task_id") or "")
        try:
            counts = self.store.status_counts()
            payload = build_worker_queue_wake_payload(
                row,
                queued_count=int(counts.get("queued") or 0),
                worker_queue_counts=counts,
            )
            successes: list[int] = []

            def send(index: int, target: WorkerWakeTarget) -> None:
                try:
                    deliver_with_retry(
                        target.url,
                        dict(payload),
                        secret=target.secret,
                        attempts=WAKE_WEBHOOK_ATTEMPTS,
                        timeout=self.wake_timeout_seconds,
                    )
                    successes.append(index)
                except Exception as exc:
                    LOGGER.warning(
                        "direct worker wake failed target_index=%s event_id=%s error=%s status=%s",
                        index,
                        event_id[:12],
                        type(exc).__name__,
                        exc.status_code if isinstance(exc, WebhookError) else None,
                    )

            threads: list[threading.Thread] = []
            if len(self.worker_wake_targets) == 1:
                send(0, self.worker_wake_targets[0])
            else:
                for index, target in enumerate(self.worker_wake_targets):
                    thread = threading.Thread(
                        target=send, args=(index, target), name="worker-direct-wake", daemon=True
                    )
                    try:
                        thread.start()
                    except RuntimeError:
                        LOGGER.warning("could not start direct worker wake target_index=%s", index)
                        continue
                    threads.append(thread)
                for thread in threads:
                    thread.join()

            if not successes and self.webhook_url:
                deliver_with_retry(
                    self.webhook_url,
                    payload,
                    secret=self.webhook_secret,
                    attempts=WAKE_WEBHOOK_ATTEMPTS,
                    timeout=self.wake_timeout_seconds,
                )
        except Exception as exc:
            LOGGER.warning(
                "worker queue direct wake failed event_id=%s task_id=%s error=%s",
                event_id[:12],
                task_id[:12],
                type(exc).__name__,
            )

    def emit_worker_queue_wake(self, row: dict[str, Any]) -> None:
        if not self.worker_dispatch_enabled:
            return
        if self.worker_wake_targets:
            try:
                threading.Thread(
                    target=self._emit_direct_worker_wakes,
                    args=(dict(row),),
                    name="worker-queue-wake",
                    daemon=True,
                ).start()
            except RuntimeError:
                LOGGER.warning("could not start worker queue wake thread")
            return
        if not self.webhook_url:
            return
        event_id = str(row.get("event_id") or "")
        task_id = str(row.get("task_id") or "")
        try:
            counts = self.store.status_counts()
            payload = build_worker_queue_wake_payload(
                row,
                queued_count=int(counts.get("queued") or 0),
                worker_queue_counts=counts,
            )
            deliver_with_retry(
                self.webhook_url,
                payload,
                secret=self.webhook_secret,
                attempts=WAKE_WEBHOOK_ATTEMPTS,
                timeout=self.wake_timeout_seconds,
            )
        except Exception:
            LOGGER.warning(
                "worker queue wake webhook failed event_id=%s task_id=%s",
                event_id[:12],
                task_id[:12],
                exc_info=True,
            )

    def enqueue(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if not worker_dispatch_enabled():
            return 503, {
                "success": False,
                "error": "worker_dispatch_disabled",
                "message": "worker dispatch is disabled",
            }
        if not astra_task_eligible(payload):
            return 400, {
                "success": False,
                "error": "not_astra_task",
                "message": "only video analysis tasks and video follow-ups enter the worker queue",
            }
        try:
            outcome, row = self.enqueue_task(payload)
        except ValueError as exc:
            return 400, {
                "success": False,
                "error": "invalid_request",
                "message": str(exc),
            }
        body = {
            "success": True,
            "duplicate": outcome == "duplicate",
            "task": public_task_view(row),
        }
        return 200, body

    def enqueue_video_progress(self, event_id: str) -> dict[str, Any] | None:
        """Queue at most one progress notice; never send or acquire the phone lock."""
        try:
            if not video_progress_updates_enabled():
                return None
            replies = getattr(self, "replies", None)
            if replies is None or not isinstance(replies, ReplyService):
                return None
            ledger = getattr(replies, "ledger", None)
            if not isinstance(ledger, BridgeLedger):
                return None
            row = self.store.get_by_event(event_id)
            if row is None or not is_video_progress_task(row):
                return None
            receiver = str(row["chat_name"])
            task_id = str(row["task_id"])
            message = format_group_reply_text(
                VIDEO_PROGRESS_REPLY,
                is_group=bool(row.get("is_group")),
                sender=str(row.get("sender") or ""),
                chat_name=receiver,
            )
            return replies.enqueue_or_get(
                receiver=receiver,
                messages=[message],
                device_name=self.device_name or None,
                idempotency_key=f"{task_id}{VIDEO_PROGRESS_SUFFIX}",
                progress_event_id=str(event_id),
                progress_task_id=task_id,
                worker_queue_path=str(self.store.path),
            )
        except Exception:
            LOGGER.exception(
                "video progress enqueue isolated failure event_id=%s", str(event_id)[:12]
            )
            return None

    def _suppress_video_progress(self, row: dict[str, Any]) -> None:
        try:
            replies = getattr(self, "replies", None)
            ledger = getattr(replies, "ledger", None) if isinstance(replies, ReplyService) else None
            if not isinstance(ledger, BridgeLedger):
                ledger = getattr(self, "ledger", None)
            if isinstance(ledger, BridgeLedger) and is_video_progress_task(row):
                ledger.suppress_video_progress(
                    event_id=str(row["event_id"]), task_id=str(row["task_id"])
                )
        except Exception:
            LOGGER.exception("video progress suppression isolated failure")

    def claim(
        self,
        *,
        worker_id: str,
        task_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not worker_dispatch_enabled():
            return 503, {
                "success": False,
                "error": "worker_dispatch_disabled",
                "message": "worker dispatch is disabled",
            }
        outcome, row = self.store.claim(worker_id=worker_id, task_id=task_id)
        if outcome == "empty":
            return 200, {"success": True, "claimed": False, "task": None}
        if outcome == "unavailable":
            return 409, {
                "success": False,
                "error": "task_unavailable",
                "message": "task is not queued or is already claimed",
            }
        if outcome == "conflict":
            return 409, {
                "success": False,
                "error": "claim_conflict",
                "message": "another worker claimed this task",
            }
        assert row is not None
        self._promote_task_lease(str(row["task_id"]))
        if outcome == "claimed":
            self.enqueue_video_progress(str(row["event_id"]))
        return 200, {
            "success": True,
            "claimed": True,
            "held": outcome == "held",
            "task": public_task_view(row),
        }

    def heartbeat(self, *, worker_id: str, task_id: str) -> tuple[int, dict[str, Any]]:
        if not worker_dispatch_enabled():
            return 503, {
                "success": False,
                "error": "worker_dispatch_disabled",
                "message": "worker dispatch is disabled",
            }
        outcome, row = self.store.heartbeat(worker_id=worker_id, task_id=task_id)
        if outcome == "missing":
            return 404, {
                "success": False,
                "error": "task_not_found",
                "message": "task_id is unknown",
            }
        if outcome == "not_owner":
            return 403, {
                "success": False,
                "error": "claim_not_owned",
                "message": "worker does not own this claim",
            }
        if outcome == "expired":
            return 410, {
                "success": False,
                "error": "claim_expired",
                "message": "claim expired and the task returned to queued",
            }
        assert row is not None
        return 200, {"success": True, "task": public_task_view(row)}

    def submit_result(
        self,
        *,
        worker_id: str,
        task_id: str,
        event_id: str | None = None,
        receiver: str | None = None,
        messages: list[str] | None = None,
        file_id: str | None = None,
        caption: str | None = None,
        filename: str | None = None,
        idempotency_key: str | None = None,
        failed: bool = False,
        error: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not worker_dispatch_enabled():
            return 503, {
                "success": False,
                "error": "worker_dispatch_disabled",
                "message": "worker dispatch is disabled",
            }
        outcome, row = self.store.load_owned_claim(
            worker_id=worker_id,
            task_id=task_id,
            event_id=event_id,
        )
        if outcome == "missing":
            return 404, {
                "success": False,
                "error": "task_not_found",
                "message": "task_id is unknown",
            }
        if outcome == "task_mismatch":
            return 409, {
                "success": False,
                "error": "task_mismatch",
                "message": "event_id does not belong to task_id",
            }
        if outcome == "not_owner":
            return 403, {
                "success": False,
                "error": "claim_not_owned",
                "message": "worker does not own this claim",
            }
        if outcome == "expired":
            return 410, {
                "success": False,
                "error": "claim_expired",
                "message": "claim expired and the task returned to queued",
            }
        assert row is not None
        bound_receiver = str(row["chat_name"])
        if receiver and receiver.strip() and receiver.strip() != bound_receiver:
            return 403, {
                "success": False,
                "error": "receiver_mismatch",
                "message": "receiver does not match the original conversation",
            }
        if outcome == "already_finished":
            stored = {}
            if row.get("result_json"):
                stored = json.loads(str(row["result_json"]))
            stored["replayed"] = True
            stored["success"] = True
            stored["receiver"] = bound_receiver
            stored["task_id"] = row["task_id"]
            stored["event_id"] = row["event_id"]
            return 200, stored

        delivery: dict[str, Any] = {
            "success": True,
            "receiver": bound_receiver,
            "task_id": row["task_id"],
            "event_id": row["event_id"],
        }
        if failed:
            self._suppress_video_progress(row)
            finished = self.store.finish(
                event_id=str(row["event_id"]),
                worker_id=worker_id,
                status="failed",
                result=delivery,
                error=error or "worker_failed",
            )
            delivery["status"] = "failed"
            delivery["task"] = public_task_view(finished or row)
            return 200, delivery

        cleaned_messages = [item.strip() for item in (messages or []) if str(item).strip()]
        cleaned_file = (file_id or "").strip()
        if not cleaned_messages and not cleaned_file:
            return 400, {
                "success": False,
                "error": "invalid_request",
                "message": "result requires messages or file_id",
            }
        key = (idempotency_key or "").strip() or f"worker-result:{row['event_id']}"
        self._suppress_video_progress(row)
        status = 200
        is_group = bool(row.get("is_group"))
        row_sender = str(row.get("sender") or "")
        if cleaned_file:
            if self.callbacks is None:
                return 503, {
                    "success": False,
                    "error": "callback_unavailable",
                    "message": "video callback service is unavailable",
                }
            raw_caption = caption or (cleaned_messages[0] if cleaned_messages else None)
            formatted_caption = (
                format_group_reply_text(
                    raw_caption,
                    is_group=is_group,
                    sender=row_sender,
                    chat_name=bound_receiver,
                )
                if raw_caption
                else None
            )
            status, payload = self.callbacks.enqueue(
                receiver=bound_receiver,
                file_id=cleaned_file,
                caption=formatted_caption,
                filename=filename,
                idempotency_key=key,
                task_id=str(row["task_id"]),
                sender=row_sender,
            )
            delivery.update(payload)
        elif cleaned_messages:
            if self.replies is None:
                return 503, {
                    "success": False,
                    "error": "reply_unavailable",
                    "message": "reply service is unavailable",
                }
            outbound_messages = list(cleaned_messages)
            outbound_messages[0] = format_group_reply_text(
                outbound_messages[0],
                is_group=is_group,
                sender=row_sender,
                chat_name=bound_receiver,
            )
            status, payload = self.replies.enqueue(
                receiver=bound_receiver,
                messages=outbound_messages,
                device_name=self.device_name or None,
                idempotency_key=key,
            )
            delivery.update(payload)
        delivery["receiver"] = bound_receiver
        delivery["task_id"] = row["task_id"]
        delivery["event_id"] = row["event_id"]
        if status in {200, 202}:
            finished = self.store.finish(
                event_id=str(row["event_id"]),
                worker_id=worker_id,
                status="done",
                result=delivery,
            )
            delivery["status"] = "done"
            delivery["queued"] = status == 202
            delivery["task"] = public_task_view(finished or row)
            return status, delivery
        return status, delivery
