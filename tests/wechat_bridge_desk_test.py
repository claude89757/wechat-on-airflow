"""Pre-sales customer-service desk prompt, DeepSeek payload, and context isolation."""

from __future__ import annotations

from wechat_bridge.companion import SYSTEM_PROMPT, CompanionAgent, desk_context_key
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.outbound import COMPANION_FALLBACK_REPLY, brief_reply
from wechat_bridge.reader import IncomingMessage
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings, load_settings


class FakeSender:
    def __init__(self):
        self.calls = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": True, "sent_count": len(kwargs["messages"])}

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


class FakeResponse:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.calls = []

    def post(self, url, headers, json, timeout):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return FakeResponse(
            {"choices": [{"message": {"content": "今天先练正手。记得热身。第三句不要。"}}]}
        )


class FakeSurface:
    def __init__(self, messages):
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        raise AssertionError("video export should not run in this test")

    def close(self):
        return None


def _settings(tmp_path) -> BridgeSettings:
    settings = BridgeSettings(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt", "Ann"),
        group_prefixes=("Zacks",),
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
        companion_api_key="desk-key",
        companion_cooldown_seconds=5,
    )
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


def test_default_desk_model_is_deepseek_flash(monkeypatch):
    monkeypatch.delenv("WECHAT_BRIDGE_COMPANION_MODEL", raising=False)
    settings = load_settings()
    assert settings.companion_model == "deepseek-flash"
    assert settings.companion_base_url == "https://api.deepseek.com/v1"


def test_desk_prompt_is_restrained_and_request_disables_thinking():
    session = FakeSession()
    agent = CompanionAgent(
        enabled=True,
        api_key="desk-key",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-flash",
        timeout_seconds=2,
        session=session,
    )
    reply = agent.reply("今天练什么")
    assert reply == "今天先练正手。记得热身。"
    assert "一句" in SYSTEM_PROMPT
    assert "最多两句" in SYSTEM_PROMPT
    for banned in ("您好", "请问有什么可以帮您", "想了解哪方面", "很高兴为您服务"):
        assert banned in SYSTEM_PROMPT
    assert "禁止使用这些套话" in SYSTEM_PROMPT
    assert "友好、礼貌、自然" in SYSTEM_PROMPT
    assert "在的，发视频或者直接说需求就行" in SYSTEM_PROMPT
    assert "视频发过来就行" in SYSTEM_PROMPT
    assert "说事就行" not in SYSTEM_PROMPT
    payload = session.calls[0]["json"]
    assert session.calls[0]["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert payload["model"] == "deepseek-flash"
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["messages"][0]["content"] == SYSTEM_PROMPT
    assert payload["messages"][1]["content"] == "今天练什么"
    assert len(payload["messages"]) == 2


def test_desk_context_keys_isolate_private_users_and_groups():
    assert desk_context_key(chat_name="Tt", is_group=False) == "private:Tt"
    assert desk_context_key(chat_name="Ann", is_group=False) == "private:Ann"
    assert (
        desk_context_key(chat_name="Zacks网球交流", is_group=True, sender="Alice")
        == "group:Zacks网球交流:Alice"
    )
    assert (
        desk_context_key(chat_name="Zacks训练营", is_group=True, sender="Bob")
        == "group:Zacks训练营:Bob"
    )
    assert desk_context_key(chat_name="Tt", is_group=False) != desk_context_key(
        chat_name="Tt", is_group=True
    )


def test_desk_rate_limit_does_not_mix_private_users_or_groups(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    session = FakeSession()
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=ReplyService(ledger, sender, "phone"),
        companion=CompanionAgent(
            enabled=True,
            api_key="desk-key",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
            timeout_seconds=2,
            session=session,
        ),
    )
    first = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="今天练什么",
        received_at="1",
        fingerprint="desk-tt",
    )
    runtime.reader.notification_surface = FakeSurface([first])
    runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    second = IncomingMessage(
        chat_name="Ann",
        sender="Ann",
        message_type="text",
        text="今天练什么",
        received_at="2",
        fingerprint="desk-ann",
    )
    runtime.reader.notification_surface = FakeSurface([second])
    runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    group = IncomingMessage(
        chat_name="Zacks网球交流",
        sender="Alice",
        message_type="text",
        text="@Zacks 今天练什么",
        received_at="3",
        fingerprint="desk-group",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = FakeSurface([group])
    runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    assert [call["receiver"] for call in sender.calls] == ["Tt", "Ann", "Zacks网球交流"]
    assert ledger.last_companion_reply("private:Tt")
    assert ledger.last_companion_reply("private:Ann")
    assert ledger.last_companion_reply("group:Zacks网球交流:Alice")
    assert ledger.last_companion_reply("private:Zacks网球交流") == ""
    assert brief_reply(COMPANION_FALLBACK_REPLY) == COMPANION_FALLBACK_REPLY
