"""Idempotent schema lifecycle for PostgreSQL schema `zacks_ios`."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Final
from weakref import WeakSet

from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from wechat_airflow.host_core.database import get_engine
from wechat_airflow.host_core.domain import DURABLE_VENUES, utc_now

from .demand_service import INITIAL_SEED_REQUESTS, seed_initial_venue_requests
from .schema import IOS_SCHEMA_STATEMENTS, IOS_SCHEMA_VERSION

IOS_SCHEMA_LOCK: Final = 819204512
IOS_SCHEMA_ATTEMPTS: Final = 5
IOS_SCHEMA_REVISION: Final = (
    IOS_SCHEMA_VERSION
    + ":"
    + hashlib.sha256(
        json.dumps(
            [
                IOS_SCHEMA_STATEMENTS,
                sorted(DURABLE_VENUES.items()),
                [item["id"] for item in INITIAL_SEED_REQUESTS],
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
)

_IOS_SCHEMA_ENGINES: WeakSet[Engine] = WeakSet()
_IOS_SCHEMA_LOCK = threading.Lock()


def _ios_schema_current(connection: Connection) -> bool:
    if (
        connection.execute(text("SELECT to_regclass('zacks_ios.schema_versions')")).scalar_one()
        is None
    ):
        return False
    return bool(
        connection.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM zacks_ios.schema_versions WHERE version = :version)"
            ),
            {"version": IOS_SCHEMA_REVISION},
        ).scalar_one()
    )


def _apply_ios_schema(connection: Connection) -> None:
    connection.execute(text("SET LOCAL lock_timeout = '5s'"))
    connection.execute(text("SET LOCAL statement_timeout = '60s'"))
    for statement in IOS_SCHEMA_STATEMENTS:
        connection.execute(text(statement))
    now = utc_now()
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.runtime_control(singleton, push_enabled, updated_at)
            VALUES (true, false, :updated_at)
            ON CONFLICT (singleton) DO NOTHING
            """
        ),
        {"updated_at": now},
    )
    for venue_id in sorted(DURABLE_VENUES):
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.subscription_generations(venue_id, generation, updated_at)
                VALUES (:venue_id, 0, :updated_at)
                ON CONFLICT (venue_id) DO NOTHING
                """
            ),
            {"venue_id": venue_id, "updated_at": now},
        )
    seed_initial_venue_requests(connection, now=now)
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.schema_versions(version, applied_at)
            VALUES (:version, :applied_at)
            ON CONFLICT (version) DO NOTHING
            """
        ),
        {"version": IOS_SCHEMA_REVISION, "applied_at": now},
    )


def ensure_ios_schema(engine: Engine | None = None) -> None:
    target = engine or get_engine()
    if target in _IOS_SCHEMA_ENGINES:
        return
    with _IOS_SCHEMA_LOCK:
        if target in _IOS_SCHEMA_ENGINES:
            return
        for attempt in range(IOS_SCHEMA_ATTEMPTS):
            try:
                with target.begin() as connection:
                    if _ios_schema_current(connection):
                        _IOS_SCHEMA_ENGINES.add(target)
                        return
                    connection.execute(
                        text("SELECT pg_advisory_xact_lock(:key)"),
                        {"key": IOS_SCHEMA_LOCK},
                    )
                    if not _ios_schema_current(connection):
                        _apply_ios_schema(connection)
                _IOS_SCHEMA_ENGINES.add(target)
                return
            except DBAPIError:
                if attempt + 1 >= IOS_SCHEMA_ATTEMPTS:
                    raise
                time.sleep(0.1 * (attempt + 1))


def ios_schema_ready(engine: Engine | None = None) -> bool:
    target = engine or get_engine()
    with target.connect() as connection:
        return _ios_schema_current(connection)


def reset_ios_schema_cache_for_test() -> None:
    with _IOS_SCHEMA_LOCK:
        _IOS_SCHEMA_ENGINES.clear()
