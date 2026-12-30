"""Video callback idempotency, Drive download mock, native send mock, and cleanup."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.drive import DriveClient
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_send import NativeVideoSender, VideoSendError


class FakeSender:
    def send(self, **kwargs):
        return {"success": True, "sent_count": 1}

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


class FakeDrive:
    def __init__(self, payload: bytes = b"video-bytes"):
        self.payload = payload
        self.downloads = []

    def download(self, file_id, destination: Path, *, max_bytes: int):
        self.downloads.append(file_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.payload)
        return destination


class FakeVideoSurface:
    def __init__(self):
        self.opened = []
        self.sent = 0

    def open_chat(self, chat_name: str) -> bool:
        self.opened.append(chat_name)
        return True

    def send_album_video(self, expected_duration_seconds=None) -> None:
        self.sent += 1
        self.expected_duration_seconds = expected_duration_seconds

    def close(self) -> None:
        return None


def _runtime(tmp_path, drive, sender_impl):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_VIDEO_CALLBACK_TOKEN": "callback-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_COMPANION_ENABLED": "false",
    }
    patcher = patch.dict(os.environ, env, clear=False)
    patcher.start()
    settings = load_settings()
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    ledger = BridgeLedger(settings.ledger_path)
    replies = ReplyService(ledger, FakeSender(), "phone")
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=sender_impl,
        replies=replies,
    )
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
        drive=drive,
        callbacks=callbacks,
    )
    bridge_app.RUNTIME = runtime
    return runtime, patcher, TestClient(bridge_app.app)


def test_drive_download_writes_original_bytes(tmp_path):
    class FakeResponse:
        def __init__(self, status_code, payload=None, chunks=None):
            self.status_code = status_code
            self._payload = payload or {}
            self._chunks = chunks or []

        def json(self):
            return dict(self._payload)

        def iter_content(self, chunk_size=65536):
            yield from self._chunks

    class FakeSession:
        def __init__(self):
            self.calls = []

        def get(self, url, headers, params, timeout, stream=False):
            self.calls.append({"url": url, "params": params, "stream": stream})
            if params.get("alt") == "media":
                return FakeResponse(200, chunks=[b"abc", b"def"])
            return FakeResponse(200, payload={"id": "file-1", "size": 6})

        def post(self, *args, **kwargs):
            raise AssertionError("token refresh should be stubbed")

    client = DriveClient("/tmp/missing.json", "folder", session=FakeSession())
    client.access_token = lambda: "token"  # type: ignore[method-assign]
    destination = tmp_path / "out.mp4"
    path = client.download("file-1", destination, max_bytes=1024)
    assert path.read_bytes() == b"abcdef"


def test_native_video_send_pushes_scans_and_cleans_phone_file(tmp_path):
    local = tmp_path / "clip.mp4"
    local.write_bytes(b"video")
    pushed = []
    scanned = []
    removed = []
    surface = FakeVideoSurface()

    sender = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=lambda device, path, remote: pushed.append(remote) or remote,
        scanner=lambda device, remote: scanned.append(remote),
        remover=lambda device, remote: removed.append(remote),
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
    )
    remote = sender.send(receiver="Tt", local_path=local)
    assert surface.opened == ["Tt"]
    assert surface.sent == 1
    assert pushed and pushed[0].startswith("/sdcard/DCIM/WeChatBridge/")
    assert scanned == [remote]
    sender.cleanup_remote(remote)
    assert removed == [remote]


def test_video_callback_is_idempotent_and_cleans_local_file(tmp_path):
    drive = FakeDrive()
    surface = FakeVideoSurface()
    pushed = []
    native = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=lambda device, path, remote: pushed.append((path, remote)) or remote,
        scanner=lambda device, remote: None,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
    )
    runtime, patcher, client = _runtime(tmp_path, drive, native)
    try:
        denied = client.post(
            "/v1/wechat/video-callback",
            json={"receiver": "Tt", "file_id": "file-1"},
        )
        assert denied.status_code == 401
        first = client.post(
            "/v1/wechat/video-callback",
            headers={"Authorization": "Bearer callback-token"},
            json={
                "receiver": "Tt",
                "file_id": "file-1",
                "caption": "看这段",
                "idempotency_key": "cb-1",
            },
        )
        assert first.status_code == 200
        assert first.json()["success"] is True
        assert first.json()["native_video"] is True
        second = client.post(
            "/v1/wechat/video-callback",
            headers={"Authorization": "Bearer callback-token"},
            json={
                "receiver": "Tt",
                "file_id": "file-1",
                "caption": "看这段",
                "idempotency_key": "cb-1",
            },
        )
        assert second.status_code == 200
        assert second.json()["replayed"] is True
        assert drive.downloads == ["file-1"]
        assert surface.sent == 1
        leftovers = list((tmp_path / "media" / "callback").glob("*"))
        assert leftovers == []
        assert runtime.ledger.get_video_callback("cb-1")["status"] == "sent"
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_healthz_reports_companion_status(tmp_path):
    drive = FakeDrive()
    native = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: FakeVideoSurface(),
        sleeper=lambda _delay: None,
    )
    _runtime_obj, patcher, client = _runtime(tmp_path, drive, native)
    try:
        payload = client.get("/healthz").json()
        assert "companion" in payload
        assert payload["companion"]["configured"] is False
        assert payload["gpt_project_name"]
        quota = client.get(
            "/v1/wechat/quota",
            headers={"Authorization": "Bearer reply-token"},
            params={"user": "Tt"},
        )
        assert quota.status_code == 200
        assert quota.json()["free_limit"] == 1
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None


def test_video_callback_stops_after_max_attempts(tmp_path, monkeypatch):
    monkeypatch.setenv("WECHAT_BRIDGE_VIDEO_CALLBACK_MAX_ATTEMPTS", "1")
    drive = FakeDrive()

    class FailingSurface:
        def open_chat(self, chat_name: str) -> bool:
            return True

        def send_album_video(self, expected_duration_seconds=None) -> None:
            raise VideoSendError("gallery_video_missing", retryable=True)

        def close(self) -> None:
            return None

    native = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=FailingSurface,
        pusher=lambda device, path, remote: remote,
        scanner=lambda device, remote: None,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
    )
    runtime, patcher, client = _runtime(tmp_path, drive, native)
    try:
        response = client.post(
            "/v1/wechat/video-callback",
            headers={"Authorization": "Bearer callback-token"},
            json={"receiver": "Tt", "file_id": "file-1", "idempotency_key": "cb-cap"},
        )
        assert response.status_code == 409
        stored = runtime.ledger.get_video_callback("cb-cap")
        assert stored is not None
        assert stored["status"] == "failed"
        assert stored["next_attempt_at"] is None
        retry = runtime.callbacks.dispatch("cb-cap")
        assert retry["success"] is False
        leftovers = list((tmp_path / "media" / "callback").glob("*"))
        assert leftovers == []
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
