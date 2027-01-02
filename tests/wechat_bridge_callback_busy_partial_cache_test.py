"""Critical regressions for #439 callback dispatch:

1. device_busy must not burn attempt_count (enqueue + tick retries while locked).
2. Interrupted/partial cache files must not be reused as complete videos.
3. In-flight downloads record local_file_path so cleanup cannot unlink them.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

from wechat_bridge.device_lock import DeviceLock
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.replies import ReplyService
from wechat_bridge.settings import load_settings
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_send import NativeVideoSender


class _RecordingReplySender:
    def send(self, **kwargs):
        return {"success": True, "sent_count": len(kwargs.get("messages") or [1])}

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


class _RecordingDrive:
    def __init__(self, payload: bytes = b"complete-mp4-payload"):
        self.payload = payload
        self.downloads: list[str] = []

    def download(self, file_id: str, destination: Path, *, max_bytes: int) -> Path:
        self.downloads.append(file_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.payload)
        return destination


class _SlowDrive:
    def __init__(self, payload: bytes = b"slow-mp4-payload", *, hold_seconds: float = 0.4):
        self.payload = payload
        self.hold_seconds = hold_seconds
        self.downloads: list[str] = []
        self.started = threading.Event()

    def download(self, file_id: str, destination: Path, *, max_bytes: int) -> Path:
        self.downloads.append(file_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Create the on-disk target immediately so cleanup can see it while we "download".
        with destination.open("wb") as handle:
            handle.write(b"PARTIAL")
            handle.flush()
            self.started.set()
            time.sleep(self.hold_seconds)
            handle.seek(0)
            handle.truncate(0)
            handle.write(self.payload)
        return destination


class _Surface:
    def __init__(self, events: list[str] | None = None):
        self.events = events if events is not None else []
        self.opened: list[str] = []

    def open_chat(self, chat_name: str) -> bool:
        self.opened.append(chat_name)
        self.events.append(f"open_chat:{chat_name}")
        return True

    def send_album_video(self, expected_duration_seconds: int | None = None) -> None:
        self.events.append("send_album_video")

    def send_text_in_open_chat(self, text: str) -> bool:
        self.events.append(f"inline_caption:{text}")
        return True

    def close(self) -> None:
        return None


def _make_settings(tmp_path: Path):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_VIDEO_CALLBACK_TOKEN": "callback-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_GROUP_PREFIXES": "Zacks,zacks",
        "WECHAT_BRIDGE_COMPANION_ENABLED": "false",
    }
    with patch.dict(os.environ, env, clear=False):
        settings = load_settings()
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


def _native(surface: _Surface, *, pusher=None) -> NativeVideoSender:
    return NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=pusher or (lambda device, path, remote: remote),
        scanner=lambda device, remote: None,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
        duration_reader=lambda _path: 30,
    )


def test_device_busy_does_not_burn_attempts_across_enqueue_and_tick_retries(tmp_path: Path):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    drive = _RecordingDrive()
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=_native(_Surface()),
        replies=ReplyService(ledger, _RecordingReplySender(), "phone"),
    )

    holder = DeviceLock("phone", settings.lock_dir, owner="reader-hold")
    assert holder.acquire(timeout=0) is True
    try:
        status_code, payload = callbacks.enqueue(
            receiver="Tt",
            file_id="drive-busy",
            caption="成品好了",
            idempotency_key="cb-busy-budget",
        )
        assert status_code == 202
        assert payload["queued"] is True
        assert payload["error"] == "device_busy"
        row = ledger.get_video_callback("cb-busy-budget")
        assert row is not None
        assert row["status"] == "not_submitted"
        assert int(row["attempt_count"]) == 0

        # One tick can call dispatch_due multiple times while the lock is still held.
        for _ in range(3):
            callbacks.dispatch_due()
        row = ledger.get_video_callback("cb-busy-budget")
        assert row is not None
        assert row["status"] == "not_submitted"
        assert int(row["attempt_count"]) == 0
        assert row.get("last_error") == "device_busy"
    finally:
        holder.release()

    callbacks.dispatch_due()
    row = ledger.get_video_callback("cb-busy-budget")
    assert row is not None
    assert row["status"] == "sent"
    assert int(row["attempt_count"]) == 1
    assert drive.downloads == ["drive-busy"]


def test_interrupted_partial_cache_is_not_reused_as_complete_video(tmp_path: Path):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    pushed: list[bytes] = []
    drive = _RecordingDrive(b"FULL-VIDEO-BYTES")
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=_native(
            _Surface(),
            pusher=lambda device, path, remote: pushed.append(Path(path).read_bytes()) or remote,
        ),
        replies=ReplyService(ledger, _RecordingReplySender(), "phone"),
    )

    key = "cb-partial-reuse"
    ledger.claim_video_callback(
        idempotency_key=key,
        payload_hash_value="hash-partial",
        receiver="Tt",
        file_id="fid-partial",
        caption=None,
        filename="video.mp4",
    )
    destination = settings.media_dir / "callback"
    destination.mkdir(parents=True, exist_ok=True)
    material = f"{key}\0fid-partial"
    digest = hashlib.sha256(material.encode()).hexdigest()
    partial = destination / f"{digest}.mp4"
    partial.write_bytes(b"TRUNC")
    ledger.mark_video_callback(key, "downloading", local_file_path=str(partial))

    recovered = ledger.recover_interrupted_callbacks()
    assert recovered == 1
    row = ledger.get_video_callback(key)
    assert row is not None
    assert row["status"] == "queued"
    assert not (row.get("local_file_path") or "").strip()
    assert partial.exists() is False

    callbacks.dispatch(key)
    row = ledger.get_video_callback(key)
    assert row is not None
    assert row["status"] == "sent"
    assert drive.downloads == ["fid-partial"]
    assert pushed == [b"FULL-VIDEO-BYTES"]


def test_cleanup_stale_local_preserves_in_flight_download_path(tmp_path: Path):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    drive = _SlowDrive(hold_seconds=0.5)
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=_native(_Surface()),
        replies=ReplyService(ledger, _RecordingReplySender(), "phone"),
    )

    key = "cb-inflight-cleanup"
    ledger.claim_video_callback(
        idempotency_key=key,
        payload_hash_value="hash-inflight",
        receiver="Tt",
        file_id="fid-inflight",
        caption=None,
        filename="video.mp4",
    )

    result: dict = {}
    error: list[BaseException] = []

    def _run() -> None:
        try:
            result.update(callbacks.dispatch(key))
        except BaseException as exc:  # pragma: no cover - surfaced below
            error.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    assert drive.started.wait(2.0) is True
    # Give _download time to mark local_file_path before bytes finish writing.
    time.sleep(0.05)
    row = ledger.get_video_callback(key)
    assert row is not None
    assert row["status"] == "downloading"
    path = str(row.get("local_file_path") or "")
    assert path
    assert Path(path).parent == settings.media_dir / "callback"

    callbacks.cleanup_stale_local(max_age_hours=24.0)
    assert Path(path).exists() is True

    worker.join(timeout=3.0)
    assert error == []
    assert result.get("success") is True
    final = ledger.get_video_callback(key)
    assert final is not None
    assert final["status"] == "sent"
