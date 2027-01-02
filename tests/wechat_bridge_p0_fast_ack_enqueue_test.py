"""Regression tests for P0 PR-A: fast video ack before export, instant post-upload enqueue, and stage logs."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from wechat_bridge.device_lock import phone_busy
from wechat_bridge.reader import IncomingMessage
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
        group_prefixes=("Zacks",),
        self_display_names=("ZacksBot", "Zacks"),
        mention_names=("ZacksBot", "Zacks"),
        group_video_pair_window_seconds=180,
        pre_video_text_backfill_window_seconds=360,
        ledger_path=tmp_path / "ledger.sqlite3",
        worker_queue_path=tmp_path / "worker_queue.sqlite3",
        media_dir=tmp_path / "media",
        lock_dir=tmp_path,
        sender_url="http://127.0.0.1:7001/v1/wechat/send",
        reply_token="reply-token",
        webhook_url="",
        webhook_secret="",
        worker_dispatch_enabled=True,
        drive_credentials_path="",
        drive_folder_id="",
        video_media_paths=("/sdcard/Movies/WeiXin",),
        poll_interval_seconds=4.0,
        max_lock_seconds=20.0,
        video_export_timeout_seconds=25.0,
        webhook_max_attempts=3,
        drive_max_attempts=3,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
        companion_enabled=False,
        companion_fallback_enabled=False,
    )
    values.update(overrides)
    return BridgeSettings(**values)


class _EmptyNotifications:
    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        del allowlisted_chats, self_display_names, group_prefixes
        return []


class _FakeDrive:
    def __init__(self, delay_seconds: float = 0.0):
        self.delay_seconds = delay_seconds
        self.calls: list[str] = []

    def upload(self, path: Path, *, remote_name: str = "", **kwargs) -> dict[str, str]:
        del path, kwargs
        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)
        self.calls.append(remote_name)
        return {
            "file_id": f"drive-file-{len(self.calls)}",
            "web_view_link": f"https://drive.google.com/file/d/drive-file-{len(self.calls)}/view",
        }


def test_video_ack_dispatched_off_lock_before_video_export(tmp_path: Path, monkeypatch) -> None:
    """Video ack must run after chat_lock is released and BEFORE export_pending acquires the lock."""
    settings = _settings(tmp_path)
    runtime = BridgeRuntime(settings)
    runtime.reader.notification_surface = _EmptyNotifications()
    runtime.callbacks.dispatch_due = lambda: None  # type: ignore[method-assign]
    monkeypatch.setattr("wechat_bridge.runtime.time.sleep", lambda _s: None)

    events: list[str] = []
    ack_saw_phone_busy: list[bool] = []

    def fake_send(*, receiver: str, messages: list[str], device_name: str, idempotency_key: str):
        del messages, device_name
        assert idempotency_key.startswith("video-ack:")
        ack_saw_phone_busy.append(phone_busy("phone", tmp_path))
        events.append(f"ack_send:{receiver}")
        return {"success": True, "sent_count": 1}

    runtime.replies.sender.send = fake_send  # type: ignore[method-assign]

    class _Surface:
        def target_chats(self, allowlisted_chats, group_prefixes):
            del allowlisted_chats, group_prefixes
            return ["Tt"]

        def collect_chat(self, chat_name, allowlisted_chats, self_display_names, group_prefixes):
            del allowlisted_chats, self_display_names, group_prefixes
            events.append(f"read:{chat_name}")
            return [
                IncomingMessage(
                    chat_name="Tt",
                    sender="Tt",
                    message_type="video",
                    text="[视频]",
                    received_at="2027-01-02T06:17:35Z",
                    fingerprint="vid-fast-ack-1",
                    duration_seconds=30,
                )
            ]

        def save_target_video(self, chat_name: str, **kwargs) -> None:
            del kwargs
            events.append(f"export_save:{chat_name}")

        def save_latest_video(self, chat_name: str) -> None:
            events.append(f"export_save:{chat_name}")

        def close(self) -> None:
            return None

    def fake_export(**kwargs):
        kwargs["save_video"]()
        path = settings.media_dir / f"{kwargs['event_id']}.mp4"
        path.write_bytes(b"mp4-bytes")
        return path

    monkeypatch.setattr("wechat_bridge.reader.export_video", fake_export)
    runtime.reader.chat_surface_factory = lambda: _Surface()

    runtime._sweep_phone()

    assert events == ["read:Tt", "ack_send:Tt", "export_save:Tt"]
    assert ack_saw_phone_busy == [False]
    assert phone_busy("phone", tmp_path) is False


def test_queued_video_ack_dispatched_before_dedicated_export(tmp_path: Path, monkeypatch) -> None:
    """Even when a video-ack is already queued in ledger, dispatch_due runs before dedicated export."""
    settings = _settings(tmp_path)
    runtime = BridgeRuntime(settings)
    runtime.reader.notification_surface = _EmptyNotifications()
    runtime.callbacks.dispatch_due = lambda: None  # type: ignore[method-assign]
    monkeypatch.setattr("wechat_bridge.runtime.time.sleep", lambda _s: None)

    runtime.ledger.record_inbound(
        {
            "event_id": "vid-queued-ack-1",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2027-01-02T06:17:35Z",
            "delivery_status": "pending_export",
            "fingerprint": "vid-queued-ack-1",
        }
    )
    runtime.ledger.claim_reply(
        idempotency_key="video-ack:vid-queued-ack-1",
        payload_hash_value="hash-ack-1",
        receiver="Tt",
        messages=["收到视频了，我先看一下。"],
        device_name="phone",
    )

    events: list[str] = []

    def fake_send(*, receiver: str, messages: list[str], device_name: str, idempotency_key: str):
        del messages, device_name, idempotency_key
        assert phone_busy("phone", tmp_path) is False
        events.append(f"ack_send:{receiver}")
        return {"success": True, "sent_count": 1}

    runtime.replies.sender.send = fake_send  # type: ignore[method-assign]

    class _Surface:
        def target_chats(self, allowlisted_chats, group_prefixes):
            del allowlisted_chats, group_prefixes
            return []

        def collect_chat(self, chat_name, allowlisted_chats, self_display_names, group_prefixes):
            del chat_name, allowlisted_chats, self_display_names, group_prefixes
            return []

        def save_target_video(self, chat_name: str, **kwargs) -> None:
            del kwargs
            events.append(f"export_save:{chat_name}")

        def save_latest_video(self, chat_name: str) -> None:
            events.append(f"export_save:{chat_name}")

        def close(self) -> None:
            return None

    def fake_export(**kwargs):
        kwargs["save_video"]()
        path = settings.media_dir / f"{kwargs['event_id']}.mp4"
        path.write_bytes(b"mp4-bytes")
        return path

    monkeypatch.setattr("wechat_bridge.reader.export_video", fake_export)
    runtime.reader.chat_surface_factory = lambda: _Surface()

    runtime._sweep_phone()

    assert events == ["ack_send:Tt", "export_save:Tt"]


def test_background_upload_immediately_enqueues_worker_task(tmp_path: Path) -> None:
    """When background upload marks pending_webhook, worker task is enqueued immediately without main loop."""
    settings = _settings(
        tmp_path,
        drive_credentials_path=str(tmp_path / "creds.json"),
        drive_folder_id="folder-123",
    )
    fake_drive = _FakeDrive(delay_seconds=0.02)
    runtime = BridgeRuntime(settings, drive=fake_drive)

    media_file = settings.media_dir / "vid-instant-enqueue.mp4"
    media_file.write_bytes(b"video-data")
    _outcome, recorded_row = runtime.ledger.record_inbound(
        {
            "event_id": "vid-instant-enqueue",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "paired_text": "请剪辑成适合朋友圈的短视频",
            "received_at": "2027-01-02T06:17:35Z",
            "local_file_path": str(media_file),
            "delivery_status": "pending_upload",
            "fingerprint": "vid-instant-enqueue",
        }
    )
    runtime.reader._issue_task_lease(recorded_row)

    started = time.monotonic()
    upload_thread = threading.Thread(target=runtime._upload_videos)
    upload_thread.start()
    upload_thread.join(timeout=5.0)
    elapsed = time.monotonic() - started

    assert not upload_thread.is_alive()
    assert elapsed < 1.0
    row = runtime.ledger.get_inbound("vid-instant-enqueue")
    assert row is not None
    assert row["delivery_status"] == "delivered"
    assert row["google_drive_file_id"] == "drive-file-1"
    outcome, claimed = runtime.worker_queue.store.claim(worker_id="astra-worker-1")
    assert outcome == "claimed"
    assert claimed is not None
    assert claimed["event_id"] == "vid-instant-enqueue"


def test_concurrent_deliver_webhooks_is_thread_safe(tmp_path: Path) -> None:
    """Concurrent _deliver_webhooks calls from main & upload threads never double-enqueue."""
    settings = _settings(tmp_path)
    runtime = BridgeRuntime(settings)
    _outcome, recorded_row = runtime.ledger.record_inbound(
        {
            "event_id": "vid-race-guard",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2027-01-02T06:17:35Z",
            "google_drive_file_id": "drive-race-1",
            "google_drive_web_view_link": "https://drive.google.com/file/d/drive-race-1/view",
            "delivery_status": "pending_webhook",
            "fingerprint": "vid-race-guard",
        }
    )
    runtime.reader._issue_task_lease(recorded_row)

    enqueue_calls: list[str] = []
    original_enqueue = runtime.worker_queue.enqueue_task

    def slow_enqueue(payload: dict):
        time.sleep(0.05)
        enqueue_calls.append(str(payload["event_id"]))
        return original_enqueue(payload)

    runtime.worker_queue.enqueue_task = slow_enqueue  # type: ignore[method-assign]

    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=2.0)
            runtime._deliver_webhooks()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert errors == []
    assert enqueue_calls == ["vid-race-guard"]


def test_video_pipeline_stage_logs_emitted_end_to_end(tmp_path: Path, monkeypatch, caplog) -> None:
    """Structured stage transition logs cover pending_export -> export_started -> uploading -> pending_webhook -> enqueued."""
    settings = _settings(
        tmp_path,
        drive_credentials_path=str(tmp_path / "creds.json"),
        drive_folder_id="folder-123",
    )
    fake_drive = _FakeDrive()
    runtime = BridgeRuntime(settings, drive=fake_drive)
    runtime.reader.notification_surface = _EmptyNotifications()
    runtime.callbacks.dispatch_due = lambda: None  # type: ignore[method-assign]
    runtime.replies.sender.send = lambda **_kwargs: {"success": True, "sent_count": 1}  # type: ignore[method-assign]
    monkeypatch.setattr("wechat_bridge.runtime.time.sleep", lambda _s: None)

    class _Surface:
        def target_chats(self, allowlisted_chats, group_prefixes):
            del allowlisted_chats, group_prefixes
            return ["Tt"]

        def collect_chat(self, chat_name, allowlisted_chats, self_display_names, group_prefixes):
            del chat_name, allowlisted_chats, self_display_names, group_prefixes
            return [
                IncomingMessage(
                    chat_name="Tt",
                    sender="Tt",
                    message_type="video",
                    text="[视频]",
                    received_at="2027-01-02T06:17:35Z",
                    fingerprint="vid-stage-logs-1",
                    duration_seconds=20,
                )
            ]

        def save_target_video(self, chat_name: str, **kwargs) -> None:
            del chat_name, kwargs

        def save_latest_video(self, chat_name: str) -> None:
            del chat_name

        def close(self) -> None:
            return None

    def fake_export(**kwargs):
        kwargs["save_video"]()
        path = settings.media_dir / f"{kwargs['event_id']}.mp4"
        path.write_bytes(b"mp4-stage-bytes")
        return path

    monkeypatch.setattr("wechat_bridge.reader.export_video", fake_export)
    runtime.reader.chat_surface_factory = lambda: _Surface()

    with caplog.at_level(logging.INFO):
        runtime._sweep_phone()
        runtime._upload_videos()

    stage_lines = [
        record.getMessage()
        for record in caplog.records
        if "video pipeline stage=" in record.getMessage()
    ]
    stages = []
    for line in stage_lines:
        assert "event_id=" in line
        assert "chat=Tt" in line
        assert "at=" in line
        token = next(part for part in line.split() if part.startswith("stage="))
        stages.append(token.split("=", 1)[1])

    assert stages == [
        "pending_export",
        "export_started",
        "uploading",
        "pending_webhook",
        "enqueued",
    ]
    uploading_line = next(line for line in stage_lines if "stage=uploading" in line)
    pending_webhook_line = next(line for line in stage_lines if "stage=pending_webhook" in line)
    enqueued_line = next(line for line in stage_lines if "stage=enqueued" in line)
    assert "duration_ms=" in uploading_line
    assert "duration_ms=" in pending_webhook_line
    assert "task_id=" in enqueued_line
