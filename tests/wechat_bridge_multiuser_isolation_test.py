"""Multi-user isolation, targeted video export, leases, and crash recovery."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.companion import CompanionAgent, desk_context_key
from wechat_bridge.ledger import BridgeLedger, hash_lease_token
from wechat_bridge.matching import is_cancel_phrase, strip_bot_mentions
from wechat_bridge.quota import QuotaService, normalize_user_key
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_callback import VideoCallbackService, callback_payload_hash
from wechat_bridge.video_export import newest_new_video
from wechat_bridge.video_send import NativeVideoSender
from wechat_bridge.visual_chat import (
    ChatBubble,
    VideoBubbleAmbiguityError,
    match_inbound_video_bubble,
)


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt", "Ann"),
        group_prefixes=("Zacks",),
        self_display_names=("ZacksBot", "Zacks"),
        mention_names=("ZacksBot", "Zacks"),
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
        webhook_max_attempts=1,
        drive_max_attempts=1,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
        companion_enabled=True,
        companion_api_key="",
        companion_cooldown_seconds=5,
        free_video_limit=2,
        video_export_max_attempts=3,
    )
    values.update(overrides)
    settings = BridgeSettings(**values)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


class FakeSender:
    def __init__(self):
        self.calls = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": True, "sent_count": len(kwargs.get("messages") or [1])}

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


class FakeDrive:
    def __init__(self, payload: bytes = b"video-bytes"):
        self.payload = payload

    def download(self, file_id, destination: Path, *, max_bytes: int):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.payload)
        return destination


class FakeVideoSurface:
    def open_chat(self, chat_name: str) -> bool:
        return True

    def send_album_video(self, expected_duration_seconds=None) -> None:
        return None

    def close(self) -> None:
        return None


class FakeSurface:
    def __init__(self, messages=None):
        self.messages = list(messages or [])
        self.saved = []

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        raise AssertionError("blind save_latest_video must not run")

    def save_target_video(self, chat_name, **kwargs):
        self.saved.append((chat_name, kwargs))

    def close(self):
        return None


class PerChatSurface:
    def __init__(self, chats: dict[str, list[IncomingMessage]]):
        self.chats = chats
        self.reads: list[str] = []

    def target_chats(self, allowlisted_chats, group_prefixes=()):
        return list(self.chats)

    def collect_chat(
        self,
        chat_name,
        allowlisted_chats,
        self_display_names,
        group_prefixes=(),
        received_at=None,
    ):
        self.reads.append(chat_name)
        return list(self.chats.get(chat_name) or [])

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        messages = []
        for chat_name in self.chats:
            messages.extend(self.collect_chat(chat_name, allowlisted_chats, self_display_names))
        return messages

    def save_target_video(self, chat_name, **kwargs):
        return None

    def save_latest_video(self, chat_name):
        raise AssertionError("blind save_latest_video must not run")

    def close(self):
        return None


def _runtime(tmp_path, **overrides):
    settings = _settings(tmp_path, **overrides)
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    replies = ReplyService(ledger, sender, "phone")
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
        companion=CompanionAgent(
            enabled=True,
            api_key="",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
            timeout_seconds=2,
        ),
        quota=QuotaService(ledger, free_limit=settings.free_video_limit),
        callbacks=VideoCallbackService(
            settings,
            ledger,
            drive=FakeDrive(),
            sender=NativeVideoSender(
                device_name="phone",
                phone_dir="/sdcard/DCIM/WeChatBridge",
                surface_factory=lambda: FakeVideoSurface(),
                pusher=lambda device, path, remote: remote,
                scanner=lambda device, remote: None,
                remover=lambda device, remote: None,
                mkdir=lambda device, remote: None,
                sleeper=lambda _delay: None,
            ),
            replies=replies,
        ),
    )
    runtime.reader.chat_surface_factory = None
    return runtime, sender


def _video_bubble(left, top, right, bottom, text="0:12") -> ChatBubble:
    return ChatBubble(
        text=text,
        left=left,
        top=top,
        right=right,
        bottom=bottom,
        side="left",
        message_type="video",
    )


def test_targeted_export_picks_matching_group_member_and_refuses_ambiguity():
    alice = _video_bubble(180, 400, 460, 620, "0:11")
    bob = _video_bubble(180, 700, 460, 920, "0:22")
    attributed = {
        (alice.left, alice.top, alice.right, alice.bottom): "Alice",
        (bob.left, bob.top, bob.right, bob.bottom): "Bob",
    }
    matched = match_inbound_video_bubble(
        [alice, bob],
        screen_width=1080,
        sender="Alice",
        is_group=True,
        left=180,
        top=400,
        right=460,
        bottom=620,
        duration_seconds=11,
        attributed_senders=attributed,
    )
    assert matched is alice
    try:
        match_inbound_video_bubble(
            [alice, bob],
            screen_width=1080,
            sender="Alice",
            is_group=True,
            attributed_senders={
                (alice.left, alice.top, alice.right, alice.bottom): "Alice",
                (bob.left, bob.top, bob.right, bob.bottom): "Alice",
            },
        )
        raise AssertionError("ambiguous Alice videos must refuse export")
    except VideoBubbleAmbiguityError:
        pass


def test_newest_exported_video_uses_mtime_not_alphabetical_path():
    before = {"/sdcard/Movies/WeiXin/zzz-old.mp4"}
    after = before | {
        "/sdcard/Movies/WeiXin/aaa-new.mp4",
        "/sdcard/Movies/WeiXin/zzz-newer.mp4",
    }
    chosen = newest_new_video(
        before,
        after,
        mtimes={
            "/sdcard/Movies/WeiXin/zzz-old.mp4": 10.0,
            "/sdcard/Movies/WeiXin/aaa-new.mp4": 20.0,
            "/sdcard/Movies/WeiXin/zzz-newer.mp4": 30.0,
        },
        started_at=15.0,
    )
    assert chosen == "/sdcard/Movies/WeiXin/zzz-newer.mp4"


def test_unknown_group_senders_do_not_share_history_pairing_or_cancel(tmp_path):
    runtime, sender = _runtime(tmp_path)
    ledger = runtime.ledger
    first = IncomingMessage(
        chat_name="Zacks网球交流",
        sender="unknown",
        message_type="text",
        text="@Zacks 今天练什么",
        received_at="1",
        fingerprint="unknown-text-1",
        is_group=True,
        mentioned_bot=True,
    )
    second = IncomingMessage(
        chat_name="Zacks网球交流",
        sender="unknown",
        message_type="text",
        text="@Zacks 明天呢",
        received_at="2",
        fingerprint="unknown-text-2",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = FakeSurface([first, second])
    recorded = runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    assert len(recorded) == 2
    assert ledger.companion_history("group:Zacks网球交流:unknown") == []
    assert (
        ledger.companion_history(
            desk_context_key(chat_name="Zacks网球交流", is_group=True, sender="unknown")
        )
        == []
    )
    video_a = IncomingMessage(
        chat_name="Zacks网球交流",
        sender="unknown",
        message_type="video",
        text="[视频]",
        received_at="3",
        fingerprint="unknown-video-a",
        is_group=True,
        left=80,
        top=400,
        right=360,
        bottom=620,
    )
    video_b = IncomingMessage(
        chat_name="Zacks网球交流",
        sender="unknown",
        message_type="video",
        text="[视频]",
        received_at="4",
        fingerprint="unknown-video-b",
        is_group=True,
        left=80,
        top=700,
        right=360,
        bottom=920,
    )
    mention = IncomingMessage(
        chat_name="Zacks网球交流",
        sender="unknown",
        message_type="text",
        text="@Zacks 看正手",
        received_at="5",
        fingerprint="unknown-mention",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = FakeSurface([video_a, video_b, mention])
    runtime.reader.sweep(deadline=10**9)
    runtime.reader.pair_group_videos()
    pending = ledger.due_inbound(("pending_pair",), limit=10)
    assert len(pending) == 2
    lease_a, _token_a = ledger.issue_task_lease(
        chat_name="Zacks网球交流",
        sender="unknown",
        event_id="unknown-task-a",
        ttl_seconds=1800,
        max_turns=2,
        state="processing",
    )
    cancel = IncomingMessage(
        chat_name="Zacks网球交流",
        sender="unknown",
        message_type="text",
        text="@Zacks 取消",
        received_at="6",
        fingerprint="unknown-cancel",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = FakeSurface([cancel])
    runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    stored = ledger.get_task_lease(lease_a["task_id"])
    assert stored is not None
    assert stored["state"] == "processing"
    assert sender.calls


def test_same_user_second_video_keeps_first_lease_and_session(tmp_path):
    runtime, _sender = _runtime(tmp_path, free_video_limit=2)
    ledger = runtime.ledger
    first = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="1",
        fingerprint="video-1",
    )
    runtime.reader.notification_surface = FakeSurface([first])
    first_ids = runtime.reader.sweep(deadline=10**9)
    first_lease = ledger.get_task_lease_by_event(first_ids[0])
    assert first_lease is not None
    token = ledger.issued_lease_token(first_lease["task_id"])
    second = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="2",
        fingerprint="video-2",
    )
    runtime.reader.notification_surface = FakeSurface([second])
    second_ids = runtime.reader.sweep(deadline=10**9)
    still_active = ledger.get_task_lease(first_lease["task_id"])
    assert still_active is not None
    assert still_active["state"] in {"awaiting_option", "processing"}
    latest = ledger.get_active_task_lease(chat_name="Tt", sender="Tt")
    assert latest is not None
    assert latest["event_id"] == second_ids[0]
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(runtime.settings.ledger_path),
        "WECHAT_BRIDGE_MEDIA_DIR": str(runtime.settings.media_dir),
        "WECHAT_DEVICE_LOCK_DIR": str(runtime.settings.lock_dir),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
    }
    with patch.dict(os.environ, env, clear=False):
        bridge_app.RUNTIME = runtime
        client = TestClient(bridge_app.app)
        response = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-1", "caption": "看好了"},
        )
        bridge_app.RUNTIME = None
    assert response.status_code == 200
    first_after = ledger.get_task_lease(first_lease["task_id"])
    second_lease = ledger.get_task_lease_by_event(second_ids[0])
    assert first_after is not None and first_after["state"] == "completed"
    assert second_lease is not None
    assert second_lease["state"] in {"awaiting_option", "processing"}
    assert ledger.has_active_video_session(chat_name="Tt", sender="Tt") is True
    assert ledger.get_video_session_by_event(second_ids[0]) is not None
    assert ledger.get_video_session_by_event(first_ids[0]) is None
    assert hash_lease_token(token) == first_lease["token_hash"]


def test_per_chat_device_lock_is_released_between_chats(tmp_path):
    runtime, _sender = _runtime(tmp_path)
    surface = PerChatSurface(
        {
            "Tt": [
                IncomingMessage(
                    chat_name="Tt",
                    sender="Tt",
                    message_type="text",
                    text="你好",
                    received_at="1",
                    fingerprint="tt-1",
                )
            ],
            "Ann": [
                IncomingMessage(
                    chat_name="Ann",
                    sender="Ann",
                    message_type="text",
                    text="在吗",
                    received_at="2",
                    fingerprint="ann-1",
                )
            ],
        }
    )
    runtime.reader.chat_surface_factory = lambda: surface
    runtime.reader.notification_surface = FakeSurface([])
    acquires = {"n": 0}
    releases = {"n": 0}
    original_acquire = runtime._acquire_phone_lock
    original_release = runtime._release_phone_lock

    def tracked_acquire():
        lock = original_acquire()
        if lock is not None:
            acquires["n"] += 1
        return lock

    def tracked_release(lock):
        releases["n"] += 1
        original_release(lock)

    runtime._acquire_phone_lock = tracked_acquire  # type: ignore[method-assign]
    runtime._release_phone_lock = tracked_release  # type: ignore[method-assign]
    runtime._sweep_phone()
    assert surface.reads == ["Tt", "Ann"]
    assert acquires["n"] >= 3
    assert releases["n"] == acquires["n"]
    assert acquires["n"] > 1


def test_sweep_phone_dedupes_notification_and_ocr_same_video(tmp_path, monkeypatch):
    """#417 split persist: dumpsys then OCR must not double-admit one video."""
    runtime, sender = _runtime(tmp_path, free_video_limit=1)
    notification = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="1710000000000",
        fingerprint="notification:Tt:Tt:[视频]:1710000000000",
    )
    ocr = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="1710000000001",
        fingerprint="ocr:Tt:120,800,420,1100:[视频]",
        left=120,
        top=800,
        right=420,
        bottom=1100,
        duration_seconds=12,
    )
    surface = PerChatSurface({"Tt": [ocr]})
    runtime.reader.chat_surface_factory = lambda: surface
    runtime.reader.notification_surface = FakeSurface([notification])
    monkeypatch.setattr(runtime, "_export_pending_for_chat", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime.reader, "export_pending", lambda *_args, **_kwargs: None)
    runtime._sweep_phone()

    with runtime.ledger.connection() as database:
        rows = database.execute(
            """
            SELECT fingerprint, delivery_status FROM inbound_events
            WHERE chat_name=? AND message_type='video'
            ORDER BY created_at
            """,
            ("Tt",),
        ).fetchall()
    videos = [dict(row) for row in rows]
    assert len(videos) == 1
    assert str(videos[0].get("fingerprint") or "").startswith("notification:")
    assert videos[0]["delivery_status"] == "pending_export"
    snapshot = runtime.quota.inspect("private:tt")
    assert snapshot.free_used_count == 1
    assert snapshot.remaining_free == 0
    ack_texts = [
        " ".join(call.get("messages") or [])
        for call in sender.calls
        if call.get("messages")
    ]
    assert any("收到视频" in text for text in ack_texts)
    assert not any("免费视频分析已经用过" in text for text in ack_texts)


