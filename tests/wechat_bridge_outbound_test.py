"""Outbound WeChat text stays brief and human-like."""

from wechat_bridge.outbound import (
    QUOTA_EXHAUSTED_REPLY,
    normalize_outbound_text,
)


def test_short_human_messages_are_preserved():
    assert normalize_outbound_text("收到视频了，我先看一下。") == "收到视频了，我先看一下。"
    assert normalize_outbound_text(QUOTA_EXHAUSTED_REPLY) == QUOTA_EXHAUSTED_REPLY


def test_desk_replies_clip_to_two_sentences():
    cleaned = normalize_outbound_text("先热身。再练正手。最后记得拉伸放松。")
    assert cleaned == "先热身。再练正手。"


def test_urls_and_bullet_walls_are_collapsed():
    cleaned = normalize_outbound_text(
        "分析好了 https://drive.google.com/file/d/abc12345678901234567/view\n"
        "- 第一条很长的说明\n"
        "- 第二条也很长\n"
        "- 第三条继续展开细节直到超过限制"
    )
    assert "http" not in cleaned
    assert "drive.google.com" not in cleaned
    assert "-" not in cleaned
    assert len(cleaned) <= 80
