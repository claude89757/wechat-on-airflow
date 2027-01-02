"""Runtime configuration for the WeChat inbound bridge. Values come from the environment."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from wechat_bridge.matching import default_mention_names

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerWakeTarget:
    worker_id: str
    url: str = field(repr=False)
    secret: str = field(repr=False)


@lru_cache(maxsize=8)
def parse_worker_wake_targets(raw: str) -> tuple[WorkerWakeTarget, ...]:
    if not raw.strip():
        return ()
    try:
        entries = json.loads(raw)
    except ValueError:
        LOGGER.warning("ignoring WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON: invalid JSON")
        return ()
    if not isinstance(entries, list):
        LOGGER.warning("ignoring WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON: expected a JSON array")
        return ()
    targets: list[WorkerWakeTarget] = []
    for index, entry in enumerate(entries):
        valid = isinstance(entry, dict) and all(
            isinstance(entry.get(key), str) and entry[key].strip()
            for key in ("worker_id", "url", "secret")
        )
        if valid:
            worker_id, url, secret = (entry[key].strip() for key in ("worker_id", "url", "secret"))
            try:
                parsed = urlsplit(url)
                _ = parsed.port
                valid = (
                    parsed.scheme in {"http", "https"}
                    and bool(parsed.hostname)
                    and not any(
                        char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url
                    )
                    and not any(ord(char) < 32 or ord(char) == 127 for char in secret)
                )
            except ValueError:
                valid = False
        if not valid:
            LOGGER.warning(
                "ignoring invalid WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON entry index=%s", index
            )
            continue
        targets.append(WorkerWakeTarget(worker_id=worker_id, url=url, secret=secret))
    return tuple(targets)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return min(max(value, minimum), maximum)


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return min(max(value, minimum), maximum)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def video_progress_updates_enabled() -> bool:
    return _env_bool("WECHAT_BRIDGE_VIDEO_PROGRESS_UPDATES_ENABLED", True)


def _csv(name: str) -> tuple[str, ...]:
    raw = _env(name)
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


DEFAULT_VIDEO_PATHS = (
    "/storage/emulated/0/Movies/WeiXin",
    "/storage/emulated/0/Pictures/WeiXin",
    "/storage/emulated/0/DCIM/WeiXin",
    "/sdcard/Movies/WeiXin",
    "/sdcard/Pictures/WeiXin",
    "/storage/emulated/0/Android/data/com.tencent.mm/MicroMsg",
    "/sdcard/Android/data/com.tencent.mm/MicroMsg",
)


@dataclass(frozen=True)
class BridgeSettings:
    device_name: str
    appium_url: str
    allowlisted_chats: tuple[str, ...]
    group_prefixes: tuple[str, ...]
    self_display_names: tuple[str, ...]
    mention_names: tuple[str, ...]
    group_video_pair_window_seconds: int
    ledger_path: Path
    media_dir: Path
    lock_dir: Path
    sender_url: str
    reply_token: str
    webhook_url: str
    webhook_secret: str
    drive_credentials_path: str
    drive_folder_id: str
    video_media_paths: tuple[str, ...]
    poll_interval_seconds: float
    max_lock_seconds: float
    video_export_timeout_seconds: float
    webhook_max_attempts: int
    drive_max_attempts: int
    cleanup_local_after_delivery: bool
    bind_host: str
    bind_port: int
    http_timeout_seconds: float
    media_ttl_hours: int = 12
    media_max_mb: int = 256
    media_cleanup_interval_seconds: float = 600.0
    video_callback_token: str = ""
    companion_enabled: bool = True
    companion_api_key: str = ""
    companion_base_url: str = "https://api.deepseek.com/v1"
    companion_model: str = "deepseek-flash"
    companion_timeout_seconds: float = 8.0
    companion_fallback_enabled: bool = True
    companion_cooldown_seconds: int = 20
    companion_hourly_limit: int = 8
    free_video_limit: int = 1
    gpt_project_name: str = "Zacks-on-Astra"
    callback_max_mb: int = 80
    video_send_lock_seconds: float = 90.0
    video_session_ttl_seconds: int = 7200
    video_callback_max_attempts: int = 5
    phone_video_dir: str = "/sdcard/DCIM/WeChatBridge"
    public_base_url: str = ""
    task_lease_ttl_seconds: int = 1800
    task_max_turns: int = 2
    video_export_max_attempts: int = 3
    video_download_max_wait_attempts: int = 12
    pre_video_text_backfill_window_seconds: int = 360
    full_scan_interval_seconds: int = 300
    worker_dispatch_enabled: bool = False
    worker_claim_ttl_seconds: int = 300
    video_progress_updates_enabled: bool = True
    worker_queue_path: Path | None = None
    drive_upload_chunk_bytes: int = 2 * 1024 * 1024
    drive_upload_chunk_timeout_seconds: float = 60.0
    drive_upload_chunk_attempts: int = 3
    allow_all_private_chats: bool = False
    video_precompress_enabled: bool = True
    video_precompress_min_bytes: int = 5 * 1024 * 1024
    video_precompress_timeout_seconds: float = 180.0
    video_precompress_min_free_bytes: int = 512 * 1024 * 1024
    media_storage_backend: str = "drive"
    local_fast_path_enabled: bool = True
    local_fast_path_timeout_seconds: float = 120.0
    local_fast_path_min_free_bytes: int = 512 * 1024 * 1024
    worker_wake_targets: tuple[WorkerWakeTarget, ...] = ()

    @property
    def chats_configured(self) -> bool:
        return bool(self.allowlisted_chats or self.group_prefixes or self.allow_all_private_chats)

    @property
    def drive_configured(self) -> bool:
        return bool(self.drive_credentials_path and self.drive_folder_id)

    @property
    def webhook_configured(self) -> bool:
        return bool(self.webhook_url)


def lock_directory() -> Path:
    configured = _env("WECHAT_DEVICE_LOCK_DIR") or _env("ZACKS_DEVICE_LOCK_DIR")
    return Path(configured or "/run/wechat-device")


def resolve_drive_credentials_path() -> str:
    credential_directory = _env("CREDENTIALS_DIRECTORY")
    if credential_directory:
        candidate = Path(credential_directory) / "google-drive.json"
        if candidate.is_file():
            return str(candidate)
    return _env("GOOGLE_DRIVE_CREDENTIALS_PATH") or _env("GOOGLE_APPLICATION_CREDENTIALS")


def load_settings() -> BridgeSettings:
    ledger = Path(_env("WECHAT_BRIDGE_LEDGER_PATH", "/var/lib/wechat-bridge/ledger.sqlite3"))
    media = Path(_env("WECHAT_BRIDGE_MEDIA_DIR", "/var/lib/wechat-bridge/media"))
    video_paths = _csv("WECHAT_VIDEO_MEDIA_PATHS") or DEFAULT_VIDEO_PATHS
    sender = _env("WECHAT_SEND_API_URL", "http://127.0.0.1:7001/v1/wechat/send")
    self_display_names = _csv("WECHAT_BRIDGE_SELF_NAMES")
    mention_names = _csv("WECHAT_BRIDGE_MENTION_NAMES") or default_mention_names(self_display_names)
    return BridgeSettings(
        device_name=_env("WECHAT_ALLOWED_DEVICE_NAME") or _env("WECHAT_BRIDGE_DEVICE_NAME"),
        appium_url=_env("WECHAT_APPIUM_URL", "http://127.0.0.1:6002"),
        allowlisted_chats=_csv("WECHAT_BRIDGE_ALLOWLIST"),
        group_prefixes=_csv("WECHAT_BRIDGE_GROUP_PREFIXES"),
        allow_all_private_chats=_env_bool("WECHAT_BRIDGE_ALLOW_ALL_PRIVATE_CHATS"),
        self_display_names=self_display_names,
        mention_names=mention_names,
        group_video_pair_window_seconds=_env_int(
            "WECHAT_BRIDGE_GROUP_VIDEO_PAIR_WINDOW_SECONDS",
            180,
            minimum=15,
            maximum=3600,
        ),
        ledger_path=ledger,
        media_dir=media,
        lock_dir=lock_directory(),
        sender_url=sender,
        reply_token=_env("WECHAT_REPLY_API_TOKEN"),
        video_callback_token=_env("WECHAT_VIDEO_CALLBACK_TOKEN") or _env("WECHAT_REPLY_API_TOKEN"),
        webhook_url=_env("GROK_BOT_WEBHOOK_URL"),
        webhook_secret=_env("GROK_BOT_WEBHOOK_SECRET"),
        drive_credentials_path=resolve_drive_credentials_path(),
        drive_folder_id=_env("GOOGLE_DRIVE_FOLDER_ID"),
        video_media_paths=video_paths,
        poll_interval_seconds=_poll_interval_seconds(),
        max_lock_seconds=_env_float(
            "WECHAT_BRIDGE_MAX_LOCK_SECONDS", 20.0, minimum=3.0, maximum=45.0
        ),
        video_export_timeout_seconds=_env_float(
            "WECHAT_VIDEO_EXPORT_TIMEOUT_SECONDS", 25.0, minimum=5.0, maximum=120.0
        ),
        webhook_max_attempts=_env_int("GROK_BOT_WEBHOOK_MAX_ATTEMPTS", 6, minimum=1, maximum=12),
        drive_max_attempts=_env_int("GOOGLE_DRIVE_MAX_ATTEMPTS", 5, minimum=1, maximum=10),
        cleanup_local_after_delivery=_env_bool("WECHAT_BRIDGE_CLEANUP_LOCAL_AFTER_DELIVERY"),
        bind_host=_env("WECHAT_BRIDGE_HOST", "127.0.0.1"),
        bind_port=_env_int("WECHAT_BRIDGE_PORT", 7002, minimum=1, maximum=65535),
        http_timeout_seconds=_env_float(
            "WECHAT_BRIDGE_HTTP_TIMEOUT_SECONDS", 20.0, minimum=3.0, maximum=120.0
        ),
        media_ttl_hours=_env_int("WECHAT_BRIDGE_MEDIA_TTL_HOURS", 12, minimum=1, maximum=168),
        media_max_mb=_env_int("WECHAT_BRIDGE_MEDIA_MAX_MB", 256, minimum=16, maximum=4096),
        media_cleanup_interval_seconds=_env_float(
            "WECHAT_BRIDGE_MEDIA_CLEANUP_INTERVAL_SECONDS",
            600.0,
            minimum=60.0,
            maximum=3600.0,
        ),
        companion_enabled=_env_bool("WECHAT_BRIDGE_COMPANION_ENABLED", True),
        companion_api_key=_env("WECHAT_BRIDGE_COMPANION_API_KEY"),
        companion_base_url=_env(
            "WECHAT_BRIDGE_COMPANION_BASE_URL",
            "https://api.deepseek.com/v1",
        )
        or "https://api.deepseek.com/v1",
        companion_model=_env("WECHAT_BRIDGE_COMPANION_MODEL", "deepseek-flash") or "deepseek-flash",
        companion_timeout_seconds=_env_float(
            "WECHAT_BRIDGE_COMPANION_TIMEOUT_SECONDS",
            8.0,
            minimum=2.0,
            maximum=30.0,
        ),
        companion_fallback_enabled=_env_bool("WECHAT_BRIDGE_COMPANION_FALLBACK_ENABLED", True),
        companion_cooldown_seconds=_env_int(
            "WECHAT_BRIDGE_COMPANION_COOLDOWN_SECONDS",
            20,
            minimum=5,
            maximum=600,
        ),
        companion_hourly_limit=_env_int(
            "WECHAT_BRIDGE_COMPANION_HOURLY_LIMIT",
            8,
            minimum=1,
            maximum=60,
        ),
        free_video_limit=_env_int("WECHAT_BRIDGE_FREE_VIDEO_LIMIT", 1, minimum=0, maximum=100),
        gpt_project_name=_env("WECHAT_BRIDGE_GPT_PROJECT_NAME", "Zacks-on-Astra")
        or "Zacks-on-Astra",
        callback_max_mb=_env_int("WECHAT_BRIDGE_CALLBACK_MAX_MB", 80, minimum=1, maximum=512),
        video_send_lock_seconds=_env_float(
            "WECHAT_BRIDGE_VIDEO_SEND_LOCK_SECONDS",
            90.0,
            minimum=20.0,
            maximum=180.0,
        ),
        video_session_ttl_seconds=_env_int(
            "WECHAT_BRIDGE_VIDEO_SESSION_TTL_SECONDS",
            7200,
            minimum=300,
            maximum=86400,
        ),
        video_callback_max_attempts=_env_int(
            "WECHAT_BRIDGE_VIDEO_CALLBACK_MAX_ATTEMPTS",
            5,
            minimum=1,
            maximum=20,
        ),
        phone_video_dir=_env("WECHAT_BRIDGE_PHONE_VIDEO_DIR", "/sdcard/DCIM/WeChatBridge")
        or "/sdcard/DCIM/WeChatBridge",
        public_base_url=_env("WECHAT_BRIDGE_PUBLIC_BASE_URL").rstrip("/"),
        task_lease_ttl_seconds=_env_int(
            "WECHAT_BRIDGE_TASK_LEASE_TTL_SECONDS",
            1800,
            minimum=60,
            maximum=86400,
        ),
        task_max_turns=_env_int(
            "WECHAT_BRIDGE_TASK_MAX_TURNS",
            2,
            minimum=0,
            maximum=20,
        ),
        video_export_max_attempts=_env_int(
            "WECHAT_BRIDGE_VIDEO_EXPORT_MAX_ATTEMPTS",
            3,
            minimum=1,
            maximum=10,
        ),
        video_download_max_wait_attempts=_env_int(
            "WECHAT_BRIDGE_VIDEO_DOWNLOAD_MAX_WAIT_ATTEMPTS",
            12,
            minimum=3,
            maximum=60,
        ),
        pre_video_text_backfill_window_seconds=_env_int(
            "WECHAT_BRIDGE_PRE_VIDEO_TEXT_BACKFILL_WINDOW_SECONDS",
            360,
            minimum=30,
            maximum=1800,
        ),
        full_scan_interval_seconds=_env_int(
            "WECHAT_BRIDGE_FULL_SCAN_INTERVAL_SECONDS",
            300,
            minimum=0,
            maximum=86400,
        ),
        worker_dispatch_enabled=_env_bool("WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED", False),
        worker_claim_ttl_seconds=_env_int(
            "WECHAT_BRIDGE_WORKER_CLAIM_TTL_SECONDS",
            300,
            minimum=30,
            maximum=3600,
        ),
        worker_queue_path=_worker_queue_path(ledger),
        video_progress_updates_enabled=video_progress_updates_enabled(),
        drive_upload_chunk_bytes=_env_int(
            "GOOGLE_DRIVE_UPLOAD_CHUNK_BYTES",
            2 * 1024 * 1024,
            minimum=256 * 1024,
            maximum=16 * 1024 * 1024,
        ),
        drive_upload_chunk_timeout_seconds=_env_float(
            "GOOGLE_DRIVE_UPLOAD_TIMEOUT_SECONDS",
            60.0,
            minimum=10.0,
            maximum=300.0,
        ),
        drive_upload_chunk_attempts=_env_int(
            "GOOGLE_DRIVE_UPLOAD_CHUNK_ATTEMPTS",
            3,
            minimum=1,
            maximum=10,
        ),
        video_precompress_enabled=_env_bool("WECHAT_BRIDGE_VIDEO_PRECOMPRESS_ENABLED", True),
        video_precompress_min_bytes=_env_int(
            "WECHAT_BRIDGE_VIDEO_PRECOMPRESS_MIN_BYTES",
            5 * 1024 * 1024,
            minimum=0,
            maximum=2 * 1024 * 1024 * 1024,
        ),
        video_precompress_timeout_seconds=_env_float(
            "WECHAT_BRIDGE_VIDEO_PRECOMPRESS_TIMEOUT_SECONDS",
            180.0,
            minimum=5.0,
            maximum=1800.0,
        ),
        video_precompress_min_free_bytes=_env_int(
            "WECHAT_BRIDGE_VIDEO_PRECOMPRESS_MIN_FREE_BYTES",
            512 * 1024 * 1024,
            minimum=0,
            maximum=64 * 1024 * 1024 * 1024,
        ),
        worker_wake_targets=parse_worker_wake_targets(
            _env("WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON", "")
        ),
        local_fast_path_enabled=_env_bool("WECHAT_BRIDGE_LOCAL_FAST_PATH_ENABLED", True),
        local_fast_path_timeout_seconds=_env_float(
            "WECHAT_BRIDGE_LOCAL_FAST_PATH_TIMEOUT_SECONDS",
            120.0,
            minimum=5.0,
            maximum=1800.0,
        ),
        local_fast_path_min_free_bytes=_env_int(
            "WECHAT_BRIDGE_LOCAL_FAST_PATH_MIN_FREE_BYTES",
            512 * 1024 * 1024,
            minimum=0,
            maximum=64 * 1024 * 1024 * 1024,
        ),
        media_storage_backend=(_env("WECHAT_BRIDGE_MEDIA_STORAGE_BACKEND", "drive") or "drive")
        .strip()
        .lower(),
    )


def _worker_queue_path(ledger_path: Path) -> Path:
    configured = _env("WECHAT_BRIDGE_WORKER_QUEUE_PATH")
    if configured:
        return Path(configured)
    return Path(ledger_path).with_name("worker_queue.sqlite3")


def _poll_interval_seconds() -> float:
    if _env("WECHAT_BRIDGE_POLL_SECONDS"):
        return _env_float("WECHAT_BRIDGE_POLL_SECONDS", 15.0, minimum=1.0, maximum=60.0)
    return _env_float("WECHAT_BRIDGE_POLL_INTERVAL_SECONDS", 15.0, minimum=1.0, maximum=60.0)
