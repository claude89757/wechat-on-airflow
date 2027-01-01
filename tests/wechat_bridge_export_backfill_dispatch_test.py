"""Regression tests for dedicated video export lock budget, pre-video text backfill tightening, and immediate per-chat webhook/worker dispatch."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from wechat_bridge.device_lock import phone_busy
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.reader import InboundReader, IncomingMessage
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


def test_video_export_runs_in_dedicated_lock_after_slow_chat_read(
    tmp_path: Path, monkeypatch
) -> None:
    """Bug 1 (P0): slow collect_chat (> max_lock_seconds) must NOT starve video export."""
    settings = _settings(tmp_path, max_lock_seconds=20.0, video_export_timeout_seconds=25.0)
    runtime = BridgeRuntime(settings)
    runtime.reader.notification_surface = _EmptyNotifications()
    runtime.replies.dispatch_due = lambda: None  # type: ignore[method-assign]
    runtime.callbacks.dispatch_due = lambda: None  # type: ignore[method-assign]

    clock = {"t": 100.0}
    monkeypatch.setattr("wechat_bridge.runtime.time.monotonic", lambda: clock["t"])
    monkeypatch.setattr("wechat_bridge.reader.time.monotonic", lambda: clock["t"])
    monkeypatch.setattr("wechat_bridge.runtime.time.sleep", lambda _s: None)

    events: list[str] = []

    class _SlowChatSurface:
        def target_chats(self, allowlisted_chats, group_prefixes):
            del allowlisted_chats, group_prefixes
            return ["Tt", "Zacks大沙河限定免费"]

        def collect_chat(self, chat_name, allowlisted_chats, self_display_names, group_prefixes):
            del allowlisted_chats, self_display_names, group_prefixes
            events.append(f"read:{chat_name}")
            if chat_name == "Tt":
                # Simulate 29s chat read (> max_lock_seconds=20s) that records a new video.
                clock["t"] += 29.0
                return [
                    IncomingMessage(
                        chat_name="Tt",
                        sender="Tt",
                        message_type="video",
                        text="[视频]",
                        received_at="2027-01-01T03:02:40Z",
                        fingerprint="vid-slow-read-1",
                        duration_seconds=12,
                    )
                ]
            return []

        def save_target_video(self, chat_name: str, **kwargs) -> None:
            del kwargs
            events.append(f"save:{chat_name}")

        def save_latest_video(self, chat_name: str) -> None:
            events.append(f"save:{chat_name}")

        def close(self) -> None:
            return None

    def fake_export(**kwargs):
        kwargs["save_video"]()
        path = settings.media_dir / f"{kwargs['event_id']}.mp4"
        path.write_bytes(b"mp4-bytes")
        return path

    monkeypatch.setattr("wechat_bridge.reader.export_video", fake_export)
    surface = _SlowChatSurface()
    runtime.reader.chat_surface_factory = lambda: surface

    runtime._sweep_phone()

    assert events == ["read:Tt", "save:Tt", "read:Zacks大沙河限定免费"]
    assert phone_busy("phone", tmp_path) is False
    rows = runtime.ledger.due_inbound(("pending_export",), limit=5)
    assert rows == []


def test_existing_pending_export_prioritized_before_group_scans(
    tmp_path: Path, monkeypatch
) -> None:
    """Bug 1 (P0): an existing pending_export video is exported before scanning other chats."""
    settings = _settings(tmp_path)
    runtime = BridgeRuntime(settings)
    runtime.reader.notification_surface = _EmptyNotifications()
    runtime.replies.dispatch_due = lambda: None  # type: ignore[method-assign]
    runtime.callbacks.dispatch_due = lambda: None  # type: ignore[method-assign]
    monkeypatch.setattr("wechat_bridge.runtime.time.sleep", lambda _s: None)

    runtime.ledger.record_inbound(
        {
            "event_id": "vid-pending-priority",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2027-01-01T03:02:40Z",
            "delivery_status": "pending_export",
            "fingerprint": "vid-pending-priority",
        }
    )

    events: list[str] = []

    class _GroupScanSurface:
        def target_chats(self, allowlisted_chats, group_prefixes):
            del allowlisted_chats, group_prefixes
            return ["Zacks大沙河限定免费", "Zacks深圳湾"]

        def collect_chat(self, chat_name, allowlisted_chats, self_display_names, group_prefixes):
            del allowlisted_chats, self_display_names, group_prefixes
            events.append(f"read:{chat_name}")
            return []

        def save_target_video(self, chat_name: str, **kwargs) -> None:
            del kwargs
            events.append(f"save:{chat_name}")

        def save_latest_video(self, chat_name: str) -> None:
            events.append(f"save:{chat_name}")

        def close(self) -> None:
            return None

    def fake_export(**kwargs):
        kwargs["save_video"]()
        path = settings.media_dir / f"{kwargs['event_id']}.mp4"
        path.write_bytes(b"mp4-bytes")
        return path

    monkeypatch.setattr("wechat_bridge.reader.export_video", fake_export)
    surface = _GroupScanSurface()
    runtime.reader.chat_surface_factory = lambda: surface

    runtime._sweep_phone()

    assert events == ["save:Tt", "read:Zacks大沙河限定免费", "read:Zacks深圳湾"]
    assert phone_busy("phone", tmp_path) is False


def test_backfill_skips_already_replied_companion_text(tmp_path: Path) -> None:
    """Bug 2 (P1): historical text already answered by companion must not backfill onto a new video."""
    settings = _settings(tmp_path, pre_video_text_backfill_window_seconds=360)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_EmptyNotifications(),
        quota=None,
    )

    # 10:56:51 CST: user asks "你能做什么", companion replies and marks it delivered.
    text_ids = reader.persist_messages(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="text",
                text="你能做什么",
                received_at="2027-01-01T02:56:51Z",
                fingerprint="txt-what-can-you-do",
            )
        ]
    )
    text_id = text_ids[0]
    ledger.claim_reply(
        idempotency_key=f"companion:{text_id}",
        payload_hash_value="hash-companion-1",
        receiver="Tt",
        messages=["我能帮你处理视频、认音乐、聊点日常，有啥需要直接说。"],
        device_name="phone",
    )
    ledger.mark_reply(f"companion:{text_id}", status="sent", result={"success": True})
    ledger.update_inbound(text_id, delivery_status="delivered", last_error=None)

    # 11:02:40 CST (349s later, still inside 360s window): user sends a new video.
    video_ids = reader.persist_messages(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="video",
                text="[视频]",
                received_at="2027-01-01T03:02:40Z",
                fingerprint="vid-new-serve",
                duration_seconds=8,
            )
        ]
    )
    video_row = ledger.get_inbound(video_ids[0])
    text_row = ledger.get_inbound(text_id)
    assert video_row is not None and text_row is not None
    assert video_row["paired_text"] is None
    assert video_row["paired_event_id"] is None
    assert text_row["paired_event_id"] is None

    lease = ledger.get_task_lease_by_event(video_ids[0])
    assert lease is not None
    assert lease["state"] == "awaiting_option"


def test_backfill_skips_text_followed_by_sent_reply_or_task_lease_turn(tmp_path: Path) -> None:
    """Bug 2 (P1): texts already answered by any chat reply or bound to a task lease turn are skipped."""
    settings = _settings(tmp_path, pre_video_text_backfill_window_seconds=360)
    ledger = BridgeLedger(settings.ledger_path)

    # Case A: delivered text followed by a sent worker reply in the same chat.
    ledger.record_inbound(
        {
            "event_id": "txt-answered-by-worker",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "text",
            "text": "帮我分析一下动作",
            "received_at": "2027-01-01T03:00:00Z",
            "delivery_status": "delivered",
            "fingerprint": "txt-answered-by-worker",
        }
    )
    ledger.claim_reply(
        idempotency_key="astra-worker-1:task-old:reply",
        payload_hash_value="hash-worker-1",
        receiver="Tt",
        messages=["动作分析完成！"],
        device_name="phone",
    )
    ledger.mark_reply("astra-worker-1:task-old:reply", status="sent", result={"success": True})
    ledger.record_inbound(
        {
            "event_id": "vid-after-worker-reply",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2027-01-01T03:02:00Z",
            "delivery_status": "pending_export",
            "fingerprint": "vid-after-worker-reply",
        }
    )
    backfilled_a = ledger.backfill_recent_delivered_pre_video_text(
        chat_name="Tt",
        sender="Tt",
        video_event_id="vid-after-worker-reply",
        video_received_at="2027-01-01T03:02:00Z",
        window_seconds=360,
        is_group=False,
    )
    assert backfilled_a == ""

    # Case B: delivered text already recorded as a follow-up turn on a task lease.
    ledger.record_inbound(
        {
            "event_id": "txt-lease-turn",
            "chat_name": "Ann",
            "sender": "Ann",
            "message_type": "text",
            "text": "转成日漫风",
            "received_at": "2027-01-01T04:00:00Z",
            "delivery_status": "delivered",
            "fingerprint": "txt-lease-turn",
        }
    )
    lease, _token = ledger.issue_task_lease(
        chat_name="Ann",
        sender="Ann",
        event_id="vid-old-ann",
        ttl_seconds=1800,
        max_turns=20,
        state="processing",
    )
    ledger.record_task_follow_up(lease["task_id"], event_id="txt-lease-turn")
    ledger.record_inbound(
        {
            "event_id": "vid-new-ann",
            "chat_name": "Ann",
            "sender": "Ann",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2027-01-01T04:02:00Z",
            "delivery_status": "pending_export",
            "fingerprint": "vid-new-ann",
        }
    )
    backfilled_b = ledger.backfill_recent_delivered_pre_video_text(
        chat_name="Ann",
        sender="Ann",
        video_event_id="vid-new-ann",
        video_received_at="2027-01-01T04:02:00Z",
        window_seconds=360,
        is_group=False,
    )
    assert backfilled_b == ""

    # Case C: group mention already answered by companion is excluded from group backfill too.
    t0 = datetime(2027, 1, 1, 5, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=60)
    ledger.record_inbound(
        {
            "event_id": "grp-mention-replied",
            "chat_name": "Zacks测试群",
            "sender": "Alice",
            "message_type": "text",
            "text": "@Zacks 你能做什么",
            "received_at": t0.isoformat().replace("+00:00", "Z"),
            "delivery_status": "delivered",
            "is_group": True,
            "mentioned_bot": True,
            "fingerprint": "grp-mention-replied",
        }
    )
    ledger.claim_reply(
        idempotency_key="companion:grp-mention-replied",
        payload_hash_value="hash-grp-1",
        receiver="Zacks测试群",
        messages=["我能剪视频。"],
        device_name="phone",
    )
    ledger.mark_reply("companion:grp-mention-replied", status="sent", result={"success": True})
    assert (
        ledger.recent_delivered_unpaired_group_mentions(
            chat_name="Zacks测试群",
            sender="Alice",
            before_event_id="grp-vid-next",
        )
        == []
    )
    assert t1 > t0


def test_legitimate_unreplied_pre_video_text_still_pairs(tmp_path: Path) -> None:
    """Bug 2 (P1): unreplied pre-video instruction text followed shortly by a video still pairs."""
    settings = _settings(tmp_path, pre_video_text_backfill_window_seconds=360)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_EmptyNotifications(),
        quota=None,
    )

    text_ids = reader.persist_messages(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="text",
                text="帮我看看这个视频",
                received_at="2027-01-01T06:00:00Z",
                fingerprint="txt-legit-pre-video",
            )
        ]
    )
    video_ids = reader.persist_messages(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="video",
                text="[视频]",
                received_at="2027-01-01T06:00:15Z",
                fingerprint="vid-legit-after-text",
                duration_seconds=15,
            )
        ]
    )
    video_row = ledger.get_inbound(video_ids[0])
    text_row = ledger.get_inbound(text_ids[0])
    assert video_row is not None and text_row is not None
    assert video_row["paired_text"] == "帮我看看这个视频"
    assert text_row["delivery_status"] == "consumed"
    assert text_row["paired_event_id"] == video_ids[0]


def test_followup_text_enqueues_immediately_before_scanning_other_groups(
    tmp_path: Path, monkeypatch
) -> None:
    """Bug 3 (P1): follow-up text from Tt is enqueued off-lock before scanning subsequent groups."""
    settings = _settings(tmp_path, worker_dispatch_enabled=True)
    runtime = BridgeRuntime(settings)
    runtime.reader.notification_surface = _EmptyNotifications()
    runtime.replies.dispatch_due = lambda: None  # type: ignore[method-assign]
    runtime.callbacks.dispatch_due = lambda: None  # type: ignore[method-assign]
    monkeypatch.setattr("wechat_bridge.runtime.time.sleep", lambda _s: None)

    # Active delivered video task lease for Tt so follow-up "3" routes directly to worker_queue.
    runtime.ledger.record_inbound(
        {
            "event_id": "vid-parent-tt",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2027-01-01T03:02:40Z",
            "delivery_status": "delivered",
            "google_drive_file_id": "drive-file-1",
            "google_drive_web_view_link": "https://drive.google.com/file/d/drive-file-1/view",
            "fingerprint": "vid-parent-tt",
        }
    )
    lease, _token = runtime.ledger.issue_task_lease(
        chat_name="Tt",
        sender="Tt",
        event_id="vid-parent-tt",
        ttl_seconds=1800,
        max_turns=20,
        state="awaiting_option",
    )

    observed_before_group_scan: dict[str, object] = {}

    class _MultiChatSurface:
        def target_chats(self, allowlisted_chats, group_prefixes):
            del allowlisted_chats, group_prefixes
            return ["Tt", "Zacks大沙河限定免费", "Zacks深圳湾"]

        def collect_chat(self, chat_name, allowlisted_chats, self_display_names, group_prefixes):
            del allowlisted_chats, self_display_names, group_prefixes
            if chat_name == "Tt":
                return [
                    IncomingMessage(
                        chat_name="Tt",
                        sender="Tt",
                        message_type="text",
                        text="3",
                        received_at="2027-01-01T03:16:50Z",
                        fingerprint="txt-followup-3",
                    )
                ]
            if chat_name == "Zacks大沙河限定免费":
                # Verify Tt's follow-up "3" was ALREADY enqueued BEFORE we started scanning groups!
                with runtime.worker_queue.store.connection() as db:
                    queued = [
                        dict(r)
                        for r in db.execute(
                            "SELECT * FROM worker_tasks WHERE status='queued'"
                        ).fetchall()
                    ]
                observed_before_group_scan["queued_count"] = len(queued)
                observed_before_group_scan["queued_texts"] = [t["text"] for t in queued]
                observed_before_group_scan["queued_task_ids"] = [t["task_id"] for t in queued]
            return []

        def close(self) -> None:
            return None

    # Also verify phone lock is NOT held while _deliver_webhooks runs.
    lock_held_during_deliver: list[bool] = []
    original_deliver = runtime._deliver_webhooks

    def tracked_deliver():
        lock_held_during_deliver.append(phone_busy("phone", tmp_path))
        return original_deliver()

    runtime._deliver_webhooks = tracked_deliver  # type: ignore[method-assign]
    surface = _MultiChatSurface()
    runtime.reader.chat_surface_factory = lambda: surface

    runtime._sweep_phone()

    assert observed_before_group_scan["queued_count"] == 1
    assert observed_before_group_scan["queued_texts"] == ["3"]
    assert observed_before_group_scan["queued_task_ids"] == [lease["task_id"]]
    assert lock_held_during_deliver == [False]
