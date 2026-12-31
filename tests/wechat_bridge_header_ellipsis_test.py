"""Generic WeChat header matching for middle- and trailing-ellipsized titles."""

from __future__ import annotations

from wechat_bridge.visual_chat import header_matches_chat_name


def test_middle_ellipsis_matches_production_ocr_headers():
    assert header_matches_chat_name(
        "Zacks网球场..，2群(265)",
        "Zacks网球场预定小助手_2群",
    )
    assert header_matches_chat_name(
        "Zacks深圳...网球场(98)",
        "Zacks深圳市体育中心网球场",
    )


def test_middle_ellipsis_accepts_common_ocr_ellipsis_and_punctuation():
    requested = "Zacks网球场预定小助手_2群"
    assert header_matches_chat_name("Zacks网球场...2群(265)", requested)
    assert header_matches_chat_name("Zacks网球场..2群(265)", requested)
    assert header_matches_chat_name("Zacks网球场…2群(265)", requested)
    assert header_matches_chat_name("Zacks网球场.._2群(265)", requested)
    assert header_matches_chat_name("Zacks网球场..._2群（265）", requested)
    assert header_matches_chat_name("Zacks网球场..，_2群(265)", requested)
    assert header_matches_chat_name("Zacks深圳…网球场（98）", "Zacks深圳市体育中心网球场")


def test_middle_ellipsis_keeps_exact_and_existing_prefix_matching():
    assert header_matches_chat_name("Tt", "Tt")
    assert header_matches_chat_name("Zacks测试群(3)", "Zacks测试群")
    assert header_matches_chat_name("Zacks网球场预定小助手", "Zacks网球场预定小助手_2群")
    assert header_matches_chat_name("Zacks网球场预定小助手_2群", "Zacks网球场预定小助手")
    assert not header_matches_chat_name("订场列表", "Tt")
    assert not header_matches_chat_name("", "Tt")


def test_middle_ellipsis_rejects_same_prefix_different_groups():
    assert not header_matches_chat_name(
        "Zacks网球场..，2群(265)",
        "Zacks网球场预定小助手_1群",
    )
    assert not header_matches_chat_name(
        "Zacks深圳...网球场(98)",
        "Zacks深圳湾",
    )
    assert not header_matches_chat_name(
        "Zacks深圳...网球场(98)",
        "Zacks深圳湾网球场",
    )
    assert not header_matches_chat_name("Zacks...网球场(98)", "Zacks深圳市体育中心网球场")
    assert not header_matches_chat_name("Zacks...2群(265)", "Zacks网球场预定小助手_2群")
    assert not header_matches_chat_name("Zacks", "Zacks深圳湾")
    assert not header_matches_chat_name("Zacks...(3)", "Zacks测试群")


def test_middle_ellipsis_rejects_short_prefix_or_suffix():
    requested = "Zacks网球场预定小助手_2群"
    assert not header_matches_chat_name("Zacks网..，2群(265)", requested)
    assert not header_matches_chat_name("Zacks网球场..，群(265)", requested)
    assert not header_matches_chat_name("网球场..，2群(265)", requested)
    assert not header_matches_chat_name("Zacks网球场..，(265)", requested)


def test_middle_ellipsis_rejects_ambiguous_or_non_overlapping_markers():
    requested = "Zacks网球场预定小助手_2群"
    assert not header_matches_chat_name("Zacks网球场...预定...2群(265)", requested)
    assert not header_matches_chat_name("...2群(265)", requested)
    assert not header_matches_chat_name("预定小助手..，2群(265)", requested)


def test_trailing_ellipsis_matches_long_visible_prefix():
    assert header_matches_chat_name(
        "Zacks网球场预定小助手...",
        "Zacks网球场预定小助手_2群",
    )
    assert header_matches_chat_name(
        "Zacks网球场预定小助手…(12)",
        "Zacks网球场预定小助手_2群",
    )
    assert header_matches_chat_name(
        "Zacks深圳市体育中心...",
        "Zacks深圳市体育中心网球场",
    )


def test_trailing_ellipsis_rejects_short_or_foreign_prefixes():
    assert not header_matches_chat_name("Zacks...", "Zacks网球场预定小助手_2群")
    assert not header_matches_chat_name("Zacks网球...", "Zacks网球场预定小助手_2群")
    assert not header_matches_chat_name("Zacks深圳...", "Zacks深圳市体育中心网球场")
    assert not header_matches_chat_name("Zacks网球场预定小助手...", "Zacks深圳湾网球场")
    assert not header_matches_chat_name("订场列表...", "Zacks网球场预定小助手_2群")
