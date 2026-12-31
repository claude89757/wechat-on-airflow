"""Canonical 私聊/群聊 naming and GPT project metadata."""

from wechat_bridge.ledger import event_payload
from wechat_bridge.naming import (
    drive_filename,
    naming_metadata,
    naming_prefix,
    sanitize_display_name,
    session_title,
    task_label,
)


def test_private_and_group_prefixes_keep_chinese_names():
    assert naming_prefix(is_group=False, username="Tt") == "私聊-Tt"
    assert naming_prefix(is_group=True, username="张三") == "群聊-张三"
    assert sanitize_display_name(" Tt/../x ") == "Ttx"
    assert drive_filename(is_group=False, username="Tt", event_id="abcdef1234567890ffff") == (
        "私聊-Tt_abcdef1234567890.mp4"
    )
    assert drive_filename(is_group=True, username="张三", event_id="99887766abcd1234eeee") == (
        "群聊-张三_99887766abcd1234.mp4"
    )
    assert session_title(is_group=False, username="Tt", task="正手分析") == "私聊-Tt 正手分析"
    assert task_label(is_group=True, username="张三", task="步伐") == "群聊-张三-步伐"


def test_webhook_payload_includes_naming_and_gpt_project_metadata():
    payload = event_payload(
        {
            "event_id": "abcdef1234567890ffff",
            "chat_name": "Zacks网球交流",
            "sender": "张三",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-30T06:00:00Z",
            "local_file_path": None,
            "google_drive_file_id": "file-1",
            "google_drive_web_view_link": None,
            "delivery_status": "delivered",
            "is_group": 1,
            "mentioned_bot": 1,
            "paired_text": "@Zacks 看正手",
        },
        gpt_project_name="Zacks-on-Astra",
    )
    assert payload["naming_prefix"] == "群聊-张三"
    assert payload["group_name"] == "Zacks网球交流"
    assert payload["drive_filename"] == "群聊-张三_abcdef1234567890.mp4"
    assert payload["session_title"].startswith("群聊-张三 ")
    assert payload["task_label"].startswith("群聊-张三-")
    assert payload["gpt_session_group"] == "Zacks-on-Astra"
    assert payload["gpt_project_name"] == "Zacks-on-Astra"

    private = naming_metadata(
        chat_name="Tt",
        sender="Tt",
        is_group=False,
        event_id="ffffeeee11112222",
        task="视频分析",
        gpt_project_name="wechat-on-airflow",
    )
    assert private["naming_prefix"] == "私聊-Tt"
    assert private["drive_filename"] == "私聊-Tt_ffffeeee11112222.mp4"
    assert private["group_name"] is None
    assert private["gpt_project_name"] == "wechat-on-airflow"