def test_startup_recovery_clears_reserved_lease_so_retry_succeeds(tmp_path):
    runtime, _sender = _runtime(tmp_path)
    ledger = runtime.ledger
    inbound = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="1",
        fingerprint="crash-video",
    )
    runtime.reader.notification_surface = FakeSurface([inbound])
    recorded = runtime.reader.sweep(deadline=10**9)
    task = ledger.get_task_lease_by_event(recorded[0])
    assert task is not None
    token = ledger.issued_lease_token(task["task_id"])
    reserved = ledger.reserve_task_lease(task["token_hash"], idempotency_key="cb-crash")
    assert reserved[0] == "reserved"
    ledger.claim_video_callback(
        idempotency_key="cb-crash",
        payload_hash_value=callback_payload_hash(
            receiver="Tt",
            file_id="file-crash",
            caption=None,
            filename=None,
        ),
        receiver="Tt",
        file_id="file-crash",
        caption=None,
        filename=None,
        task_id=task["task_id"],
        sender="Tt",
    )
    ledger.mark_video_callback("cb-crash", "downloading")
    recovered = ledger.recover_interrupted_callbacks()
    assert recovered == 1
    restored = ledger.get_task_lease(task["task_id"])
    assert restored is not None
    assert int(restored["reserved"] or 0) == 0
    callback = ledger.get_video_callback("cb-crash")
    assert callback is not None
    assert callback["status"] == "queued"
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(runtime.settings.ledger_path),
        "WECHAT_BRIDGE_MEDIA_DIR": str(runtime.settings.media_dir),
        "WECHAT_DEVICE_LOCK_DIR": str(runtime.settings.lock_dir),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
    }
    with patch.dict(os.environ, env, clear=False):
        bridge_app.RUNTIME = runtime
        client = TestClient(bridge_app.app)
        retry = client.post(
            f"/v1/wechat/video-callback/{token}",
            json={"file_id": "file-crash", "idempotency_key": "cb-crash"},
        )
        bridge_app.RUNTIME = None
    assert retry.status_code == 200


