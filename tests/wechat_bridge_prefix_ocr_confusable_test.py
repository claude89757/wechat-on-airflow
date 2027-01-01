"""Generic single-character OCR corrections for configured group prefixes."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from PIL import Image

from tests.wechat_bridge_allow_all_private_chats_test import _settings
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.matching import (
    chat_is_group,
    correct_chat_group_prefix,
    is_dynamic_private_chat_candidate,
    matches_group_prefix,
)
from wechat_bridge.reader import AppiumChatSurface, InboundReader, IncomingMessage
from wechat_bridge.video_send import AppiumVideoSurface
from wechat_bridge.visual_chat import ChatListRow, OcrBox, header_matches_chat_name

PREFIXES = ("Zacks", "zacks")
CANONICAL = "Zacks网球场预定小助手_2群"
MISREAD = "2acks网球场预定小助手_2群"
NOW = datetime(2027, 1, 1, 13, 57, tzinfo=UTC)


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (1080, 2340), (237, 237, 237)).save(buffer, format="PNG")
    return buffer.getvalue()


def _ocr_rows(titles: list[str]) -> list[OcrBox]:
    lines: list[OcrBox] = []
    for index, title in enumerate(titles):
        top = 280 + index * 194
        lines.append(OcrBox(text=title, left=206, top=top, right=688, bottom=top + 40))
        lines.append(OcrBox(text="公测公告", left=208, top=top + 65, right=760, bottom=top + 97))
    return lines


class _Surface:
    def __init__(self, tmp_path, monkeypatch, titles, *, configured=False, allow_all=True):
        self.png = _png()
        self.titles = list(titles)
        self.taps: list[tuple[int, int]] = []
        self.searches: list[str] = []
        self.header = CANONICAL
        self.now = NOW
        self.reads: list[tuple[str, bool]] = []
        self.ledger = BridgeLedger(tmp_path / "ledger.sqlite3")

        driver = SimpleNamespace(
            get_screenshot_as_png=lambda: self.png,
            get_window_size=lambda: {"width": 1080, "height": 2340},
            tap=lambda points: self.taps.append(tuple(points[0])),
        )
        surface = AppiumChatSurface.__new__(AppiumChatSurface)
        surface.ledger = self.ledger
        surface.allowlisted_chats = ()
        surface.allow_all_private_chats = allow_all
        surface.clock = lambda: self.now
        surface.full_scan_interval_seconds = 300
        surface.operator = SimpleNamespace(
            driver=driver,
            is_target_chat_open=lambda _name: False,
            is_at_main_page=lambda: True,
            is_contact_in_recent_chats=lambda _name: False,
            _search_and_open_chat=lambda name: self.searches.append(name),
        )
        if configured:
            surface._group_prefixes = PREFIXES
        surface._ensure_scan_state()
        surface._ensure_wechat_foreground = lambda: None
        surface._ensure_wechat_launcher_ui = lambda **_kwargs: None

        def return_to_chats():
            surface._chat_list_dirty = True

        surface._return_to_chats = return_to_chats

        def visual(chat_name, received_at, *, is_group, png=None, header_verified=False):
            self.reads.append((chat_name, is_group))
            return [
                IncomingMessage(
                    chat_name=chat_name,
                    sender="member",
                    message_type="video",
                    text="",
                    received_at=received_at,
                    fingerprint=f"ocr:{self.reads[-1][0]}:1",
                    is_group=is_group,
                    left=200,
                    top=500,
                    right=600,
                    bottom=900,
                )
            ]

        surface._visual_chat_messages = visual
        self.surface = surface
        monkeypatch.setattr(
            "wechat_bridge.reader.ocr_image_tsv",
            lambda *args, **kwargs: ("ocr", (0, 0, 1080, 2340), (1080, 2340)),
        )
        monkeypatch.setattr(
            "wechat_bridge.reader.parse_tesseract_tsv",
            lambda *args, **kwargs: _ocr_rows(self.titles),
        )
        monkeypatch.setattr(
            "wechat_bridge.visual_chat.ocr_chat_header",
            lambda *args, **kwargs: self.header,
        )
        monkeypatch.setattr("wechat_bridge.reader.time.sleep", lambda _seconds: None)


@pytest.mark.parametrize(
    ("observed", "prefix", "expected"),
    [
        (MISREAD, "Zacks", CANONICAL),
        ("Zack5小组", "Zacks", "Zacks小组"),
        ("Zacks小组", "Zack5", "Zack5小组"),
        ("0mega小组_2群", "Omega", "Omega小组_2群"),
        ("5quad小组", "Squad", "Squad小组"),
        ("1ions小组", "Lions", "Lions小组"),
        ("lions小组", "Iions", "Iions小组"),
        ("8irds小组", "Birds", "Birds小组"),
        ("6oals小组", "Goals", "Goals小组"),
        ("Omega小组", "0mega", "0mega小组"),
    ],
)
def test_generic_single_character_confusables(observed, prefix, expected):
    corrected = correct_chat_group_prefix(observed, (prefix,))
    assert corrected == expected
    assert matches_group_prefix(observed, (prefix,))
    assert chat_is_group(observed, group_prefixes=(prefix,))
    assert not is_dynamic_private_chat_candidate(observed, (), (prefix,))
    assert correct_chat_group_prefix(corrected, (prefix,)) == corrected


@pytest.mark.parametrize(
    "name",
    ["2群", "2026", "2027年群", "2", "Xacks网球群", "25cks网球群", "其他群Zacks"],
)
def test_unrelated_or_multiple_misreads_do_not_match(name):
    assert not matches_group_prefix(name, PREFIXES)
    assert correct_chat_group_prefix(name, PREFIXES) == name


def test_short_exact_and_ambiguous_prefixes_preserve_existing_behavior():
    assert not matches_group_prefix("2a小组", ("Za",))
    assert correct_chat_group_prefix("2a小组", ("Za",)) == "2a小组"
    assert not matches_group_prefix("z026小组", ("2026",))
    for name in ("Zacks网球群", "zacks网球群", "ZACKS网球群"):
        assert correct_chat_group_prefix(name, PREFIXES) == name
        assert matches_group_prefix(name, PREFIXES)
    assert correct_chat_group_prefix("lions小组", ("1ions", "Iions")) == "lions小组"
    assert correct_chat_group_prefix(MISREAD, ("Zacks",), (MISREAD,)) == MISREAD


@pytest.mark.parametrize("allow_all", [False, True])
def test_misread_group_is_discovered_and_periodically_scanned(tmp_path, monkeypatch, allow_all):
    h = _Surface(
        tmp_path,
        monkeypatch,
        [MISREAD, "Zacks网球场预定小助手_1群", "普通好友"],
        allow_all=allow_all,
    )
    s = h.surface
    s.note_tick_notifications([MISREAD])
    targets = s.target_chats((), PREFIXES)
    assert CANONICAL in targets
    assert MISREAD not in targets
    assert s._chat_list_rows[0].chat_name == CANONICAL
    assert "zacks网球场预定小助手_2群" in s._notified_chats

    h.ledger.record_chat_list_scan(
        CANONICAL,
        preview_digest=s._chat_list_rows[0].preview_digest,
        last_scanned_at=NOW - timedelta(seconds=3600),
    )
    messages = s.collect_chat(MISREAD, (), ("Zacks",), PREFIXES)
    assert h.reads == [(CANONICAL, True)]
    assert s._open_via == "direct_tap"
    assert len(h.taps) == 1
    assert h.searches == []

    reader = InboundReader(
        _settings(tmp_path, allowlisted_chats=(), allow_all_private_chats=allow_all), h.ledger
    )
    assert len(reader.persist_messages(messages)) == 1
    assert h.ledger.get_visual_snapshot(CANONICAL)
    assert not h.ledger.get_visual_snapshot(MISREAD)
    assert not h.ledger.get_chat_list_scan_state(MISREAD)
    state = h.ledger.get_chat_list_scan_state(CANONICAL)
    assert state is not None
    assert state["last_scanned_at"] == "2027-01-01T13:57:00Z"

    with h.ledger.connection() as database:
        database.execute("UPDATE inbound_events SET delivery_status = 'ignored'")

    h.titles = [CANONICAL]
    h.now = NOW + timedelta(seconds=100)
    assert s.target_chats((), PREFIXES).count(CANONICAL) == 1
    s.note_tick_notifications([])
    assert s.collect_chat(MISREAD, (), ("Zacks",), PREFIXES) == []
    assert len(h.taps) == 1

    h.titles = [MISREAD]
    h.now = NOW + timedelta(seconds=301)
    s.target_chats((), PREFIXES)
    assert s._chat_open_decision(CANONICAL) == (True, "full_scan_interval")
    s.collect_chat(CANONICAL, (), ("Zacks",), PREFIXES)
    assert len(h.taps) == 2


@pytest.mark.parametrize(
    ("requested", "row_title", "header"),
    [
        (CANONICAL, MISREAD, CANONICAL),
        (MISREAD, CANONICAL, MISREAD),
        (CANONICAL, MISREAD, MISREAD),
    ],
)
def test_direct_tap_finds_confusable_row(tmp_path, monkeypatch, requested, row_title, header):
    h = _Surface(tmp_path, monkeypatch, [], configured=True)
    s = h.surface
    other = ChatListRow(
        chat_name="Zacks网球场预定小助手_1群",
        left=0,
        top=280,
        right=1080,
        bottom=470,
        has_unread=False,
        preview_digest="a",
    )
    wanted = ChatListRow(
        chat_name=row_title,
        left=0,
        top=480,
        right=1080,
        bottom=670,
        has_unread=False,
        preview_digest="b",
    )
    s._chat_list_rows = [other, wanted]
    s._chat_list_scanned = True
    s._chat_list_readable = True
    s._chat_list_dirty = False
    h.header = header
    video = AppiumVideoSurface(chat=s)
    assert video.open_chat(requested)
    assert s._open_via == "direct_tap"
    assert h.taps == [wanted.tap_point(1080)]
    assert h.searches == []

    s._chat_list_rows = [other]
    assert s._visible_chat_row(requested) is None


@pytest.mark.parametrize(
    ("header", "requested"),
    [
        (CANONICAL, MISREAD),
        (MISREAD, CANONICAL),
        (CANONICAL + "(265)", MISREAD),
        ("5quad小组", "Squad小组"),
    ],
)
def test_header_accepts_single_confusable_prefix(header, requested):
    assert header_matches_chat_name(header, requested)


@pytest.mark.parametrize(
    ("header", "requested"),
    [
        ("Zacks网球场预定小助手_1群", CANONICAL),
        ("2acks网球场预定小助手_1群", CANONICAL),
        (MISREAD, "2027年群"),
        (CANONICAL, "2027年群"),
        ("2群", "Z群"),
        ("2026", "Z026"),
        ("2026年群", "Z026年群"),
        ("25cks网球场预定小助手_2群", "ZScks网球场预定小助手_2群"),
        ("Zacks网球场预定小助手_Z群", MISREAD),
        ("完全无关的聊天", CANONICAL),
    ],
)
def test_header_rejects_different_chats(header, requested):
    assert not header_matches_chat_name(header, requested)
    assert not header_matches_chat_name(requested, header)


def test_persisted_confusable_variant_uses_canonical_snapshot(tmp_path):
    settings = _settings(tmp_path, allow_all_private_chats=False)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(settings, ledger)
    item = IncomingMessage(
        chat_name=MISREAD,
        sender="member",
        message_type="video",
        text="",
        received_at="2027-01-01T13:57:00Z",
        fingerprint="ocr:test:1",
        left=200,
        top=500,
        right=600,
        bottom=900,
    )
    assert len(reader.persist_messages([item])) == 1
    assert ledger.get_visual_snapshot(CANONICAL)
    assert not ledger.get_visual_snapshot(MISREAD)
