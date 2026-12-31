from __future__ import annotations

import shlex
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from tests.wechat_bridge_video_send_test import (
    CHAT_GRAY,
    HALF_SHEET_HEADER_BOTTOM,
    HALF_SHEET_HEIGHT,
    HALF_SHEET_TILE_SIZE,
    HALF_SHEET_WIDTH,
    WECHAT_GREEN,
    _half_sheet_header_tsv,
    _half_sheet_script,
    _png_bytes,
    _surface,
    _tsv,
    _word,
)
from wechat_bridge.adb import media_scan, push, wait_for_mediastore_video
from wechat_bridge.video_send import (
    POST_SCAN_SETTLE_SECONDS,
    NativeVideoSender,
    VideoSendError,
    _gallery_candidate_tiles,
    _ocr_tile_duration_badge_fallback,
    extract_duration_seconds,
    parse_duration_seconds,
)


def test_extract_duration_seconds_handles_icon_noise_ocr_confusions_and_hours():
    assert parse_duration_seconds("01:01") == 61
    assert parse_duration_seconds("1:01") == 61
    assert parse_duration_seconds("1:02:03") == 3723
    assert parse_duration_seconds("01:75") is None
    assert extract_duration_seconds("01:01") == 61
    assert extract_duration_seconds("🎥 01:01") == 61
    assert extract_duration_seconds("o01:01.") == 61
    assert extract_duration_seconds("O1:01") == 61
    assert extract_duration_seconds("0l:01") == 61
    assert extract_duration_seconds("01:02:03") == 3723
    assert extract_duration_seconds("01:75") is None
    assert extract_duration_seconds("no duration here") is None


def test_tile_duration_badge_fallback_recovers_white_text_when_tsv_empty():
    image = Image.new("RGB", (1080, 2340), (18, 18, 24))
    draw = ImageDraw.Draw(image)
    tile = {"left": 5, "top": 762, "right": 270, "bottom": 1027}
    # Simulate white video duration text on a dark concert thumbnail
    draw.rectangle((45, 980, 125, 1005), fill=(250, 250, 250))

    seen_commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        seen_commands.append(list(command))
        assert kwargs.get("input")
        return SimpleNamespace(returncode=0, stdout=b"01:01\n", stderr=b"")

    observed = _ocr_tile_duration_badge_fallback(image, tile, runner=fake_runner)
    assert observed == 61
    assert seen_commands
    assert "--psm" in seen_commands[0]
    assert "tessedit_char_whitelist=0123456789:" in seen_commands[0]


