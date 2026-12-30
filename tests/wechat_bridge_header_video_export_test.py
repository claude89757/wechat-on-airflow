"""Chat-header verification, video geometry, and export-first sweep priority."""

from __future__ import annotations

import io
import logging
import subprocess
from pathlib import Path

from PIL import Image

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.reader import AppiumChatSurface, InboundReader, verified_visual_messages
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import (
    CHAT_HEADER_VIEWPORT,
    CHAT_TEXT_OCR_X,
    HEADER_OCR_FALLBACK_PSM,
    HEADER_OCR_FALLBACK_SCALE,
    HEADER_OCR_PSM,
    MediaRegion,
    chat_header_bounds,
    chat_text_ocr_bounds,
    chat_viewport_bounds,
    cluster_ocr_bubbles,
    detect_left_media_regions,
    header_matches_chat_name,
    is_garbled_ocr_text,
    is_plausible_inbound_video_bounds,
    latest_inbound_video_bubble,
    media_regions_from_png,
    parse_visual_chat_bubbles,
    verify_chat_header,
)

TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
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
    values.update(overrides)
    return BridgeSettings(**values)


def _png(
    width: int = 1080, height: int = 2340, color: tuple[int, int, int] = (237, 237, 237)
) -> bytes:
    image = Image.new("RGB", (width, height), color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _tsv_line(
    text: str,
    *,
    left: int,
    top: int,
    width: int,
    height: int,
    line_num: int,
    block_num: int = 1,
) -> str:
    return f"5\t1\t{block_num}\t1\t{line_num}\t1\t{left}\t{top}\t{width}\t{height}\t92\t{text}"


def _chat_tsv(*rows: str) -> str:
    return "\n".join((TSV_HEADER, *rows)) + "\n"


class _EmptyNotifications:
    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return []

    def save_latest_video(self, chat_name):
        raise AssertionError("notification surface cannot export video")

    def close(self):
        return None


class _RecordingSurface:
    def __init__(self, clock: dict[str, float]):
        self.clock = clock
        self.calls: list[str] = []

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        self.calls.append("collect")
        self.clock["t"] += 23.0
        return []

    def save_latest_video(self, chat_name):
        self.calls.append(f"save:{chat_name}")
        self.clock["t"] += 4.0

    def close(self):
        self.calls.append("close")


def test_header_matches_private_and_group_titles():
    assert header_matches_chat_name("Tt", "Tt")
    assert header_matches_chat_name("T t", "Tt")
    assert header_matches_chat_name("Zacks测试群(3)", "Zacks测试群")
    assert header_matches_chat_name("Zacks测试群（3）", "Zacks测试群")
    assert not header_matches_chat_name("订场列表", "Tt")
    assert not header_matches_chat_name("查找场馆列表", "Tt")
    assert not header_matches_chat_name("", "Tt")


def test_chat_header_bounds_exclude_status_bar_and_chat_area():
    assert CHAT_HEADER_VIEWPORT == (0.20, 0.045, 0.80, 0.095)
    left, top, right, bottom = chat_header_bounds(1080, 2340)
    assert (left, top, right, bottom) == (216, 105, 864, 222)
    assert top >= 100
    assert bottom <= 230
    assert left <= 514
    assert right >= 555
    assert top <= 148
    assert bottom >= 183


def test_chat_viewport_covers_bottom_most_message():
    _left, top, _right, bottom = chat_viewport_bounds(1080, 2340)
    assert top <= 2076
    assert bottom >= 2140
    assert bottom >= 2150
    assert bottom < 2180


def _header_ocr_runner(texts_by_psm: dict[str, str], calls: list[tuple[str, tuple[int, int]]]):
    def fake_run(command, **kwargs):
        psm = command[command.index("--psm") + 1]
        with Image.open(command[1]) as image:
            size = image.size
        calls.append((psm, size))
        text = texts_by_psm[psm]
        tsv = _chat_tsv(_tsv_line(text, left=10, top=10, width=40, height=20, line_num=1))
        return subprocess.CompletedProcess(command, 0, tsv, "")

    return fake_run


def test_verify_chat_header_falls_back_to_upscaled_psm11_when_psm7_misses():
    png = _png()
    calls: list[tuple[str, tuple[int, int]]] = []
    matched, observed = verify_chat_header(
        png,
        "Tt",
        runner=_header_ocr_runner(
            {HEADER_OCR_PSM: ":7.BER o:FL BU.", HEADER_OCR_FALLBACK_PSM: "Tt"},
            calls,
        ),
    )
    left, top, right, bottom = chat_header_bounds(1080, 2340)
    crop_size = (right - left, bottom - top)
    scaled_size = (
        round(crop_size[0] * HEADER_OCR_FALLBACK_SCALE),
        round(crop_size[1] * HEADER_OCR_FALLBACK_SCALE),
    )
    assert matched
    assert observed == "Tt"
    assert calls == [(HEADER_OCR_PSM, crop_size), (HEADER_OCR_FALLBACK_PSM, scaled_size)]


def test_verify_chat_header_keeps_psm7_when_it_matches():
    png = _png()
    calls: list[tuple[str, tuple[int, int]]] = []
    matched, observed = verify_chat_header(
        png,
        "Tt",
        runner=_header_ocr_runner({HEADER_OCR_PSM: "Tt"}, calls),
    )
    left, top, right, bottom = chat_header_bounds(1080, 2340)
    assert matched
    assert observed == "Tt"
    assert calls == [(HEADER_OCR_PSM, (right - left, bottom - top))]


def test_unrelated_header_returns_no_messages_and_logs_warning(caplog):
    png = _png()
    tsv = _chat_tsv(
        _tsv_line("订场列表", left=180, top=400, width=220, height=36, line_num=1),
        _tsv_line("查找场馆列表", left=180, top=460, width=260, height=36, line_num=2, block_num=2),
    )
    with caplog.at_level(logging.WARNING, logger="wechat_bridge.reader"):
        messages = verified_visual_messages(
            png,
            chat_name="Tt",
            received_at="1",
            is_group=False,
            header_text="订场列表 x+— 查找场馆列表",
            tsv=tsv,
            media_regions=[],
        )
    assert messages == []
    assert "chat header mismatch" in caplog.text
    assert "订场列表" in caplog.text


def test_verified_header_keeps_short_chinese_and_english_messages():
    png = _png()
    tsv = _chat_tsv(
        _tsv_line(
            "这个视频换背景音乐",
            left=180,
            top=420,
            width=280,
            height=36,
            line_num=1,
        ),
        _tsv_line("换BGM", left=180, top=560, width=120, height=36, line_num=2, block_num=2),
    )
    messages = verified_visual_messages(
        png,
        chat_name="Tt",
        received_at="1",
        is_group=False,
        header_text="Tt",
        tsv=tsv,
        media_regions=[],
    )
    assert [(item.message_type, item.text) for item in messages] == [
        ("text", "这个视频换背景音乐"),
        ("text", "换BGM"),
    ]
    group_tsv = _chat_tsv(
        _tsv_line(
            "这个视频换背景音乐",
            left=340,
            top=420,
            width=280,
            height=36,
            line_num=1,
        ),
        _tsv_line("换BGM", left=340, top=560, width=120, height=36, line_num=2, block_num=2),
    )
    group_messages = verified_visual_messages(
        png,
        chat_name="Zacks测试群",
        received_at="1",
        is_group=True,
        header_text="Zacks测试群(3)",
        tsv=group_tsv,
        media_regions=[],
    )
    assert [item.text for item in group_messages] == ["这个视频换背景音乐", "换BGM"]


def test_garbled_ocr_noise_is_dropped_without_losing_valid_short_text():
    assert is_garbled_ocr_text("二 =ew rr bone a a es攻 -=a y")
    assert is_garbled_ocr_text("订场列表 x+— 查找场馆列表")
    assert is_garbled_ocr_text("a Le ce ea |°")
    assert is_garbled_ocr_text("下 Zs+6 bS|")
    assert is_garbled_ocr_text("a ——EE")
    assert is_garbled_ocr_text(">‘")
    assert not is_garbled_ocr_text("这个视频换背景音乐")
    assert not is_garbled_ocr_text("换BGM")
    assert not is_garbled_ocr_text("1")
    assert not is_garbled_ocr_text("2")
    assert not is_garbled_ocr_text("ok")
    assert not is_garbled_ocr_text("yes")
    assert not is_garbled_ocr_text("BGM")
    assert not is_garbled_ocr_text("@Zacks 剪一下")
    png = _png()
    tsv = _chat_tsv(
        _tsv_line(
            "二 =ew rr bone a a es攻 -=a y",
            left=180,
            top=420,
            width=420,
            height=36,
            line_num=1,
        ),
        _tsv_line("换BGM", left=180, top=560, width=120, height=36, line_num=2, block_num=2),
    )
    messages = verified_visual_messages(
        png,
        chat_name="Tt",
        received_at="1",
        is_group=False,
        header_text="Tt",
        tsv=tsv,
        media_regions=[],
    )
    assert [item.text for item in messages] == ["换BGM"]


def test_avatar_columns_are_excluded_from_chat_text_ocr():
    width, height = 1080, 2340
    assert CHAT_TEXT_OCR_X == (0.145, 0.855)
    text_bounds = chat_text_ocr_bounds(width, height)
    viewport = chat_viewport_bounds(width, height)
    assert text_bounds[0] == round(width * 0.145)
    assert text_bounds[2] == round(width * 0.855)
    assert text_bounds[1] == viewport[1]
    assert text_bounds[3] == viewport[3]
    assert text_bounds[0] > round(width * 0.14)

    image = Image.new("RGB", (width, height), (237, 237, 237))
    for y in range(1478, 2018):
        for x in range(172, 472):
            image.putpixel((x, y), (36 + (x % 20), 48, 62 + (y % 25)))
    for y in range(1718, 1778):
        for x in range(292, 352):
            image.putpixel((x, y), (245, 245, 245))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    png = buffer.getvalue()

    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        with Image.open(command[1]) as cropped:
            captured["size"] = cropped.size
        # Crop-relative coords: avatar noise is outside the crop; bubble text starts near x=180.
        tsv = _chat_tsv(
            _tsv_line(
                "这个视频换背景音乐",
                left=180 - text_bounds[0],
                top=420 - text_bounds[1],
                width=280,
                height=36,
                line_num=1,
            )
        )
        return subprocess.CompletedProcess(command, 0, tsv, "")

    bubbles, size = parse_visual_chat_bubbles(png, runner=fake_run)
    assert size == (width, height)
    assert captured["size"] == (text_bounds[2] - text_bounds[0], text_bounds[3] - text_bounds[1])
    text_bubbles = [item for item in bubbles if item.message_type == "text"]
    assert [item.text for item in text_bubbles] == ["这个视频换背景音乐"]
    assert text_bubbles[0].left == 180
    assert text_bubbles[0].side == "left"
    assert text_bubbles[0].left >= text_bounds[0]

    regions = media_regions_from_png(png)
    assert regions
    region = regions[0]
    assert region.left >= 172 - 8
    assert region.left <= 180
    assert region.right >= 460
    assert region.top >= 1470
    assert region.bottom <= 2030
    video = latest_inbound_video_bubble(bubbles, screen_width=width)
    assert video is not None
    assert video.message_type == "video"
    assert video.left >= width * 0.145


def test_avatar_icon_is_not_classified_as_inbound_video():
    width, height = 1080, 900
    background = (237, 237, 237)
    pixels = [background] * (width * height)
    for y in range(477, 585):
        for x in range(32, 140):
            pixels[y * width + x] = (40, 70, 90)
    regions = detect_left_media_regions(
        pixels,
        width=width,
        height=height,
        viewport=(0, 80, 1080, 820),
    )
    assert regions == []
    assert not is_plausible_inbound_video_bounds(
        32, 477, 140, 585, screen_width=1080, require_min_size=True
    )
    bubbles = cluster_ocr_bubbles(
        [],
        screen_width=1080,
        media_regions=[MediaRegion(left=32, top=477, right=140, bottom=585)],
    )
    assert bubbles == []
    assert latest_inbound_video_bubble(bubbles, screen_width=1080) is None


def test_real_inbound_video_bubble_is_accepted():
    width, height = 1080, 900
    background = (237, 237, 237)
    pixels = [background] * (width * height)
    for y in range(220, 500):
        for x in range(180, 500):
            pixels[y * width + x] = (36 + (x % 20), 48, 62 + (y % 25))
    for y in range(330, 390):
        for x in range(310, 370):
            pixels[y * width + x] = (245, 245, 245)
    regions = detect_left_media_regions(
        pixels,
        width=width,
        height=height,
        viewport=(0, 80, 1080, 820),
    )
    assert regions
    region = regions[0]
    assert region.left >= 1080 * 0.14
    assert region.right - region.left >= 170
    assert region.bottom - region.top >= 170
    tsv = _chat_tsv(_tsv_line("0:32", left=210, top=250, width=54, height=24, line_num=1))
    bubbles, size = parse_visual_chat_bubbles(_png(width, height), tsv=tsv, media_regions=regions)
    assert size == (width, height)
    video = latest_inbound_video_bubble(bubbles, screen_width=width)
    assert video is not None
    assert video.message_type == "video"
    assert video.left >= 1080 * 0.14


def test_open_chat_reuses_sender_navigation_and_header_check():
    png = _png()
    calls: list[str] = []

    class FakeDriver:
        current_package = "com.tencent.mm"

        def get_screenshot_as_png(self):
            return png

        def activate_app(self, _package):
            calls.append("activate")

    class FakeOperator:
        def __init__(self):
            self.driver = FakeDriver()
            self.target_open = False
            self.recent_opened = False

        def is_target_chat_open(self, chat_name):
            calls.append(f"already:{chat_name}")
            return self.target_open

        def is_at_main_page(self):
            calls.append("main")
            return False

        def return_to_chats(self):
            calls.append("return")

        def is_contact_in_recent_chats(self, chat_name):
            calls.append(f"recent:{chat_name}")
            return self.recent_opened

        def _search_and_open_chat(self, chat_name):
            calls.append(f"search:{chat_name}")
            self.recent_opened = True

    surface = AppiumChatSurface.__new__(AppiumChatSurface)
    surface.operator = FakeOperator()
    surface.device_name = "phone"

    observed = {"header": "订场列表"}

    def fake_verify(png_bytes, chat_name, header_text=None, runner=None):
        header = observed["header"]
        return header_matches_chat_name(header, chat_name), header

    import wechat_bridge.reader as reader_module

    original = reader_module.verify_chat_header
    reader_module.verify_chat_header = fake_verify  # type: ignore[method-assign]
    try:
        assert surface.open_chat("Tt") is False
        assert "return" in calls
        assert "recent:Tt" in calls
        assert "search:Tt" in calls
        observed["header"] = "Tt"
        surface.operator.recent_opened = True
        calls.clear()
        assert surface.open_chat("Tt") is True
        assert "recent:Tt" in calls
    finally:
        reader_module.verify_chat_header = original


def _record_pending_export(ledger: BridgeLedger) -> str:
    event_id = "pending-video-1"
    outcome, _row = ledger.record_inbound(
        {
            "event_id": event_id,
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "1710000000000",
            "delivery_status": "pending_export",
            "fingerprint": "video-pending-1",
        }
    )
    assert outcome == "inserted"
    return event_id


def test_pending_video_export_runs_before_chat_scan(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    ledger = BridgeLedger(settings.ledger_path)
    event_id = _record_pending_export(ledger)
    clock = {"t": 100.0}
    surface = _RecordingSurface(clock)
    monkeypatch.setattr("wechat_bridge.reader.time.monotonic", lambda: clock["t"])

    def fake_export(**kwargs):
        kwargs["save_video"]()
        path = settings.media_dir / f"{kwargs['event_id']}.mp4"
        path.write_bytes(b"video")
        return path

    monkeypatch.setattr("wechat_bridge.reader.export_video", fake_export)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_EmptyNotifications(),
        chat_surface_factory=lambda: surface,
    )
    reader.sweep(deadline=120.0)
    assert surface.calls[0] == "save:Tt"
    assert "collect" in surface.calls
    assert surface.calls.index("save:Tt") < surface.calls.index("collect")
    stored = ledger.get_inbound(event_id)
    assert stored is not None
    assert stored["delivery_status"] == "pending_webhook"


def test_export_deferral_is_logged_when_lock_budget_is_exhausted(tmp_path, monkeypatch, caplog):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    _record_pending_export(ledger)
    clock = {"t": 50.0}
    surface = _RecordingSurface(clock)
    monkeypatch.setattr("wechat_bridge.reader.time.monotonic", lambda: clock["t"])
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_EmptyNotifications(),
        chat_surface_factory=lambda: surface,
    )
    with caplog.at_level(logging.INFO, logger="wechat_bridge.reader"):
        reader.sweep(deadline=40.0)
    assert surface.calls == []
    assert "video export deferred due to lock budget" in caplog.text
