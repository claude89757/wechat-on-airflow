"""Allow-all ordinary private chats: discovery guards, header guard, and outbound gating."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.matching import (
    EXCLUDED_CHAT_DIGEST_PREFIX,
    chat_is_monitored,
    is_dynamic_private_chat_candidate,
    is_noise_chat_title,
    is_system_chat_name,
    outbound_receiver_allowed,
)
from wechat_bridge.notifications import parse_wechat_notifications
from wechat_bridge.reader import (
    AppiumChatSurface,
    InboundReader,
    IncomingMessage,
    dynamic_private_chat_should_open,
)
from wechat_bridge.settings import BridgeSettings, load_settings
from wechat_bridge.visual_chat import ChatListRow

ALLOWLIST = ("Tt", "zacks视频测试")
PREFIXES = ("Zacks", "zacks")
SYSTEM_CHATS = (
    "服务号",
    "订阅号",
    "订阅号消息",
    "微信支付",
    "微信团队",
    "微信运动",
    "腾讯新闻",
    "文件传输助手",
    "公众号",
    "折叠置顶聊天",
    "折叠的群聊",
)


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=ALLOWLIST,
        group_prefixes=PREFIXES,
        self_display_names=("ZacksBot", "Zacks"),
        mention_names=("ZacksBot", "Zacks"),
        group_video_pair_window_seconds=180,
        ledger_path=tmp_path / "ledger.sqlite3",
        media_dir=tmp_path / "media",
        lock_dir=tmp_path,
        sender_url="http://127.0.0.1:7001/v1/wechat/send",
        reply_token="reply-token",
        webhook_url="",
        webhook_secret="",
        drive_credentials_path="",
        drive_folder_id="",
        video_media_paths=("/sdcard/Movies/WeiXin",),
        poll_interval_seconds=4.0,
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
    values.update(overrides)
    settings = BridgeSettings(**values)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


def _row(name: str, *, unread: bool = False, digest: str = "digest-a") -> ChatListRow:
    return ChatListRow(
        chat_name=name,
        left=0,
        top=100,
        right=1080,
        bottom=280,
        has_unread=unread,
        preview_digest=digest,
        preview_text="预览",
        timestamp_text="上午9:00",
    )


class _Harness:
    """AppiumChatSurface with phone interactions replaced by in-memory stubs."""

    def __init__(self, tmp_path: Path, *, allow_all: bool, rows: list[ChatListRow], header: str):
        self.ledger = BridgeLedger(tmp_path / "ledger.sqlite3")
        surface = AppiumChatSurface.__new__(AppiumChatSurface)
        surface.ledger = self.ledger
        surface.allowlisted_chats = ALLOWLIST
        surface.clock = lambda: datetime(2027, 1, 1, 4, 0, tzinfo=UTC)
        surface.full_scan_interval_seconds = 300
        surface.allow_all_private_chats = allow_all
        surface._excluded_dynamic_chats = set()
        surface._chat_list_rows = list(rows)
        surface._chat_list_screen_size = (1080, 2340)
        surface._preview_digests = {}
        surface._last_scanned_at = {}
        surface._notified_chats = set()
        surface._verified_chat_png = b""
        surface._open_via = "direct_tap"
        surface._chat_list_dirty = False
        surface._chat_list_scanned = True
        surface._chat_list_readable = True
        self.opened: list[str] = []
        self.read: list[str] = []
        self.header = header
        self.rows = rows

        def recent(_prefixes=()):
            return [row.chat_name for row in self.rows]

        def fresh():
            surface._chat_list_rows = list(self.rows)
            surface._chat_list_scanned = True
            surface._chat_list_readable = True

        def open_chat(chat_name: str) -> bool:
            self.opened.append(chat_name)
            surface._verified_chat_png = b"png"
            return True

        def read_open(chat_name, _self_names, received_at, _allow, _prefixes):
            self.read.append(chat_name)
            return [
                IncomingMessage(
                    chat_name=chat_name,
                    sender=chat_name,
                    message_type="text",
                    text="你好",
                    received_at=received_at,
                    fingerprint=f"ocr:{chat_name}:1,1,2,2:你好",
                )
            ]

        surface._recent_chat_names = recent  # type: ignore[method-assign]
        surface._ensure_fresh_chat_list = fresh  # type: ignore[method-assign]
        surface.open_chat = open_chat  # type: ignore[method-assign]
        surface._read_open_chat = read_open  # type: ignore[method-assign]
        surface._return_to_chats = lambda: None  # type: ignore[method-assign]
        self.surface = surface

    def targets(self) -> list[str]:
        return self.surface._target_chats(ALLOWLIST, PREFIXES)

    def collect(self, chat_name: str) -> list[IncomingMessage]:
        return self.surface.collect_chat(chat_name, ALLOWLIST, ("Zacks",), PREFIXES)


def _patch_header(monkeypatch, harness: _Harness) -> None:
    monkeypatch.setattr(
        "wechat_bridge.reader.verify_chat_header",
        lambda _png, _name: (True, harness.header),
    )


def test_allow_all_private_chats_env_parsing(monkeypatch, tmp_path):
    monkeypatch.setenv("WECHAT_BRIDGE_LEDGER_PATH", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.delenv("WECHAT_BRIDGE_ALLOW_ALL_PRIVATE_CHATS", raising=False)
    assert load_settings().allow_all_private_chats is False
    monkeypatch.setenv("WECHAT_BRIDGE_ALLOW_ALL_PRIVATE_CHATS", "true")
    assert load_settings().allow_all_private_chats is True
    monkeypatch.setenv("WECHAT_BRIDGE_ALLOW_ALL_PRIVATE_CHATS", "false")
    assert load_settings().allow_all_private_chats is False


def test_system_group_and_noise_titles_are_not_dynamic_private_candidates():
    for name in SYSTEM_CHATS:
        assert is_system_chat_name(name), name
        assert not is_dynamic_private_chat_candidate(name, ALLOWLIST, PREFIXES), name
    for name in ("某个群(50)", "某个群（12）"):
        assert not is_dynamic_private_chat_candidate(name, ALLOWLIST, PREFIXES), name
    for name in ("", "   ", "上午9:00", "昨天", "...", "LB AGING ENS AINA SANS OSI ST"):
        assert is_noise_chat_title(name), name
        assert not is_dynamic_private_chat_candidate(name, ALLOWLIST, PREFIXES), name
    for name in ("Tt", "Zacks网球场预定小助手_1群", "zacks视频测试"):
        assert not is_dynamic_private_chat_candidate(name, ALLOWLIST, PREFIXES), name
        assert chat_is_monitored(name, ALLOWLIST, PREFIXES, allow_all_private_chats=False)
    for name in ("小王", "Alice", "大沙河分支机构"):
        assert is_dynamic_private_chat_candidate(name, ALLOWLIST, PREFIXES), name
        assert chat_is_monitored(name, ALLOWLIST, PREFIXES, allow_all_private_chats=True)
        assert not chat_is_monitored(name, ALLOWLIST, PREFIXES, allow_all_private_chats=False)


def test_dynamic_open_policy_never_full_scans_or_opens_first_sight_without_unread():
    first = dynamic_private_chat_should_open(
        visible_row=_row("小王"),
        previous_digest=None,
        has_notification=False,
        has_pending_video=False,
    )
    assert first == (False, "dynamic_baseline_seeded")
    unchanged = dynamic_private_chat_should_open(
        visible_row=_row("小王"),
        previous_digest="digest-a",
        has_notification=False,
        has_pending_video=False,
    )
    assert unchanged == (False, "chat_list_unchanged")
    unread = dynamic_private_chat_should_open(
        visible_row=_row("小王", unread=True),
        previous_digest=None,
        has_notification=False,
        has_pending_video=False,
    )
    assert unread == (True, "unread")
    changed = dynamic_private_chat_should_open(
        visible_row=_row("小王", digest="digest-b"),
        previous_digest="digest-a",
        has_notification=False,
        has_pending_video=False,
    )
    assert changed == (True, "preview_changed")
    excluded = dynamic_private_chat_should_open(
        visible_row=_row("小王", unread=True),
        previous_digest=f"{EXCLUDED_CHAT_DIGEST_PREFIX}dynamic",
        has_notification=False,
        has_pending_video=False,
    )
    assert excluded[0] is False


def test_discovery_includes_private_only_when_enabled_and_excludes_system_rows(tmp_path):
    rows = [
        _row("Tt"),
        _row("Zacks网球场预定小助手_1群"),
        _row("公众号", unread=True),
        _row("服务号"),
        _row("订阅号消息", unread=True),
        _row("陌生群(50)", unread=True),
        _row("LB AGING ENS AINA SANS OSI ST"),
        _row("小王"),
    ]
    off = _Harness(tmp_path / "off", allow_all=False, rows=rows, header="小王")
    (tmp_path / "off").mkdir(exist_ok=True)
    assert off.targets() == ["Tt", "zacks视频测试", "Zacks网球场预定小助手_1群"]
    (tmp_path / "on").mkdir(exist_ok=True)
    on = _Harness(tmp_path / "on", allow_all=True, rows=rows, header="小王")
    targets = on.targets()
    assert "小王" in targets
    assert "Zacks网球场预定小助手_1群" in targets
    for name in ("公众号", "服务号", "订阅号消息", "陌生群(50)", "LB AGING ENS AINA SANS OSI ST"):
        assert name not in targets


def test_first_sighting_without_unread_seeds_baseline_without_opening(tmp_path, monkeypatch):
    harness = _Harness(tmp_path, allow_all=True, rows=[_row("小王")], header="小王")
    _patch_header(monkeypatch, harness)
    assert harness.collect("小王") == []
    assert harness.opened == []
    stored = harness.ledger.get_chat_list_scan_state("小王")
    assert stored is not None and stored["preview_digest"] == "digest-a"
    # Unchanged later, even past the periodic full-scan interval: still not opened.
    harness.surface.clock = lambda: datetime(2027, 1, 2, 4, 0, tzinfo=UTC)
    assert harness.collect("小王") == []
    assert harness.opened == []


def test_private_chat_opens_on_unread_or_preview_change(tmp_path, monkeypatch):
    harness = _Harness(tmp_path, allow_all=True, rows=[_row("小王")], header="小王")
    _patch_header(monkeypatch, harness)
    harness.collect("小王")
    harness.rows = [_row("小王", digest="digest-b")]
    messages = harness.collect("小王")
    assert harness.opened == ["小王"]
    assert [item.chat_name for item in messages] == ["小王"]

    unread = _Harness(
        tmp_path / "u", allow_all=True, rows=[_row("小李", unread=True)], header="小李"
    )
    (tmp_path / "u").mkdir(exist_ok=True)
    _patch_header(monkeypatch, unread)
    assert [item.text for item in unread.collect("小李")] == ["你好"]
    assert unread.opened == ["小李"]


def test_system_chats_with_unread_are_never_opened(tmp_path, monkeypatch):
    rows = [_row(name, unread=True) for name in SYSTEM_CHATS]
    harness = _Harness(tmp_path, allow_all=True, rows=rows, header="服务号")
    _patch_header(monkeypatch, harness)
    targets = harness.targets()
    for name in SYSTEM_CHATS:
        assert name not in targets
    assert harness.opened == []


def test_unnamed_group_header_member_count_is_excluded_after_open(tmp_path, monkeypatch):
    harness = _Harness(
        tmp_path,
        allow_all=True,
        rows=[_row("大沙河分支机构", unread=True)],
        header="大沙河分支机构(12)",
    )
    _patch_header(monkeypatch, harness)
    assert "大沙河分支机构" in harness.targets()
    assert harness.collect("大沙河分支机构") == []
    assert harness.opened == ["大沙河分支机构"]
    assert harness.read == []
    stored = harness.ledger.get_chat_list_scan_state("大沙河分支机构")
    assert stored is not None
    assert str(stored["preview_digest"]).startswith(EXCLUDED_CHAT_DIGEST_PREFIX)
    # Remembered exclusion: later unread does not reopen it and it leaves discovery.
    harness.rows = [_row("大沙河分支机构", unread=True, digest="digest-z")]
    assert harness.collect("大沙河分支机构") == []
    assert harness.opened == ["大沙河分支机构"]
    assert "大沙河分支机构" not in harness.targets()


def test_system_header_after_open_is_excluded(tmp_path, monkeypatch):
    harness = _Harness(
        tmp_path, allow_all=True, rows=[_row("某某助手", unread=True)], header="服务号"
    )
    _patch_header(monkeypatch, harness)
    assert harness.collect("某某助手") == []
    assert harness.read == []


def test_zacks_prefix_group_behaviour_unchanged(tmp_path, monkeypatch):
    for allow_all in (False, True):
        base = tmp_path / str(allow_all)
        base.mkdir()
        harness = _Harness(
            base,
            allow_all=allow_all,
            rows=[_row("Zacks网球场预定小助手_1群")],
            header="Zacks网球场预定小助手_1群(480)",
        )
        _patch_header(monkeypatch, harness)
        # No baseline yet: existing behaviour opens the prefix group.
        harness.collect("Zacks网球场预定小助手_1群")
        assert harness.opened == ["Zacks网球场预定小助手_1群"]
        assert harness.read == ["Zacks网球场预定小助手_1群"]


def _inbound(chat: str, fingerprint: str) -> IncomingMessage:
    return IncomingMessage(
        chat_name=chat,
        sender=chat,
        message_type="text",
        text="帮我剪一下",
        received_at="2027-01-01T04:00:00Z",
        fingerprint=fingerprint,
    )


def test_persist_accepts_private_chat_only_when_enabled(tmp_path):
    off = _settings(tmp_path / "off")
    (tmp_path / "off").mkdir(exist_ok=True)
    reader = InboundReader(off, BridgeLedger(off.ledger_path))
    assert reader.persist_messages([_inbound("小王", "ocr:小王:1,1,2,2:帮我剪一下")]) == []

    on = _settings(tmp_path / "on", allow_all_private_chats=True)
    (tmp_path / "on").mkdir(exist_ok=True)
    ledger = BridgeLedger(on.ledger_path)
    reader = InboundReader(on, ledger)
    assert len(reader.persist_messages([_inbound("小王", "ocr:小王:1,1,2,2:帮我剪一下")])) == 1
    for index, name in enumerate(("公众号", "服务号", "陌生群(50)")):
        assert reader.persist_messages([_inbound(name, f"ocr:{name}:{index}:帮我剪一下")]) == []
    # Notification payloads for dynamic private chats are deferred to a header-checked open.
    notification = replace(
        _inbound("小赵", "notification:小赵:小赵:帮我剪一下:1"),
    )
    assert reader.persist_messages([notification]) == []
    ledger.record_chat_list_scan(
        "大沙河分支机构", preview_digest=f"{EXCLUDED_CHAT_DIGEST_PREFIX}dynamic"
    )
    assert (
        reader.persist_messages(
            [_inbound("大沙河分支机构", "ocr:大沙河分支机构:1,1,2,2:帮我剪一下")]
        )
        == []
    )


def _notification_dump(title: str, body: str) -> str:
    return (
        "NotificationRecord(0x1 pkg=com.tencent.mm user=UserHandle{0})\n"
        f"    android.title=String ({title})\n"
        f"    android.text=String ({body})\n"
    )


def test_notifications_include_private_chats_only_when_enabled():
    dump = _notification_dump("小王", "你好") + _notification_dump("公众号", "新闻")
    off = parse_wechat_notifications(dump, allowlisted_chats=ALLOWLIST, group_prefixes=PREFIXES)
    assert [item.chat_name for item in off] == []
    on = parse_wechat_notifications(
        dump,
        allowlisted_chats=ALLOWLIST,
        group_prefixes=PREFIXES,
        allow_all_private_chats=True,
    )
    assert [item.chat_name for item in on] == ["小王"]


def test_outbound_receiver_policy():
    assert outbound_receiver_allowed("小王", ALLOWLIST, PREFIXES, allow_all_private_chats=False)
    assert outbound_receiver_allowed("小王", ALLOWLIST, PREFIXES, allow_all_private_chats=True)
    assert outbound_receiver_allowed("Tt", ALLOWLIST, PREFIXES, allow_all_private_chats=True)
    assert outbound_receiver_allowed(
        "Zacks网球场预定小助手_1群", ALLOWLIST, PREFIXES, allow_all_private_chats=True
    )
    for name in ("服务号", "公众号", "文件传输助手", "陌生群(50)"):
        assert not outbound_receiver_allowed(
            name, ALLOWLIST, PREFIXES, allow_all_private_chats=True
        )


def test_reply_and_video_callback_api_gate_when_enabled(tmp_path, monkeypatch):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_VIDEO_CALLBACK_TOKEN": "callback-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt,zacks视频测试",
        "WECHAT_BRIDGE_GROUP_PREFIXES": "Zacks,zacks",
        "WECHAT_BRIDGE_COMPANION_ENABLED": "false",
        "WECHAT_BRIDGE_ALLOW_ALL_PRIVATE_CHATS": "true",
    }
    sent: list[str] = []

    class FakeReplies:
        def enqueue(self, **kwargs):
            sent.append(kwargs["receiver"])
            return 202, {"success": False, "queued": True}

    class FakeCallbacks:
        def enqueue(self, **kwargs):
            sent.append(kwargs["receiver"])
            return 202, {"success": False, "queued": True}

        def cleanup_stale_local(self):
            return None

    with patch.dict(os.environ, env, clear=False):
        from wechat_bridge.runtime import BridgeRuntime

        settings = load_settings()
        settings.media_dir.mkdir(parents=True, exist_ok=True)
        runtime = BridgeRuntime(settings, ledger=BridgeLedger(settings.ledger_path))
        runtime.replies = FakeReplies()
        runtime.callbacks = FakeCallbacks()
        bridge_app.RUNTIME = runtime
        try:
            client = TestClient(bridge_app.app)
            health = client.get("/healthz").json()
            assert health["allow_all_private_chats"] is True
            headers = {"Authorization": "Bearer reply-token"}
            ok = client.post(
                "/v1/wechat/reply",
                headers=headers,
                json={"receiver": "小王", "messages": ["你好"], "idempotency_key": "r-1"},
            )
            assert ok.status_code == 202
            for index, name in enumerate(("服务号", "公众号", "陌生群(50)")):
                denied = client.post(
                    "/v1/wechat/reply",
                    headers=headers,
                    json={"receiver": name, "messages": ["你好"], "idempotency_key": f"r-x{index}"},
                )
                assert denied.status_code == 403
                assert denied.json()["error"] == "chat_not_allowed"
            runtime.ledger.record_chat_list_scan(
                "大沙河分支机构", preview_digest=f"{EXCLUDED_CHAT_DIGEST_PREFIX}dynamic"
            )
            denied = client.post(
                "/v1/wechat/reply",
                headers=headers,
                json={
                    "receiver": "大沙河分支机构",
                    "messages": ["你好"],
                    "idempotency_key": "r-g",
                },
            )
            assert denied.status_code == 403
            cb_headers = {"Authorization": "Bearer callback-token"}
            ok = client.post(
                "/v1/wechat/video-callback",
                headers=cb_headers,
                json={"receiver": "小王", "file_id": "file-1"},
            )
            assert ok.status_code == 202
            denied = client.post(
                "/v1/wechat/video-callback",
                headers=cb_headers,
                json={"receiver": "微信支付", "file_id": "file-2"},
            )
            assert denied.status_code == 403
            assert sent == ["小王", "小王"]
        finally:
            bridge_app.RUNTIME = None
