"""Media TTL, size-cap cleanup, poll defaults, and release pruning."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from pathlib import Path

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.media_cleanup import cleanup_media_directory, protected_media_paths
from wechat_bridge.release_cleanup import prune_old_releases
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings, load_settings

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "deploy/systemd/wechat-bridge.service"
INSTALLER = ROOT / "scripts/install_wechat_bridge.sh"


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
        group_prefixes=(),
        self_display_names=("ZacksBot",),
        mention_names=("ZacksBot",),
        group_video_pair_window_seconds=180,
        ledger_path=tmp_path / "ledger.sqlite3",
        media_dir=tmp_path / "media",
        lock_dir=tmp_path,
        sender_url="http://127.0.0.1:7001/v1/wechat/send",
        reply_token="reply-token",
        webhook_url="https://example.invalid/hook",
        webhook_secret="secret",
        drive_credentials_path="",
        drive_folder_id="",
        video_media_paths=("/sdcard/Movies/WeiXin",),
        poll_interval_seconds=15.0,
        max_lock_seconds=20.0,
        video_export_timeout_seconds=10.0,
        webhook_max_attempts=3,
        drive_max_attempts=3,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
        media_ttl_hours=12,
        media_max_mb=16,
    )
    values.update(overrides)
    return BridgeSettings(**values)


def _write(path: Path, size: int, *, age_hours: float) -> None:
    path.write_bytes(b"x" * size)
    stamp = time.time() - age_hours * 3600
    os.utime(path, (stamp, stamp))


def test_media_cleanup_evicts_stale_and_oversized_files_but_keeps_pending_upload(tmp_path):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    stale = media_dir / "stale.mp4"
    pending = media_dir / "pending.mp4"
    oldest = media_dir / "oldest.mp4"
    newer = media_dir / "newer.mp4"
    _write(stale, 1024, age_hours=13)
    _write(pending, 1024, age_hours=20)
    _write(oldest, 10 * 1024 * 1024, age_hours=2)
    _write(newer, 10 * 1024 * 1024, age_hours=1)

    deleted = cleanup_media_directory(
        media_dir,
        protected_paths=protected_media_paths([str(pending)]),
        ttl_hours=12,
        max_mb=16,
        now=datetime.now(UTC),
    )
    remaining = {path.name for path in media_dir.iterdir()}
    assert stale.name in {path.name for path in deleted}
    assert pending.exists()
    assert "pending.mp4" in remaining
    assert "stale.mp4" not in remaining
    assert "oldest.mp4" not in remaining
    assert "newer.mp4" in remaining


def test_runtime_startup_cleanup_keeps_pending_upload_row(tmp_path):
    settings = _settings(tmp_path, media_ttl_hours=12, media_max_mb=16)
    settings.media_dir.mkdir()
    pending = settings.media_dir / "keep.mp4"
    stale = settings.media_dir / "drop.mp4"
    _write(pending, 2048, age_hours=24)
    _write(stale, 2048, age_hours=24)
    ledger = BridgeLedger(settings.ledger_path)
    ledger.record_inbound(
        {
            "event_id": "pending-upload-1",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-30T06:00:00Z",
            "delivery_status": "pending_upload",
            "local_file_path": str(pending),
            "fingerprint": "video:keep",
        }
    )
    runtime = BridgeRuntime(settings, ledger=ledger)
    assert pending.exists()
    assert not stale.exists()
    runtime.cleanup_media()
    assert pending.exists()


def test_load_settings_defaults_poll_interval_and_media_limits(tmp_path, monkeypatch):
    monkeypatch.delenv("WECHAT_BRIDGE_POLL_SECONDS", raising=False)
    monkeypatch.delenv("WECHAT_BRIDGE_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("WECHAT_BRIDGE_MEDIA_TTL_HOURS", raising=False)
    monkeypatch.delenv("WECHAT_BRIDGE_MEDIA_MAX_MB", raising=False)
    monkeypatch.setenv("WECHAT_BRIDGE_LEDGER_PATH", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setenv("WECHAT_BRIDGE_MEDIA_DIR", str(tmp_path / "media"))
    settings = load_settings()
    assert settings.poll_interval_seconds == 15.0
    assert settings.media_ttl_hours == 12
    assert settings.media_max_mb == 256
    assert settings.video_callback_max_attempts == 5


def test_release_pruning_keeps_two_newest_and_active_target(tmp_path):
    releases = tmp_path / "releases"
    releases.mkdir()
    current = tmp_path / "current"
    names = [
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "cccccccccccccccccccccccccccccccccccccccc",
        "dddddddddddddddddddddddddddddddddddddddd",
    ]
    created: list[Path] = []
    base = time.time() - 400
    for index, name in enumerate(names):
        path = releases / name
        path.mkdir()
        (path / "marker").write_text(name, encoding="utf-8")
        stamp = base + index * 50
        os.utime(path, (stamp, stamp))
        created.append(path)
    current.symlink_to(created[1])
    deleted = prune_old_releases(releases, current, keep=2)
    remaining = sorted(path.name for path in releases.iterdir())
    assert created[1].exists()
    assert current.resolve() == created[1].resolve()
    assert created[3].exists()
    assert created[0].name not in remaining
    assert created[2].name not in remaining
    assert len(remaining) == 2
    assert {path.name for path in deleted} == {created[0].name, created[2].name}


def test_systemd_unit_caps_memory_and_cpu():
    unit = UNIT.read_text(encoding="utf-8")
    installer = INSTALLER.read_text(encoding="utf-8")
    assert "MemoryMax=384M" in unit
    assert "CPUQuota=60%" in unit
    assert "Nice=10" in unit
    assert "TasksMax=64" in unit
    assert "wechat_bridge.release_cleanup" in installer
    assert "--keep 2" in installer
