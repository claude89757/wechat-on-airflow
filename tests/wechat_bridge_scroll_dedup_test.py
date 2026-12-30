"""Vertical scroll shifts must not re-record the same inbound text bubble."""

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.reader import InboundReader, IncomingMessage
from wechat_bridge.settings import BridgeSettings


def _settings(tmp_path) -> BridgeSettings:
    settings = BridgeSettings(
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
        webhook_max_attempts=1,
        drive_max_attempts=1,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
        companion_enabled=False,
    )
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


class FakeSurface:
    def __init__(self, messages):
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        raise AssertionError("no video export")

    def close(self):
        return None


def _bubble(text: str, *, top: int, fingerprint_top: int | None = None) -> IncomingMessage:
    y = fingerprint_top if fingerprint_top is not None else top
    return IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text=text,
        received_at="1",
        fingerprint=f"ocr:Tt:172,{y},451,{y + 80}:{text}",
        left=172,
        top=top,
        right=451,
        bottom=top + 80,
    )


def test_scroll_shift_does_not_rerecord_same_text_bubble(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([]),
        chat_surface_factory=lambda: FakeSurface([_bubble("今天练正手", top=400)]),
    )
    first = reader.sweep(deadline=10**9)
    assert len(first) == 1
    reader.chat_surface_factory = lambda: FakeSurface([_bubble("今天练正手", top=260)])
    second = reader.sweep(deadline=10**9)
    assert second == []
    reader.chat_surface_factory = lambda: FakeSurface(
        [_bubble("今天练正手", top=180), _bubble("再发一条新的", top=420)]
    )
    third = reader.sweep(deadline=10**9)
    assert len(third) == 1
    stored = ledger.get_inbound(third[0])
    assert stored is not None
    assert stored["text"] == "再发一条新的"


def test_identical_text_new_bubble_is_kept_when_previous_scrolled_away(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([]),
        chat_surface_factory=lambda: FakeSurface([_bubble("ok", top=400)]),
    )
    first = reader.sweep(deadline=10**9)
    assert len(first) == 1
    reader.chat_surface_factory = lambda: FakeSurface([_bubble("下一句", top=500)])
    reader.sweep(deadline=10**9)
    reader.chat_surface_factory = lambda: FakeSurface([_bubble("ok", top=520)])
    third = reader.sweep(deadline=10**9)
    assert len(third) == 1
    stored = ledger.get_inbound(third[0])
    assert stored is not None
    assert stored["text"] == "ok"
