"""Inbound events persist once and keep a stable webhook payload schema."""

from wechat_bridge.ledger import BridgeLedger, build_event_id, event_payload
from wechat_bridge.notifications import parse_wechat_notifications
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.settings import BridgeSettings


def _settings(tmp_path) -> BridgeSettings:
    return BridgeSettings(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("文件传输助手", "Zacks"),
        group_prefixes=(),
        self_display_names=("ZacksBot",),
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
        poll_interval_seconds=4.0,
        max_lock_seconds=20.0,
        video_export_timeout_seconds=10.0,
        webhook_max_attempts=3,
        drive_max_attempts=3,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
    )


class FakeSurface:
    def __init__(self, messages):
        self.messages = messages
        self.closed = False

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        raise AssertionError("video export should not run in this test")

    def close(self):
        self.closed = True


def test_duplicate_inbound_event_is_recorded_once(tmp_path):
    ledger = BridgeLedger(tmp_path / "ledger.sqlite3")
    event_id = build_event_id(
        chat_name="Zacks",
        sender="Zacks",
        message_type="text",
        text="hello",
        received_at="notification:Zacks:Zacks:hello:1",
        fingerprint="notification:Zacks:Zacks:hello:1",
    )
    event = {
        "event_id": event_id,
        "chat_name": "Zacks",
        "sender": "Zacks",
        "message_type": "text",
        "text": "hello",
        "received_at": "2026-12-30T06:00:00Z",
        "delivery_status": "pending_webhook",
        "fingerprint": "notification:Zacks:Zacks:hello:1",
    }
    first, row = ledger.record_inbound(event)
    second, again = ledger.record_inbound(event)
    assert first == "inserted"
    assert second == "duplicate"
    assert row["event_id"] == again["event_id"]
    payload = event_payload(row)
    assert set(payload) == {
        "event_id",
        "chat_name",
        "sender",
        "message_type",
        "text",
        "received_at",
        "local_file_path",
        "google_drive_file_id",
        "google_drive_web_view_link",
        "delivery_status",
        "is_group",
        "mentioned_bot",
        "paired_text",
        "event_type",
        "naming_prefix",
        "session_title",
        "task_label",
        "drive_filename",
        "group_name",
        "gpt_session_group",
        "gpt_project_name",
    }
    assert payload["message_type"] == "text"
    assert payload["google_drive_file_id"] is None


def test_reader_ignores_outgoing_and_deduplicates_sweeps(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    inbound = IncomingMessage(
        chat_name="Zacks",
        sender="Zacks",
        message_type="text",
        text="场地怎么样",
        received_at="1710000000000",
        fingerprint="notification:Zacks:Zacks:场地怎么样:1710000000000",
    )
    outgoing = IncomingMessage(
        chat_name="Zacks",
        sender="ZacksBot",
        message_type="text",
        text="自动回复",
        received_at="1710000000001",
        fingerprint="notification:Zacks:ZacksBot:自动回复:1710000000001",
        outgoing=True,
    )
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([inbound, outgoing]),
    )
    first = reader.sweep(deadline=10**9)
    second = reader.sweep(deadline=10**9)
    assert len(first) == 1
    assert second == []
    stored = ledger.get_inbound(first[0])
    assert stored is not None
    assert stored["text"] == "场地怎么样"
    assert stored["delivery_status"] == "pending_webhook"


def test_notification_parser_keeps_allowlisted_video_and_text():
    dumpsys = """
    NotificationRecord(pkg=com.tencent.mm
      android.title=Zacks
      android.text=今晚打球吗
      when=1710000000000
    )
    NotificationRecord(pkg=com.tencent.mm
      android.title=Zacks
      android.text=[视频]
      when=1710000001000
    )
    NotificationRecord(pkg=com.tencent.mm
      android.title=其他群
      android.text=忽略
      when=1710000002000
    )
    NotificationRecord(pkg=com.other
      android.title=Zacks
      android.text=不是微信
    )
    """
    found = parse_wechat_notifications(dumpsys, allowlisted_chats=("Zacks",))
    assert [(item.message_type, item.text) for item in found] == [
        ("text", "今晚打球吗"),
        ("video", "[视频]"),
    ]