def test_pending_export_becomes_export_failed_after_max_attempts(tmp_path, monkeypatch):
    settings = _settings(tmp_path, video_export_max_attempts=3)
    ledger = BridgeLedger(settings.ledger_path)
    event_id = "export-cap-1"
    ledger.record_inbound(
        {
            "event_id": event_id,
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "1",
            "delivery_status": "pending_export",
        }
    )
    surface = FakeSurface()

    def boom(**_kwargs):
        raise RuntimeError("save failed")

    monkeypatch.setattr("wechat_bridge.reader.export_video", boom)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([]),
        chat_surface_factory=lambda: surface,
    )
    for attempt in range(1, 4):
        ledger.update_inbound(event_id, next_attempt_at=None)
        reader.export_pending(surface, deadline=10**9)
        stored = ledger.get_inbound(event_id)
        assert stored is not None
        assert stored["attempt_count"] == attempt
        if attempt < 3:
            assert stored["delivery_status"] == "pending_export"
        else:
            assert stored["delivery_status"] == "export_failed"


def test_group_quota_is_scoped_by_chat_and_sender():
    alice_a = normalize_user_key(chat_name="ZacksA", sender="Alice", is_group=True, event_id="e1")
    alice_b = normalize_user_key(chat_name="ZacksB", sender="Alice", is_group=True, event_id="e2")
    unknown_a = normalize_user_key(
        chat_name="ZacksA", sender="unknown", is_group=True, event_id="e3"
    )
    unknown_b = normalize_user_key(
        chat_name="ZacksA", sender="unknown", is_group=True, event_id="e4"
    )
    assert alice_a == "group:zacksa:alice"
    assert alice_b == "group:zacksb:alice"
    assert alice_a != alice_b
    assert unknown_a != unknown_b
    assert unknown_a.startswith("group:zacksa:unknown:")


