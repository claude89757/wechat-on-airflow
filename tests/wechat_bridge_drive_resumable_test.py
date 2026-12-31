"""Chunked resumable Google Drive upload and non-blocking runtime tests."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
import requests

from wechat_bridge.drive import (
    RESUMABLE_CHUNK_GRANULARITY,
    DriveClient,
    DriveUploadError,
    normalize_chunk_size,
    parse_range_header,
    upload_with_retry,
)
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}

    def json(self) -> dict:
        return dict(self._payload)


def _write_oauth_creds(path: Path) -> Path:
    creds = path / "oauth.json"
    creds.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    return creds


class ChunkedDriveSession:
    """Simulated Google Drive resumable upload endpoint supporting 308/Range/404/410."""

    def __init__(
        self,
        *,
        fail_put_calls: dict[int, Exception | FakeResponse] | None = None,
        expired_sessions: set[str] | None = None,
    ):
        self.calls: list[dict] = []
        self.sessions: dict[str, bytearray] = {}
        self.expected_sizes: dict[str, int] = {}
        self.expired_sessions: set[str] = set(expired_sessions or set())
        self.fail_put_calls: dict[int, Exception | FakeResponse] = dict(fail_put_calls or {})
        self.put_count = 0
        self.session_seq = 0

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append({"method": "POST", "url": url, "headers": dict(headers or {})})
        if "oauth2" in url or url.endswith("/token"):
            return FakeResponse(200, {"access_token": "tok-1", "expires_in": 3600})
        self.session_seq += 1
        uri = f"https://upload.example.invalid/session-{self.session_seq}"
        self.sessions[uri] = bytearray()
        self.expected_sizes[uri] = int((headers or {}).get("X-Upload-Content-Length", "0"))
        return FakeResponse(200, headers={"Location": uri})

    def put(self, url, data=None, headers=None, timeout=None):
        self.put_count += 1
        hdrs = dict(headers or {})
        content_range = hdrs.get("Content-Range", "")
        self.calls.append(
            {
                "method": "PUT",
                "url": url,
                "content_range": content_range,
                "length": len(data) if isinstance(data, bytes | bytearray) else None,
                "timeout": timeout,
            }
        )
        if self.put_count in self.fail_put_calls:
            outcome = self.fail_put_calls.pop(self.put_count)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        if url in self.expired_sessions or url not in self.sessions:
            return FakeResponse(404)

        buf = self.sessions[url]
        total = self.expected_sizes[url]

        # Offset probe: Content-Range: bytes */total
        if content_range.startswith("bytes */"):
            if len(buf) >= total and total > 0:
                return FakeResponse(
                    200,
                    {
                        "id": "file-done",
                        "webViewLink": "https://drive.google.com/file/d/file-done/view",
                    },
                )
            range_hdr = {"Range": f"bytes=0-{len(buf) - 1}"} if len(buf) > 0 else {}
            return FakeResponse(308, headers=range_hdr)

        # Data chunk: Content-Range: bytes start-end/total
        assert content_range.startswith("bytes ")
        span, _tot = content_range[len("bytes ") :].split("/", 1)
        start_s, end_s = span.split("-", 1)
        start, end = int(start_s), int(end_s)
        chunk = bytes(data or b"")
        assert len(chunk) == end - start + 1
        assert start == len(buf), f"expected start={len(buf)}, got {start}"
        buf.extend(chunk)
        if len(buf) < total:
            return FakeResponse(308, headers={"Range": f"bytes=0-{len(buf) - 1}"})
        return FakeResponse(
            200,
            {
                "id": "file-chunked",
                "webViewLink": "https://drive.google.com/file/d/file-chunked/view",
            },
        )


def test_chunk_helpers():
    assert normalize_chunk_size(100) == RESUMABLE_CHUNK_GRANULARITY
    assert normalize_chunk_size(300 * 1024) == RESUMABLE_CHUNK_GRANULARITY
    assert normalize_chunk_size(512 * 1024) == 512 * 1024
    assert parse_range_header("bytes=0-262143") == 262144
    assert parse_range_header("BYTES = 0-524287") == 524288
    assert parse_range_header(None) is None


def test_chunked_resumable_upload_sends_multiple_chunks_and_clears_session(tmp_path):
    creds = _write_oauth_creds(tmp_path)
    video = tmp_path / "sample.mp4"
    payload = b"A" * (256 * 1024) + b"B" * (256 * 1024) + b"C" * (88 * 1024)
    video.write_bytes(payload)

    session = ChunkedDriveSession()
    client = DriveClient(
        str(creds),
        "folder-1",
        session=session,
        auth_mode="oauth",
        chunk_size=256 * 1024,
        chunk_timeout=45.0,
    )
    recorded_uris: list[str | None] = []
    result = client.upload(video, on_session_uri=recorded_uris.append, sleeper=lambda _: None)

    assert result["file_id"] == "file-chunked"
    assert recorded_uris == ["https://upload.example.invalid/session-1", None]
    assert bytes(session.sessions["https://upload.example.invalid/session-1"]) == payload
    put_ranges = [c["content_range"] for c in session.calls if c["method"] == "PUT"]
    assert put_ranges == [
        "bytes 0-262143/614400",
        "bytes 262144-524287/614400",
        "bytes 524288-614399/614400",
    ]


def test_chunked_upload_resumes_from_confirmed_offset_after_read_timeout(tmp_path):
    creds = _write_oauth_creds(tmp_path)
    video = tmp_path / "sample.mp4"
    payload = b"1" * (256 * 1024) + b"2" * (256 * 1024) + b"3" * 1024
    video.write_bytes(payload)

    # PUT #1 (chunk 0) succeeds -> 308.
    # PUT #2 (chunk 1) raises ReadTimeout.
    # PUT #3 is offset probe (bytes */total) -> returns 308 Range: bytes=0-262143.
    # PUT #4 (chunk 1 retry) succeeds -> 308.
    # PUT #5 (chunk 2) succeeds -> 200.
    session = ChunkedDriveSession(fail_put_calls={2: requests.ReadTimeout("proxy stalled")})
    client = DriveClient(
        str(creds),
        "folder-1",
        session=session,
        auth_mode="oauth",
        chunk_size=256 * 1024,
        chunk_attempts=3,
    )
    sleeps: list[float] = []
    result = client.upload(video, sleeper=sleeps.append)

    assert result["file_id"] == "file-chunked"
    assert sleeps == [1.0]
    assert bytes(session.sessions["https://upload.example.invalid/session-1"]) == payload
    put_ranges = [c["content_range"] for c in session.calls if c["method"] == "PUT"]
    assert put_ranges == [
        f"bytes 0-262143/{len(payload)}",
        f"bytes 262144-524287/{len(payload)}",
        f"bytes */{len(payload)}",
        f"bytes 262144-524287/{len(payload)}",
        f"bytes 524288-{len(payload) - 1}/{len(payload)}",
    ]


def test_persisted_session_uri_resumes_across_retries_without_restarting(tmp_path):
    creds = _write_oauth_creds(tmp_path)
    video = tmp_path / "sample.mp4"
    payload = b"X" * (256 * 1024) + b"Y" * (256 * 1024)
    video.write_bytes(payload)

    # First upload fails after chunk 0 with chunk_attempts=1 so session_uri remains persisted.
    session = ChunkedDriveSession(fail_put_calls={2: requests.ReadTimeout("timeout on chunk 1")})
    client = DriveClient(
        str(creds),
        "folder-1",
        session=session,
        auth_mode="oauth",
        chunk_size=256 * 1024,
        chunk_attempts=1,
    )
    saved_uri: list[str | None] = []
    with pytest.raises(DriveUploadError) as exc_info:
        client.upload(video, on_session_uri=saved_uri.append, sleeper=lambda _: None)
    assert exc_info.value.retryable is True
    assert saved_uri == ["https://upload.example.invalid/session-1"]

    # Second upload passes persisted session_uri -> probes offset -> only sends chunk 1!
    result = upload_with_retry(
        client,
        video,
        attempts=2,
        sleeper=lambda _: None,
        session_uri=saved_uri[-1],
        on_session_uri=saved_uri.append,
    )
    assert result["file_id"] == "file-chunked"
    assert saved_uri[-1] is None
    assert session.session_seq == 1  # Never created a second session!
    assert bytes(session.sessions["https://upload.example.invalid/session-1"]) == payload


def test_expired_session_404_or_410_restarts_fresh_session(tmp_path):
    creds = _write_oauth_creds(tmp_path)
    video = tmp_path / "sample.mp4"
    payload = b"Z" * (256 * 1024) + b"W" * 4096
    video.write_bytes(payload)

    # Pass an expired session_uri -> initial probe returns 404 -> starts session-1 fresh.
    # Also simulate 410 mid-upload on session-1's chunk 2 -> restarts session-2 fresh and completes.
    session = ChunkedDriveSession(
        expired_sessions={"https://upload.example.invalid/stale"},
        fail_put_calls={3: FakeResponse(410)},
    )
    client = DriveClient(
        str(creds),
        "folder-1",
        session=session,
        auth_mode="oauth",
        chunk_size=256 * 1024,
    )
    uris: list[str | None] = []
    result = client.upload(
        video,
        session_uri="https://upload.example.invalid/stale",
        on_session_uri=uris.append,
        sleeper=lambda _: None,
    )
    assert result["file_id"] == "file-chunked"
    assert session.session_seq == 2
    assert uris == [
        None,
        "https://upload.example.invalid/session-1",
        None,
        "https://upload.example.invalid/session-2",
        None,
    ]
    assert bytes(session.sessions["https://upload.example.invalid/session-2"]) == payload


class _StubReplyService:
    def __init__(self):
        self.enqueued: list[dict] = []
        self.dispatch_calls = 0

    def enqueue(self, *, receiver, messages, device_name, idempotency_key):
        self.enqueued.append(
            {
                "receiver": receiver,
                "messages": list(messages),
                "idempotency_key": idempotency_key,
            }
        )
        return 200, {"ok": True}

    def dispatch_due(self):
        self.dispatch_calls += 1


class _StubCallbackService:
    def cleanup_stale_local(self):
        pass

    def dispatch_due(self):
        pass


class _StubCompanion:
    def reply(self, text, *, history=None, group=False):
        return f"收到：{text}"


class _BlockingDrive:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def upload(
        self,
        local_path: Path,
        *,
        remote_name: str | None = None,
        session_uri: str | None = None,
        on_session_uri=None,
        sleeper=None,
    ) -> dict[str, str]:
        self.calls += 1
        if on_session_uri is not None:
            on_session_uri("https://upload.example.invalid/live-session")
        self.started.set()
        assert self.release.wait(timeout=5.0), "test timed out waiting to release upload"
        if on_session_uri is not None:
            on_session_uri(None)
        return {
            "file_id": "file-unblocked",
            "web_view_link": "https://drive.google.com/file/d/file-unblocked/view",
        }


def _make_settings(tmp_path: Path) -> BridgeSettings:
    return BridgeSettings(
        device_name="",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=(),
        group_prefixes=(),
        self_display_names=("zacks",),
        mention_names=("zacks",),
        group_video_pair_window_seconds=180,
        ledger_path=tmp_path / "ledger.sqlite3",
        media_dir=tmp_path / "media",
        lock_dir=tmp_path / "locks",
        sender_url="http://127.0.0.1:7001/v1/wechat/send",
        reply_token="token",
        webhook_url="",
        webhook_secret="",
        drive_credentials_path="",
        drive_folder_id="",
        video_media_paths=("/sdcard/Movies/WeiXin",),
        poll_interval_seconds=0.05,
        max_lock_seconds=10.0,
        video_export_timeout_seconds=25.0,
        webhook_max_attempts=2,
        drive_max_attempts=3,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=10.0,
        companion_enabled=True,
        worker_dispatch_enabled=True,
        worker_queue_path=tmp_path / "worker_queue.sqlite3",
    )


def test_slow_drive_upload_does_not_block_other_webhooks_or_replies(tmp_path):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    video_path = settings.media_dir / "ea448a569566.mp4"
    video_path.parent.mkdir(parents=True, exist_ok=True)
    video_path.write_bytes(b"fake-22mb-video")

    ledger.record_inbound(
        {
            "event_id": "ea448a569566",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T13:42:29Z",
            "local_file_path": str(video_path),
            "delivery_status": "pending_upload",
            "fingerprint": "fp-video-1",
            "paired_text": "MAR",
        }
    )
    ledger.record_inbound(
        {
            "event_id": "a02711f079c7",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "text",
            "text": "这个什么歌",
            "received_at": "2026-12-31T14:26:48Z",
            "delivery_status": "pending_webhook",
            "fingerprint": "fp-text-1",
        }
    )

    drive = _BlockingDrive()
    replies = _StubReplyService()
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
        drive=drive,
        companion=_StubCompanion(),
        callbacks=_StubCallbackService(),
    )
    runtime.start()
    try:
        assert drive.started.wait(timeout=3.0), "background upload thread did not start"

        # While Drive upload is STILL blocked inside drive.upload(), text message must be delivered!
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            text_row = ledger.get_inbound("a02711f079c7")
            if text_row and text_row["delivery_status"] == "delivered":
                break
            time.sleep(0.02)

        text_row = ledger.get_inbound("a02711f079c7")
        video_row = ledger.get_inbound("ea448a569566")
        assert text_row is not None and text_row["delivery_status"] == "delivered"
        assert len(replies.enqueued) == 1
        assert replies.enqueued[0]["receiver"] == "Tt"
        assert "这个什么歌" in replies.enqueued[0]["messages"][0]
        # Video upload is still in flight and already persisted its resumable session URI.
        assert video_row is not None and video_row["delivery_status"] == "pending_upload"
        assert (
            video_row["drive_upload_session_uri"] == "https://upload.example.invalid/live-session"
        )

        # Release the stalled Drive upload and verify it completes & clears session URI.
        drive.release.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            video_row = ledger.get_inbound("ea448a569566")
            if video_row and video_row["google_drive_file_id"] == "file-unblocked":
                break
            time.sleep(0.02)

        video_row = ledger.get_inbound("ea448a569566")
        assert video_row is not None
        assert video_row["google_drive_file_id"] == "file-unblocked"
        assert video_row["drive_upload_session_uri"] is None
    finally:
        drive.release.set()
        runtime.stop()
