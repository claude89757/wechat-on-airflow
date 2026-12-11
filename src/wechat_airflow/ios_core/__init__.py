"""Isolated PostgreSQL schema, domain models, and API router for the native iOS app."""

from __future__ import annotations

from .database import IOS_SCHEMA_REVISION, ensure_ios_schema
from .router import router as ios_router
from .schema import IOS_SCHEMA_STATEMENTS, IOS_SCHEMA_VERSION

__all__ = [
    "IOS_SCHEMA_REVISION",
    "IOS_SCHEMA_STATEMENTS",
    "IOS_SCHEMA_VERSION",
    "ensure_ios_schema",
    "ios_router",
]
