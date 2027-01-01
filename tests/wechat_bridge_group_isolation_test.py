"""Group multi-user concurrency isolation, OCR nickname height, Android 10 notifications, and @sender replies."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import wechat_bridge.app as bridge_app
from wechat_bridge.companion import CompanionAgent
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.notifications import parse_wechat_notifications
from wechat_bridge.outbound import (
    TASK_CANCELLED_REPLY,
    VIDEO_RECEIVED_ACK,
    format_group_reply_text,
)
from wechat_bridge.quota import QuotaService
from wechat_bridge.reader import InboundReader, IncomingMessage, visual_bubbles_to_messages
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_send import NativeVideoSender
from wechat_bridge.visual_chat import (
    ChatBubble,
    VideoBubbleAmbiguityError,
    _mark_sender_label_bubbles,
    match_inbound_video_bubble,
)
from wechat_bridge.worker_queue import WorkerQueueService, WorkerQueueStore


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
        group_prefixes=("Zacks", "zacks"),
        self_display_names=("Zacks", "ZacksBot"),
        mention_names=("Zacks", "ZacksBot"),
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
        companion_cooldown_seconds=0,
        free_video_limit=5,
        video_export_max_attempts=3,
        worker_queue_path=tmp_path / "worker_queue.sqlite3",
        worker_dispatch_enabled=True,
    )
    values.update(overrides)
    settings = BridgeSettings(**values)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


class FakeSender:
    def __init__(self):
        self.calls: list[dict] = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": True, "sent_count": len(kwargs.get("messages") or [1])}

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


class FakeDrive:
    def __init__(self, payload: bytes = b"video-bytes"):
        self.payload = payload

    def upload(self, local_path: Path, **kwargs) -> dict[str, str]:
        filename = str(kwargs.get("remote_name") or local_path.name)
        return {
            "file_id": f"drive-{filename}",
            "name": filename,
            "web_view_link": f"https://drive.example.test/{filename}",
        }

    def download(self, file_id: str, destination: Path, **kwargs) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.payload)
        return destination


class FakeVideoSender(NativeVideoSender):
    def __init__(self):
        super().__init__(device_name="phone", phone_dir="/sdcard/Movies/WeiXin")
        self.sent: list[tuple[str, str]] = []

    def send(self, receiver: str, local_path: Path) -> str:
        self.sent.append((receiver, local_path.name))
        return f"/sdcard/Movies/WeiXin/{local_path.name}"

    def cleanup_remote(self, remote_path: str) -> None:
        return None


def _build_runtime(tmp_path: Path, **overrides):
    settings = _settings(tmp_path, **overrides)
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    replies = ReplyService(ledger, sender, settings.device_name)
    quota = QuotaService(ledger, free_limit=settings.free_video_limit)
    companion = CompanionAgent(
        enabled=settings.companion_enabled,
        api_key="",
        base_url=settings.companion_base_url,
        model=settings.companion_model,
        timeout_seconds=1.0,
        fallback_enabled=True,
    )
    reader = InboundReader(
        settings,
        ledger,
        quota=quota,
        reply_enqueue=replies.enqueue,
    )
    drive = FakeDrive()
    video_sender = FakeVideoSender()
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=video_sender,
        replies=replies,
    )
    worker_store = WorkerQueueStore(settings.worker_queue_path)
    worker_queue = WorkerQueueService(
        worker_store,
        replies=replies,
        callbacks=callbacks,
        device_name=settings.device_name,
    )
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        reader=reader,
        replies=replies,
        drive=drive,
        companion=companion,
        quota=quota,
        callbacks=callbacks,
        worker_queue=worker_queue,
    )
    runtime.reader.chat_surface_factory = None
    return runtime, sender, video_sender


def test_same_group_concurrent_users_isolated_sessions_leases_and_worker_claims(tmp_path: Path):
    runtime, sender, _ = _build_runtime(tmp_path)
    group = "Zacks网球场预定小助手_1群"

    mention_a = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="text",
        text="@Zacks 帮我看下正手",
        received_at="2027-01-01T02:00:00Z",
        fingerprint="group:alice:mention",
        is_group=True,
    )
    video_a = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="video",
        text="0:12",
        received_at="2027-01-01T02:00:05Z",
        fingerprint="group:alice:video",
        is_group=True,
    )
    mention_b = IncomingMessage(
        chat_name=group,
        sender="Bob",
        message_type="text",
        text="@Zacks 看下我的发球",
        received_at="2027-01-01T02:00:02Z",
        fingerprint="group:bob:mention",
        is_group=True,
    )
    video_b = IncomingMessage(
        chat_name=group,
        sender="Bob",
        message_type="video",
        text="0:18",
        received_at="2027-01-01T02:00:06Z",
        fingerprint="group:bob:video",
        is_group=True,
    )

    ids = runtime.reader._persist([mention_a, mention_b, video_a, video_b])
    assert len(ids) == 4
    paired = runtime.reader.pair_group_videos()
    alice_video_id, bob_video_id = ids[2], ids[3]
    assert set(paired) == {alice_video_id, bob_video_id}

    # Mark both videos uploaded and enqueue into worker_queue
    for event_id, fname in [(alice_video_id, "alice.mp4"), (bob_video_id, "bob.mp4")]:
        local = runtime.settings.media_dir / fname
        local.write_bytes(b"mp4data")
        runtime.ledger.update_inbound(
            event_id,
            local_file_path=str(local),
            delivery_status="pending_upload",
        )
    with patch.dict(os.environ, {"WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "true"}):
        runtime._upload_videos()
        runtime._deliver_webhooks()

        # Verify isolated video_sessions and task_leases
        lease_a = runtime.ledger.get_active_task_lease(chat_name=group, sender="Alice")
        lease_b = runtime.ledger.get_active_task_lease(chat_name=group, sender="Bob")
        assert lease_a is not None and lease_b is not None
        assert lease_a["task_id"] != lease_b["task_id"]
        assert runtime.ledger.has_active_video_session(chat_name=group, sender="Alice")
        assert runtime.ledger.has_active_video_session(chat_name=group, sender="Bob")

        # Worker-1 and Worker-2 can concurrently claim Alice's and Bob's tasks
        status_1, body_1 = runtime.worker_queue.claim(worker_id="worker-1")
        status_2, body_2 = runtime.worker_queue.claim(worker_id="worker-2")
        assert status_1 == 200 and status_2 == 200
        claim_1, claim_2 = body_1["task"], body_2["task"]
        assert {claim_1["sender"], claim_2["sender"]} == {"Alice", "Bob"}
        assert claim_1["task_id"] != claim_2["task_id"]

    # Group video acks include @Alice and @Bob
    sent_texts = [call["messages"][0] for call in sender.calls]
    assert f"@Alice {VIDEO_RECEIVED_ACK}" in sent_texts
    assert f"@Bob {VIDEO_RECEIVED_ACK}" in sent_texts


def test_user_b_followup_does_not_route_to_user_a_video_or_lease(tmp_path: Path):
    runtime, sender, _ = _build_runtime(tmp_path)
    group = "Zacks网球场预定小助手_1群"

    mention_a = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="text",
        text="@Zacks 分析这个发球",
        received_at="2027-01-01T02:10:00Z",
        fingerprint="group:alice:m1",
        is_group=True,
    )
    video_a = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="video",
        text="0:15",
        received_at="2027-01-01T02:10:05Z",
        fingerprint="group:alice:v1",
        is_group=True,
    )
    ids = runtime.reader._persist([mention_a, video_a])
    alice_video_id = ids[1]
    assert runtime.reader.pair_group_videos() == [alice_video_id]
    assert runtime.ledger.get_active_task_lease(chat_name=group, sender="Alice") is not None
    assert runtime.ledger.get_active_task_lease(chat_name=group, sender="Bob") is None

    # User B sends "@Zacks 2" — must NOT route to Alice's video or lease!
    bob_followup = IncomingMessage(
        chat_name=group,
        sender="Bob",
        message_type="text",
        text="@Zacks 2",
        received_at="2027-01-01T02:10:20Z",
        fingerprint="group:bob:followup2",
        is_group=True,
    )
    bob_ids = runtime.reader._persist([bob_followup])
    assert len(bob_ids) == 1

    with patch.dict(os.environ, {"WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "true"}):
        runtime._deliver_webhooks()

    # Bob's message was handled by companion (not routed to Alice's lease or worker queue)
    bob_row = runtime.ledger.get_inbound(bob_ids[0])
    assert bob_row is not None
    assert bob_row["delivery_status"] == "delivered"
    alice_lease = runtime.ledger.get_active_task_lease(chat_name=group, sender="Alice")
    assert alice_lease is not None
    assert alice_lease["event_id"] == alice_video_id
    # Group ordinary text suppresses companion replies
    assert bob_row["last_error"] == "group_companion_disabled"
    assert not any(call["messages"][0].startswith("@Bob ") for call in sender.calls)


def test_user_b_video_does_not_steal_user_a_unpaired_mention(tmp_path: Path):
    runtime, _, _ = _build_runtime(tmp_path)
    group = "Zacks网球场预定小助手_1群"

    mention_a = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="text",
        text="@Zacks 帮我剪辑这个反手",
        received_at="2027-01-01T02:20:00Z",
        fingerprint="group:alice:unpaired-mention",
        is_group=True,
    )
    # Persist and mark Alice's mention as delivered (e.g. companion already replied)
    a_ids = runtime.reader._persist([mention_a])
    runtime.ledger.update_inbound(a_ids[0], delivery_status="delivered")

    # Bob sends an unmentioned video in the same group — must NOT pair with or steal Alice's mention!
    video_b = IncomingMessage(
        chat_name=group,
        sender="Bob",
        message_type="video",
        text="0:14",
        received_at="2027-01-01T02:20:10Z",
        fingerprint="group:bob:unpaired-video",
        is_group=True,
    )
    b_ids = runtime.reader._persist([video_b])
    assert len(b_ids) == 1
    assert runtime.reader.pair_group_videos() == []
    bob_row = runtime.ledger.get_inbound(b_ids[0])
    assert bob_row is not None and bob_row["delivery_status"] == "pending_pair"
    assert not bob_row.get("paired_text")
    assert runtime.ledger.get_active_task_lease(chat_name=group, sender="Bob") is None


def test_60px_chinese_group_nickname_label_recognized_and_white_bubble_rejected():
    width, height = 1080, 2340
    # Draw WeChat grey canvas (#EDEDED) with a 60px Chinese nickname on grey and a white text bubble below it
    image = Image.new("RGB", (width, height), (237, 237, 237))
    draw = ImageDraw.Draw(image)
    # White bubble at y=1480..1545 (65px tall)
    draw.rectangle((180, 1475, 520, 1550), fill=(255, 255, 255))
    # Another white bubble at y=1670..1730 (60px tall) — must NOT become sender_label!
    draw.rectangle((180, 1665, 420, 1735), fill=(255, 255, 255))
    pixels = list(image.getdata())

    bubbles = [
        # 60px-tall Chinese group nickname "黄天天" sitting on grey canvas (y=1407..1467)
        ChatBubble(
            text="黄天天",
            left=190,
            top=1407,
            right=310,
            bottom=1467,
            side="left",
            message_type="text",
        ),
        # 1-line white text bubble below it (y=1485..1535, 50px tall)
        ChatBubble(
            text="@Zacks 看下这个球",
            left=200,
            top=1485,
            right=500,
            bottom=1535,
            side="left",
            message_type="text",
        ),
        # 60px-tall white chat bubble above a video — must NOT be misclassified as sender_label
        ChatBubble(
            text="这是一条普通消息",
            left=200,
            top=1670,
            right=400,
            bottom=1730,
            side="left",
            message_type="text",
        ),
        ChatBubble(
            text="0:12",
            left=180,
            top=1760,
            right=460,
            bottom=1980,
            side="left",
            message_type="video",
        ),
    ]

    marked = _mark_sender_label_bubbles(
        bubbles,
        pixels=pixels,
        screen_width=width,
        screen_height=height,
    )
    assert marked[0].role == "sender_label"
    assert marked[0].text == "黄天天"
    assert marked[1].role != "sender_label"
    assert marked[2].role != "sender_label"

    messages = visual_bubbles_to_messages(
        marked,
        chat_name="zacks视频测试",
        is_group=True,
        received_at="2027-01-01T02:30:00Z",
        screen_width=width,
    )
    assert messages[0].sender == "黄天天"
    assert messages[0].text == "@Zacks 看下这个球"
    # Second bubble is > 64px below first (1670 - 1535 = 135px), so it does NOT inherit 黄天天
    assert messages[1].sender == "unknown"


def test_group_sender_inherit_gap_tightened_prevents_cross_user_bleed():
    bubbles = [
        ChatBubble(
            text="Alice",
            left=190,
            top=500,
            right=270,
            bottom=530,
            side="left",
            message_type="text",
            role="sender_label",
        ),
        ChatBubble(
            text="@Zacks 发个视频",
            left=200,
            top=550,
            right=480,
            bottom=600,
            side="left",
            message_type="text",
        ),
        # User B's nickname row was missed -> 95px gap (695 - 600 = 95 > 64)
        ChatBubble(
            text="0:15",
            left=180,
            top=695,
            right=460,
            bottom=915,
            side="left",
            message_type="video",
        ),
    ]
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks网球群",
        is_group=True,
        received_at="2027-01-01T02:35:00Z",
        screen_width=1080,
    )
    assert messages[0].sender == "Alice"
    assert messages[1].sender == "unknown"


def test_android10_notification_unwrapping_placeholder_drop_and_group_unknown_sender():
    dumpsys = """
    NotificationRecord(0x1 pkg=com.tencent.mm user=UserHandle{0} id=1)
      when=1735690001000
      extras={
        android.title=String (真实好友)
        android.text=String ([2条] 你好呀)
      }
    NotificationRecord(0x2 pkg=com.tencent.mm user=UserHandle{0} id=2)
      when=1735690002000
      extras={
        android.title=String
        android.text=String
      }
    NotificationRecord(0x3 pkg=com.tencent.mm user=UserHandle{0} id=3)
      when=1735690003000
      extras={
        android.title=null
        android.text=String (你收到了一条消息)
      }
    NotificationRecord(0x4 pkg=com.tencent.mm user=UserHandle{0} id=4)
      when=1735690004000
      extras={
        android.title=String (Zacks网球场预定小助手_1群)
        android.text=String ([视频])
      }
    NotificationRecord(0x5 pkg=com.tencent.mm user=UserHandle{0} id=5)
      when=1735690005000
      extras={
        android.title=String (Zacks网球场预定小助手_1群)
        android.text=String (黄天天: [视频])
      }
    """
    parsed = parse_wechat_notifications(
        dumpsys,
        allowlisted_chats=("Tt",),
        group_prefixes=("Zacks",),
        allow_all_private_chats=True,
    )
    assert len(parsed) == 3
    # Record 1: unwrapped private chat
    assert parsed[0].chat_name == "真实好友"
    assert parsed[0].sender == "真实好友"
    assert parsed[0].text == "你好呀"
    assert parsed[0].is_group is False
    # Record 2 & 3: bare String / null dropped completely!
    # Record 4: group notification without "昵称:" gets sender="unknown" (not chat_name)
    assert parsed[1].chat_name == "Zacks网球场预定小助手_1群"
    assert parsed[1].sender == "unknown"
    assert parsed[1].is_group is True
    assert parsed[1].message_type == "video"
    # Record 5: group notification with "昵称:" keeps extracted sender
    assert parsed[2].chat_name == "Zacks网球场预定小助手_1群"
    assert parsed[2].sender == "黄天天"
    assert parsed[2].is_group is True


def test_group_replies_include_at_sender_while_private_replies_unchanged(tmp_path: Path):
    # Unit test for helper edge cases
    assert (
        format_group_reply_text("收到视频了。", is_group=True, sender="黄天天", chat_name="Zacks群")
        == "@黄天天 收到视频了。"
    )
    assert (
        format_group_reply_text(
            "@黄天天 收到视频了。", is_group=True, sender="黄天天", chat_name="Zacks群"
        )
        == "@黄天天 收到视频了。"
    )
    assert (
        format_group_reply_text(
            "收到视频了。", is_group=True, sender="unknown", chat_name="Zacks群"
        )
        == "收到视频了。"
    )
    assert (
        format_group_reply_text(
            "收到视频了。", is_group=True, sender="Zacks群", chat_name="Zacks群"
        )
        == "收到视频了。"
    )
    assert (
        format_group_reply_text("收到视频了。", is_group=False, sender="Tt", chat_name="Tt")
        == "收到视频了。"
    )

    runtime, sender, _ = _build_runtime(tmp_path)
    group = "Zacks网球群"

    # 1. Group video ack + cancel ack
    runtime.reader._persist(
        [
            IncomingMessage(
                chat_name=group,
                sender="Alice",
                message_type="text",
                text="@Zacks 看下视频",
                received_at="2027-01-01T03:00:00Z",
                fingerprint="g:a:m",
                is_group=True,
            ),
            IncomingMessage(
                chat_name=group,
                sender="Alice",
                message_type="video",
                text="0:10",
                received_at="2027-01-01T03:00:02Z",
                fingerprint="g:a:v",
                is_group=True,
            ),
        ]
    )
    assert len(runtime.reader.pair_group_videos()) == 1
    assert sender.calls[-1]["messages"] == [f"@Alice {VIDEO_RECEIVED_ACK}"]

    # Cancel in group -> @Alice TASK_CANCELLED_REPLY
    cancel_ids = runtime.reader._persist(
        [
            IncomingMessage(
                chat_name=group,
                sender="Alice",
                message_type="text",
                text="@Zacks 取消",
                received_at="2027-01-01T03:00:10Z",
                fingerprint="g:a:cancel",
                is_group=True,
            )
        ]
    )
    assert len(cancel_ids) == 1
    runtime._deliver_webhooks()
    assert sender.calls[-1]["messages"] == [f"@Alice {TASK_CANCELLED_REPLY}"]

    # 2. Private chat video ack -> NO @sender prefix
    runtime.reader._persist(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="video",
                text="0:10",
                received_at="2027-01-01T03:01:00Z",
                fingerprint="p:tt:v",
                is_group=False,
            )
        ]
    )
    assert sender.calls[-1]["messages"] == [VIDEO_RECEIVED_ACK]

    # 3. Worker queue text reply & finished video caption in group vs private
    with patch.dict(os.environ, {"WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "true"}):
        runtime.worker_queue.enqueue(
            {
                "event_id": "evt-group-text",
                "task_id": "task-group-1",
                "chat_name": group,
                "sender": "Bob",
                "is_group": True,
                "message_type": "video",
                "event_type": "video_task_created",
                "text": "[视频]",
            }
        )
        c_status, _ = runtime.worker_queue.claim(worker_id="w1")
        assert c_status == 200
        status, _ = runtime.worker_queue.submit_result(
            worker_id="w1",
            task_id="task-group-1",
            event_id="evt-group-text",
            receiver=group,
            messages=["正手引拍很充分，建议击球点再靠前一点。"],
        )
        assert status == 200
        assert sender.calls[-1]["messages"] == ["@Bob 正手引拍很充分，建议击球点再靠前一点。"]

        # Finished video callback caption in group
        runtime.worker_queue.enqueue(
            {
                "event_id": "evt-group-vid",
                "task_id": "task-group-2",
                "chat_name": group,
                "sender": "Carol",
                "is_group": True,
                "message_type": "video",
                "event_type": "video_task_created",
                "text": "[视频]",
            }
        )
        c_status2, _ = runtime.worker_queue.claim(worker_id="w2")
        assert c_status2 == 200
        status2, _ = runtime.worker_queue.submit_result(
            worker_id="w2",
            task_id="task-group-2",
            event_id="evt-group-vid",
            receiver=group,
            file_id="drive-finished-1",
            caption="剪辑好了，发你看看。",
        )
        assert status2 == 200
        assert sender.calls[-1]["messages"] == ["@Carol 剪辑好了，发你看看。"]

        # Direct video_callback caption in group (without worker_queue pre-formatting)
        cb_status, _ = runtime.callbacks.enqueue(
            receiver=group,
            file_id="drive-finished-2",
            caption="慢动作对比版好了。",
            idempotency_key="direct-cb-group-1",
            sender="Dave",
        )
        assert cb_status == 200
        assert sender.calls[-1]["messages"] == ["@Dave 慢动作对比版好了。"]

        # Private chat worker text reply -> NO @Tt prefix
        runtime.worker_queue.enqueue(
            {
                "event_id": "evt-priv-text",
                "task_id": "task-priv-1",
                "chat_name": "Tt",
                "sender": "Tt",
                "is_group": False,
                "message_type": "video",
                "event_type": "video_task_created",
                "text": "[视频]",
            }
        )
        c_status3, _ = runtime.worker_queue.claim(worker_id="w3")
        assert c_status3 == 200
        status3, _ = runtime.worker_queue.submit_result(
            worker_id="w3",
            task_id="task-priv-1",
            event_id="evt-priv-text",
            receiver="Tt",
            messages=["发球抛球可以再高一点。"],
        )
        assert status3 == 200
        assert sender.calls[-1]["messages"] == ["发球抛球可以再高一点。"]


def test_match_inbound_video_bubble_refuses_mismatched_single_candidate():
    wrong_video = ChatBubble(
        text="0:22",
        left=180,
        top=700,
        right=460,
        bottom=920,
        side="left",
        message_type="video",
    )
    # Different duration even when only 1 candidate is visible -> must refuse!
    with pytest.raises(VideoBubbleAmbiguityError):
        match_inbound_video_bubble(
            [wrong_video],
            screen_width=1080,
            sender="Alice",
            is_group=True,
            left=180,
            top=400,
            right=460,
            bottom=620,
            duration_seconds=11,
            attributed_senders={(180, 700, 460, 920): "Alice"},
        )

    # Group chat with non-overlapping bounds and no matching duration -> must refuse!
    unlabeled_video = ChatBubble(
        text="[视频]",
        left=180,
        top=700,
        right=460,
        bottom=920,
        side="left",
        message_type="video",
    )
    with pytest.raises(VideoBubbleAmbiguityError):
        match_inbound_video_bubble(
            [unlabeled_video],
            screen_width=1080,
            sender="Alice",
            is_group=True,
            left=180,
            top=400,
            right=460,
            bottom=620,
            attributed_senders={(180, 700, 460, 920): "Alice"},
        )

    # Private chat scrolled slightly with matching duration -> still allowed!
    scrolled_private = ChatBubble(
        text="0:11",
        left=180,
        top=700,
        right=460,
        bottom=920,
        side="left",
        message_type="video",
    )
    matched = match_inbound_video_bubble(
        [scrolled_private],
        screen_width=1080,
        sender="Tt",
        is_group=False,
        left=180,
        top=400,
        right=460,
        bottom=620,
        duration_seconds=11,
    )
    assert matched is scrolled_private


def test_admin_mint_task_lease_defaults_group_sender_to_unknown(tmp_path: Path):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_GROUP_PREFIXES": "Zacks",
    }
    with patch.dict(os.environ, env, clear=False):
        bridge_app._runtime = None
        client = TestClient(bridge_app.app)
        resp_group = client.post(
            "/v1/wechat/task-lease",
            headers={"Authorization": "Bearer reply-token"},
            json={"chat_name": "Zacks网球群", "is_group": True},
        )
        assert resp_group.status_code == 200
        assert resp_group.json()["sender"] == "unknown"

        resp_private = client.post(
            "/v1/wechat/task-lease",
            headers={"Authorization": "Bearer reply-token"},
            json={"chat_name": "Tt"},
        )
        assert resp_private.status_code == 200
        assert resp_private.json()["sender"] == "Tt"
        bridge_app._runtime = None