def test_gallery_scans_row1_col2_when_tile1_is_unmatched_or_image(monkeypatch):
    script = _half_sheet_script()
    candidates = dict(
        _gallery_candidate_tiles(HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT, HALF_SHEET_HEADER_BOTTOM)
    )
    col2 = candidates["row1-col2"]
    col2_checkbox = (
        col2["left"] + int((col2["right"] - col2["left"]) * 0.80),
        col2["top"] + int((col2["bottom"] - col2["top"]) * 0.20),
    )

    def screenshot_png() -> bytes:
        image = Image.new("RGB", (HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT), CHAT_GRAY)
        draw = ImageDraw.Draw(image)
        if script.video_selected:
            draw.ellipse(
                (
                    col2_checkbox[0] - 18,
                    col2_checkbox[1] - 18,
                    col2_checkbox[0] + 18,
                    col2_checkbox[1] + 18,
                ),
                fill=WECHAT_GREEN,
            )
        return _png_bytes(image)

    def on_tap(x: int, y: int) -> None:
        if col2["left"] <= x <= col2["right"] and col2["top"] <= y <= col2["bottom"]:
            script.video_selected = True

    script.screenshot_png = screenshot_png  # type: ignore[attr-defined]
    script.on_tap = on_tap  # type: ignore[method-assign]

    def fake_ocr(_png, crop_chat_viewport=False, crop_bounds=None, **_kwargs):
        if (
            crop_bounds is not None
            and crop_bounds[0] >= col2["left"] - 5
            and crop_bounds[0] < col2["right"]
        ):
            return (
                _tsv(_word("01:01", left=8, top=8, width=60, height=24)),
                crop_bounds,
                (1080, 2340),
            )
        if crop_bounds is not None and crop_bounds[1] >= col2["bottom"] - 80:
            # Tile 1 has no readable duration (e.g. photo or failed raw OCR)
            return _tsv(), crop_bounds, (1080, 2340)
        return _half_sheet_header_tsv(), (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", fake_ocr)
    monkeypatch.setattr(
        "wechat_bridge.video_send._ocr_tile_duration_badge_fallback",
        lambda *_args, **_kwargs: None,
    )
    surface = _surface(script)
    surface.expected_duration_seconds = 61
    assert (
        surface._select_newest_gallery_video(script.driver, HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT)
        is True
    )
    assert script.video_selected is True
    assert col2_checkbox in script.driver.taps


def test_gallery_scans_row2_when_row1_has_other_videos(monkeypatch):
    script = _half_sheet_script()
    candidates = dict(
        _gallery_candidate_tiles(HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT, HALF_SHEET_HEADER_BOTTOM)
    )
    row2_col1 = candidates["row2-col1"]
    row2_checkbox = (
        row2_col1["left"] + int((row2_col1["right"] - row2_col1["left"]) * 0.80),
        row2_col1["top"] + int((row2_col1["bottom"] - row2_col1["top"]) * 0.20),
    )

    def screenshot_png() -> bytes:
        image = Image.new("RGB", (HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT), CHAT_GRAY)
        draw = ImageDraw.Draw(image)
        if script.video_selected:
            draw.ellipse(
                (
                    row2_checkbox[0] - 18,
                    row2_checkbox[1] - 18,
                    row2_checkbox[0] + 18,
                    row2_checkbox[1] + 18,
                ),
                fill=WECHAT_GREEN,
            )
        return _png_bytes(image)

    def on_tap(x: int, y: int) -> None:
        if (
            row2_col1["left"] <= x <= row2_col1["right"]
            and row2_col1["top"] <= y <= row2_col1["bottom"]
        ):
            script.video_selected = True

    script.screenshot_png = screenshot_png  # type: ignore[attr-defined]
    script.on_tap = on_tap  # type: ignore[method-assign]

    def fake_ocr(_png, crop_chat_viewport=False, crop_bounds=None, **_kwargs):
        if (
            crop_bounds is not None
            and crop_bounds[1] >= row2_col1["top"]
            and crop_bounds[0] < row2_col1["right"]
        ):
            # 01:00 is within ±1s tolerance of 61s
            return (
                _tsv(_word("01:00", left=8, top=8, width=60, height=24)),
                crop_bounds,
                (1080, 2340),
            )
        if crop_bounds is not None and crop_bounds[1] >= 900:
            return (
                _tsv(_word("07:32", left=8, top=8, width=60, height=24)),
                crop_bounds,
                (1080, 2340),
            )
        return _half_sheet_header_tsv(), (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", fake_ocr)
    monkeypatch.setattr(
        "wechat_bridge.video_send._ocr_tile_duration_badge_fallback",
        lambda *_args, **_kwargs: None,
    )
    surface = _surface(script)
    surface.expected_duration_seconds = 61
    assert (
        surface._select_newest_gallery_video(script.driver, HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT)
        is True
    )
    assert script.video_selected is True
    assert row2_checkbox in script.driver.taps


def test_gallery_genuine_mismatch_across_all_tiles_still_backs_out_safely(monkeypatch):
    script = _half_sheet_script()

    def fake_ocr(_png, crop_chat_viewport=False, crop_bounds=None, **_kwargs):
        if crop_bounds is not None and crop_bounds[1] >= 900:
            return (
                _tsv(_word("07:32", left=8, top=8, width=60, height=24)),
                crop_bounds,
                (1080, 2340),
            )
        return _half_sheet_header_tsv(), (0, 0, 1080, 2340), (1080, 2340)

    monkeypatch.setattr("wechat_bridge.video_send.ocr_image_tsv", fake_ocr)
    surface = _surface(script)
    surface.expected_duration_seconds = 61
    with pytest.raises(VideoSendError, match="gallery_video_mismatch") as caught:
        surface._select_newest_gallery_video(script.driver, HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT)
    assert caught.value.retryable is True
    assert script.driver.backs >= 1
    assert script.driver.taps == []
    assert script.video_selected is False


def test_checkbox_verification_rejects_other_column_green_when_col2_selected():
    candidates = dict(
        _gallery_candidate_tiles(HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT, HALF_SHEET_HEADER_BOTTOM)
    )
    col1 = candidates["row1-col1"]
    col2 = candidates["row1-col2"]
    col1_cb = (
        col1["left"] + int(HALF_SHEET_TILE_SIZE * 0.80),
        col1["top"] + int(HALF_SHEET_TILE_SIZE * 0.20),
    )
    col2_cb = (
        col2["left"] + int(HALF_SHEET_TILE_SIZE * 0.80),
        col2["top"] + int(HALF_SHEET_TILE_SIZE * 0.20),
    )
    image = Image.new("RGB", (HALF_SHEET_WIDTH, HALF_SHEET_HEIGHT), CHAT_GRAY)
    draw = ImageDraw.Draw(image)
    draw.ellipse(
        (col2_cb[0] - 18, col2_cb[1] - 18, col2_cb[0] + 18, col2_cb[1] + 18), fill=WECHAT_GREEN
    )
    surface = _surface(_half_sheet_script())
    assert surface._tile1_checkbox_verified(_png_bytes(image), HALF_SHEET_WIDTH, col2) is True
    # Adding a second green checkbox on col1 must abort verification
    draw.ellipse(
        (col1_cb[0] - 18, col1_cb[1] - 18, col1_cb[0] + 18, col1_cb[1] + 18), fill=WECHAT_GREEN
    )
    assert surface._tile1_checkbox_verified(_png_bytes(image), HALF_SHEET_WIDTH, col2) is False


def test_adb_push_touches_remote_file_after_push(tmp_path):
    local = tmp_path / "clip.mp4"
    local.write_bytes(b"video-bytes")
    calls: list[tuple[str, ...]] = []

    def fake_run(device_name, *arguments, timeout=12, text=True):
        calls.append(arguments)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch("wechat_bridge.adb.run_adb", side_effect=fake_run):
        remote = push("phone", local, "/sdcard/DCIM/WeChatBridge/abc.mp4")

    assert remote == "/sdcard/DCIM/WeChatBridge/abc.mp4"
    assert calls[0][0] == "push"
    assert calls[1] == ("shell", "touch", "/sdcard/DCIM/WeChatBridge/abc.mp4")


def test_media_scan_prefers_canonical_storage_path_and_skips_null_result():
    calls: list[tuple[str, ...]] = []

    def fake_run(device_name, *arguments, timeout=12, text=True):
        calls.append(arguments)
        if (
            "scan_file" in arguments
            and "/storage/emulated/0/" in arguments[-1]
            and not arguments[-1].startswith("file://")
        ):
            return SimpleNamespace(returncode=0, stdout="Result: Bundle[{value=null}]", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout="Result: Bundle[{value=content://media/external/video/media/99}]",
            stderr="",
        )

    with patch("wechat_bridge.adb.run_adb", side_effect=fake_run):
        media_scan("phone", "/sdcard/DCIM/WeChatBridge/abc.mp4")

    scan_args = [c[-1] for c in calls if "scan_file" in c]
    assert scan_args[0] == "/storage/emulated/0/DCIM/WeChatBridge/abc.mp4"
    assert len(scan_args) == 2
    assert scan_args[1] == "/sdcard/DCIM/WeChatBridge/abc.mp4"


def test_wait_for_mediastore_video_polls_until_row_present():
    responses = [
        SimpleNamespace(returncode=0, stdout="No result found.\n", stderr=""),
        SimpleNamespace(
            returncode=0,
            stdout="Row: 0 _id=99, duration=61070, date_modified=1798731450\n",
            stderr="",
        ),
    ]
    sleeps: list[float] = []

    with patch("wechat_bridge.adb.run_adb", side_effect=responses):
        indexed = wait_for_mediastore_video(
            "phone",
            "/sdcard/DCIM/WeChatBridge/0123456789abcdef0123456789abcdef.mp4",
            timeout_seconds=3.0,
            poll_interval=0.25,
            sleeper=sleeps.append,
        )

    assert indexed is True
    assert sleeps == [0.25]
    # Unsafe filename is rejected without calling adb
    assert wait_for_mediastore_video("phone", "/sdcard/DCIM/bad'name.mp4") is False


@pytest.mark.parametrize(
    "filename",
    [
        "clip.mp4",
        "0123456789abcdef0123456789abcdef.mp4",
    ],
)
def test_wait_for_mediastore_video_shell_quotes_content_query(filename):
    captured: list[tuple[str, ...]] = []

    def fake_run(device_name, *arguments, timeout=12, text=True):
        captured.append(arguments)
        return SimpleNamespace(
            returncode=0,
            stdout="Row: 0 _id=99, duration=61070, date_modified=1798731450\n",
            stderr="",
        )

    with patch("wechat_bridge.adb.run_adb", side_effect=fake_run):
        indexed = wait_for_mediastore_video("phone", f"/sdcard/DCIM/{filename}")

    assert indexed is True
    assert captured
    arguments = captured[0]
    assert arguments[0] == "shell"
    assert len(arguments) == 2
    tokens = shlex.split(arguments[1])
    assert tokens[0:2] == ["content", "query"]
    where_index = tokens.index("--where")
    assert tokens[where_index + 1] == f"_display_name='{filename}'"
    # Unsafe names, including spaces, never reach adb.
    assert wait_for_mediastore_video("phone", "/sdcard/DCIM/my clip.mp4") is False


def test_native_sender_invokes_mediastore_waiter_before_settle(tmp_path):
    local = tmp_path / "clip.mp4"
    local.write_bytes(b"video")
    events: list[str] = []

    class Surface:
        def open_chat(self, chat_name: str) -> bool:
            events.append("open_chat")
            return True

        def send_album_video(self, expected_duration_seconds=None) -> None:
            events.append("send_album_video")

        def close(self) -> None:
            return None

    sender = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=Surface,
        pusher=lambda device, path, remote: events.append("push") or remote,
        scanner=lambda device, remote: events.append("scan"),
        mediastore_waiter=lambda device, remote: events.append("wait_mediastore") or True,
        remover=lambda device, remote: events.append("remove"),
        mkdir=lambda device, remote: None,
        sleeper=lambda delay: events.append(f"sleep:{delay}"),
    )
    sender.send(receiver="Tt", local_path=local)
    assert (
        events.index("scan")
        < events.index("wait_mediastore")
        < events.index(f"sleep:{POST_SCAN_SETTLE_SECONDS}")
        < events.index("open_chat")
    )