def test_group_cancel_with_mention_only_cancels_that_sender(tmp_path):
    runtime, sender = _runtime(tmp_path)
    ledger = runtime.ledger
    alice, _token = ledger.issue_task_lease(
        chat_name="Zacks网球交流",
        sender="Alice",
        event_id="alice-video",
        ttl_seconds=1800,
        max_turns=2,
        state="processing",
    )
    bob, _bob = ledger.issue_task_lease(
        chat_name="Zacks网球交流",
        sender="Bob",
        event_id="bob-video",
        ttl_seconds=1800,
        max_turns=2,
        state="processing",
    )
    ledger.open_video_session(
        chat_name="Zacks网球交流", sender="Alice", event_id="alice-video", ttl_seconds=600
    )
    ledger.open_video_session(
        chat_name="Zacks网球交流", sender="Bob", event_id="bob-video", ttl_seconds=600
    )
    cancel = IncomingMessage(
        chat_name="Zacks网球交流",
        sender="Alice",
        message_type="text",
        text="@zacks 取消",
        received_at="1",
        fingerprint="alice-cancel",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = FakeSurface([cancel])
    runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    alice_after = ledger.get_task_lease(alice["task_id"])
    bob_after = ledger.get_task_lease(bob["task_id"])
    assert alice_after is not None and alice_after["state"] == "expired"
    assert bob_after is not None and bob_after["state"] == "processing"
    assert ledger.get_video_session_by_event("alice-video") is None
    assert ledger.get_video_session_by_event("bob-video") is not None
    assert sender.calls
    assert is_cancel_phrase("@zacks不用了", ("Zacks",))
    assert strip_bot_mentions("@zacks 取消", ("Zacks",)) == "取消"


def test_multi_user_follow_ups_do_not_cross_talk(tmp_path):
    runtime, _sender = _runtime(tmp_path, webhook_url="")
    ledger = runtime.ledger
    ledger.issue_task_lease(
        chat_name="Tt",
        sender="Tt",
        event_id="tt-video",
        ttl_seconds=1800,
        max_turns=2,
        state="processing",
    )
    ledger.issue_task_lease(
        chat_name="Zacks网球交流",
        sender="Alice",
        event_id="alice-video",
        ttl_seconds=1800,
        max_turns=2,
        state="processing",
    )
    ledger.open_video_session(chat_name="Tt", sender="Tt", event_id="tt-video", ttl_seconds=600)
    ledger.open_video_session(
        chat_name="Zacks网球交流", sender="Alice", event_id="alice-video", ttl_seconds=600
    )
    messages = [
        IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="再看反手",
            received_at="1",
            fingerprint="tt-follow",
        ),
        IncomingMessage(
            chat_name="Ann",
            sender="Ann",
            message_type="text",
            text="今天练什么",
            received_at="2",
            fingerprint="ann-text",
        ),
        IncomingMessage(
            chat_name="Zacks网球交流",
            sender="Alice",
            message_type="text",
            text="@Zacks 步伐再慢一点",
            received_at="3",
            fingerprint="alice-follow",
            is_group=True,
            mentioned_bot=True,
        ),
        IncomingMessage(
            chat_name="Zacks网球交流",
            sender="Bob",
            message_type="text",
            text="@Zacks 今天练什么",
            received_at="4",
            fingerprint="bob-text",
            is_group=True,
            mentioned_bot=True,
        ),
    ]
    runtime.reader.notification_surface = FakeSurface(messages)
    recorded = runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    by_fp = {}
    for event_id in recorded:
        row = ledger.get_inbound(event_id)
        assert row is not None
        by_fp[row["fingerprint"]] = row
    tt_task = ledger.get_active_task_lease(chat_name="Tt", sender="Tt")
    alice_task = ledger.get_active_task_lease(chat_name="Zacks网球交流", sender="Alice")
    assert tt_task is not None and int(tt_task["turn_count"]) == 1
    assert alice_task is not None and int(alice_task["turn_count"]) == 1
    assert by_fp["ann-text"]["delivery_status"] == "delivered"
    assert by_fp["bob-text"]["delivery_status"] == "delivered"
