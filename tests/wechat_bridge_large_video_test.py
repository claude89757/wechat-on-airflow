"""Tests for large-video text-first auto-pairing, downloading progress-ring handling, and relaxed export timeout."""

from __future__ import annotations

import io
import math
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from wechat_bridge.ledger import (
    BridgeLedger,
    event_payload,
    is_backfill_instruction_text,
)
from wechat_bridge.reader import (
    MAX_VIDEO_EXPORT_TIMEOUT_SECONDS,
    AppiumChatSurface,
    InboundReader,
    IncomingMessage,
    resolve_video_export_timeout_seconds,
)
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import (
    VideoDownloadingError,
    media_regions_from_png,
    parse_visual_chat_bubbles,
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
        video_export_timeout_seconds=25.0,
        webhook_max_attempts=3,
        drive_max_attempts=3,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
    )
    values.update(overrides)
    return BridgeSettings(**values)


class _FakeSurface:
    def __init__(self, messages: list[IncomingMessage]) -> None:
        self.messages = list(messages)
        self.saved: list[dict] = []

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        del allowlisted_chats, self_display_names, group_prefixes
        return list(self.messages)

    def save_latest_video(self, chat_name: str) -> None:
        self.saved.append({"chat_name": chat_name})

    def save_target_video(self, chat_name: str, **kwargs) -> None:
        self.saved.append({"chat_name": chat_name, **kwargs})

    def close(self) -> None:
        return None


def _make_chat_media_png(
    *,
    fill: tuple[int, int, int] = (24, 34, 52),
    overlay: str = "none",
    progress_degrees: float = 120.0,
) -> bytes:
    """Render a synthetic 1080x2340 WeChat chat screenshot with one left-side media card."""
    width, height = 1080, 2340
    image = Image.new("RGB", (width, height), (237, 237, 237))
    draw = ImageDraw.Draw(image)
    left, top, right, bottom = 156, 700, 480, 1220
    draw.rectangle((left, top, right, bottom), fill=fill)
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    min_dim = min(right - left, bottom - top)

    if overlay == "downloading":
        ring_r = int(min_dim * 0.16)
        bbox = (cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r)
        # Translucent circular track + bright progress arc.
        draw.ellipse(bbox, outline=(165, 165, 165), width=4)
        draw.arc(bbox, start=-90, end=-90 + progress_degrees, fill=(245, 245, 245), width=5)
        # Centered pause icon (||): two vertical white bars with dark center gap.
        bar_h = int(min_dim * 0.085)
        bar_w = 6
        gap = 7
        draw.rectangle(
            (cx - gap - bar_w, cy - bar_h, cx - gap, cy + bar_h),
            fill=(245, 245, 245),
        )
        draw.rectangle(
            (cx + gap, cy - bar_h, cx + gap + bar_w, cy + bar_h),
            fill=(245, 245, 245),
        )
    elif overlay == "play":
        ring_r = int(min_dim * 0.16)
        bbox = (cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r)
        draw.ellipse(bbox, outline=(245, 245, 245), width=4)
        tri_r = int(min_dim * 0.075)
        draw.polygon(
            [
                (cx - tri_r // 2, cy - tri_r),
                (cx - tri_r // 2, cy + tri_r),
                (cx + tri_r, cy),
            ],
            fill=(245, 245, 245),
        )
    elif overlay == "vertical_stripes":
        # Tall vertical white stripes on a photo must NOT be mistaken for || pause bars.
        draw.rectangle((cx - 12, top + 20, cx - 7, bottom - 20), fill=(245, 245, 245))
        draw.rectangle((cx + 7, top + 20, cx + 12, bottom - 20), fill=(245, 245, 245))

    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def test_text_first_large_video_later_backfills_delivered_instruction(tmp_path: Path) -> None:
    settings = _settings(tmp_path, pre_video_text_backfill_window_seconds=360)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_FakeSurface(
            [
                IncomingMessage(
                    chat_name="Tt",
                    sender="Tt",
                    message_type="text",
                    text="这个什么歌",
                    received_at="2026-12-31T13:00:00Z",
                    fingerprint="txt-song-1",
                )
            ]
        ),
        quota=None,
    )
    text_ids = reader.sweep(deadline=10**9)
    # Simulate runtime already delivering the text before the large video finishes uploading.
    ledger.update_inbound(text_ids[0], delivery_status="delivered", last_error="companion_replied")

    reader.notification_surface = _FakeSurface(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="video",
                text="7:32",
                received_at="2026-12-31T13:03:30Z",
                fingerprint="vid-large-1",
                duration_seconds=452,
            )
        ]
    )
    video_ids = reader.sweep(deadline=10**9)

    text_row = ledger.get_inbound(text_ids[0])
    video_row = ledger.get_inbound(video_ids[0])
    assert text_row is not None and video_row is not None
    assert video_row["paired_text"] == "这个什么歌"
    assert video_row["paired_event_id"] == text_ids[0]
    assert text_row["delivery_status"] == "delivered"
    assert text_row["paired_event_id"] == video_ids[0]

    lease = ledger.get_task_lease_by_event(video_ids[0])
    assert lease is not None
    assert lease["state"] == "processing"

    payload = event_payload(video_row)
    assert payload["paired_text"] == "这个什么歌"


def test_text_first_backfill_group_mention_pairs_delayed_video(tmp_path: Path) -> None:
    settings = _settings(tmp_path, pre_video_text_backfill_window_seconds=360)
    ledger = BridgeLedger(settings.ledger_path)
    t0 = datetime(2026, 12, 31, 13, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=210)
    current_time = [t0]
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_FakeSurface(
            [
                IncomingMessage(
                    chat_name="Zacks测试群",
                    sender="Alice",
                    message_type="text",
                    text="@Zacks 帮我剪成动漫风",
                    received_at=t0.isoformat().replace("+00:00", "Z"),
                    fingerprint="grp-txt-1",
                    is_group=True,
                )
            ]
        ),
        quota=None,
        clock=lambda: current_time[0],
    )
    text_ids = reader.sweep(deadline=10**9)
    ledger.update_inbound(text_ids[0], delivery_status="delivered")

    current_time[0] = t1
    reader.notification_surface = _FakeSurface(
        [
            IncomingMessage(
                chat_name="Zacks测试群",
                sender="Alice",
                message_type="video",
                text="7:32",
                received_at=t1.isoformat().replace("+00:00", "Z"),
                fingerprint="grp-vid-1",
                is_group=True,
                duration_seconds=452,
            )
        ]
    )
    video_ids = reader.sweep(deadline=10**9)

    video_row = ledger.get_inbound(video_ids[0])
    text_row = ledger.get_inbound(text_ids[0])
    assert video_row is not None and text_row is not None
    assert video_row["delivery_status"] == "pending_export"
    assert video_row["paired_text"] == "@Zacks 帮我剪成动漫风"
    assert text_row["delivery_status"] == "delivered"
    assert text_row["paired_event_id"] == video_ids[0]


def test_text_first_backfill_guardrails_and_same_screen_precedence(tmp_path: Path) -> None:
    settings = _settings(tmp_path, pre_video_text_backfill_window_seconds=300)
    ledger = BridgeLedger(settings.ledger_path)

    def _record_delivered_text(chat: str, sender: str, text: str, ts: str, fp: str) -> str:
        _, row = ledger.record_inbound(
            {
                "event_id": fp,
                "chat_name": chat,
                "sender": sender,
                "message_type": "text",
                "text": text,
                "received_at": ts,
                "delivery_status": "delivered",
                "fingerprint": fp,
            }
        )
        return str(row["event_id"])

    # 1. Expired text (> 300s) must not bind.
    _record_delivered_text("Tt", "Tt", "很早之前的指令", "2026-12-31T12:00:00Z", "txt-old")
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_FakeSurface(
            [
                IncomingMessage(
                    chat_name="Tt",
                    sender="Tt",
                    message_type="video",
                    text="[视频]",
                    received_at="2026-12-31T12:10:00Z",
                    fingerprint="vid-expired-check",
                )
            ]
        ),
        quota=None,
    )
    vid_expired = reader.sweep(deadline=10**9)[0]
    assert ledger.get_inbound(vid_expired)["paired_text"] is None

    # 2. Chitchat / non-instructional text must not bind.
    assert not is_backfill_instruction_text("hi")
    assert not is_backfill_instruction_text("ok")
    assert not is_backfill_instruction_text("哈哈")
    assert not is_backfill_instruction_text("在吗")
    assert not is_backfill_instruction_text("取消")
    assert is_backfill_instruction_text("这个什么歌")
    assert is_backfill_instruction_text("换BGM")

    _record_delivered_text("Tt", "Tt", "在吗", "2026-12-31T13:00:00Z", "txt-chitchat")
    _record_delivered_text("Tt", "OtherSender", "别人的指令", "2026-12-31T13:00:10Z", "txt-other")
    reader.notification_surface = _FakeSurface(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="video",
                text="[视频]",
                received_at="2026-12-31T13:01:00Z",
                fingerprint="vid-chitchat-check",
            )
        ]
    )
    vid_chitchat = reader.sweep(deadline=10**9)[0]
    assert ledger.get_inbound(vid_chitchat)["paired_text"] is None

    # 3. Same-screen paired_text takes precedence over earlier delivered text.
    _record_delivered_text("Tt", "Tt", "旧的歌词分析", "2026-12-31T14:00:00Z", "txt-earlier")
    reader.notification_surface = _FakeSurface(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="video",
                text="[视频]",
                received_at="2026-12-31T14:01:00Z",
                fingerprint="vid-same-screen",
                paired_text="同屏指令优先",
            )
        ]
    )
    vid_same = reader.sweep(deadline=10**9)[0]
    assert ledger.get_inbound(vid_same)["paired_text"] == "同屏指令优先"

    # 4. Intervening video blocks stealing an earlier text, and already-paired text cannot be reused.
    reader.notification_surface = _FakeSurface(
        [
            IncomingMessage(
                chat_name="Tt",
                sender="Tt",
                message_type="video",
                text="[视频]",
                received_at="2026-12-31T14:02:00Z",
                fingerprint="vid-after-intervening",
            )
        ]
    )
    vid_after = reader.sweep(deadline=10**9)[0]
    assert ledger.get_inbound(vid_after)["paired_text"] is None


def test_downloading_progress_ring_pause_icon_recognized_as_video_not_image() -> None:
    for deg in (45.0, 180.0, 310.0):
        png = _make_chat_media_png(overlay="downloading", progress_degrees=deg)
        regions = media_regions_from_png(png)
        assert len(regions) == 1
        assert regions[0].is_downloading is True
        assert regions[0].has_play_button is False

        def _fake_ocr(cmd, **_kwargs):
            # Bottom-right badge crop OCR returns "7:32"; full viewport OCR returns empty.
            if "--psm" in cmd and "7" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="7:32\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{TSV_HEADER}\n", stderr="")

        bubbles, _size = parse_visual_chat_bubbles(png, runner=_fake_ocr)
        videos = [b for b in bubbles if b.side == "left" and b.message_type == "video"]
        images = [b for b in bubbles if b.side == "left" and b.message_type == "image"]
        assert len(videos) == 1
        assert len(images) == 0
        assert videos[0].is_downloading is True
        assert videos[0].text == "7:32"

    # Normal play triangle is recognized as ready video (not downloading).
    play_png = _make_chat_media_png(overlay="play")
    play_regions = media_regions_from_png(play_png)
    assert len(play_regions) == 1
    assert play_regions[0].has_play_button is True
    assert play_regions[0].is_downloading is False

    # Plain photo & photo with full-height vertical stripes remain image.
    for overlay in ("none", "vertical_stripes"):
        photo_png = _make_chat_media_png(overlay=overlay)
        photo_regions = media_regions_from_png(photo_png)
        assert len(photo_regions) == 1
        assert photo_regions[0].has_play_button is False
        assert photo_regions[0].is_downloading is False


def test_downloading_video_defers_and_retries_without_tapping_or_dropping(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        video_export_max_attempts=3,
        video_download_max_wait_attempts=5,
    )
    ledger = BridgeLedger(settings.ledger_path)

    # 1. AppiumChatSurface._target_video_tap raises VideoDownloadingError without tapping.
    downloading_png = _make_chat_media_png(overlay="downloading", progress_degrees=90.0)

    class _DummyDriver:
        def __init__(self) -> None:
            self.taps: list = []

        def get_window_size(self) -> dict[str, int]:
            return {"width": 1080, "height": 2340}

        def get_screenshot_as_png(self) -> bytes:
            return downloading_png

        def tap(self, points) -> None:
            self.taps.append(points)

    class _DummyOperator:
        def __init__(self) -> None:
            self.driver = _DummyDriver()

    surface_ui = AppiumChatSurface.__new__(AppiumChatSurface)
    surface_ui.operator = _DummyOperator()
    with (
        patch.object(AppiumChatSurface, "_screenshot_png", return_value=downloading_png),
        patch(
            "wechat_bridge.visual_chat.ocr_image_tsv",
            return_value=(f"{TSV_HEADER}\n", (0, 0, 1080, 2340), (1080, 2340)),
        ),
    ):
        try:
            surface_ui._target_video_tap(
                {"width": 1080, "height": 2340},
                chat_name="Tt",
                sender="Tt",
                is_group=False,
            )
            raise AssertionError("expected VideoDownloadingError")
        except VideoDownloadingError:
            pass
    assert surface_ui.operator.driver.taps == []

    # 2. InboundReader defers initial export when downloading=True, retries past
    # video_export_max_attempts=3 while still downloading, and exports once ready.
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_FakeSurface(
            [
                IncomingMessage(
                    chat_name="Tt",
                    sender="Tt",
                    message_type="video",
                    text="7:32",
                    received_at="2026-12-31T13:05:00Z",
                    fingerprint="vid-downloading-1",
                    duration_seconds=452,
                    downloading=True,
                )
            ]
        ),
        quota=None,
    )
    event_id = reader.sweep(deadline=10**9)[0]
    row = ledger.get_inbound(event_id)
    assert row is not None
    assert row["delivery_status"] == "pending_export"
    assert row["last_error"] == "VideoDownloadingError"
    assert row["next_attempt_at"] is not None

    class _DownloadingThenReadySurface(_FakeSurface):
        def __init__(self) -> None:
            super().__init__([])
            self.calls = 0

        def save_target_video(self, chat_name: str, **kwargs) -> None:
            del chat_name, kwargs
            self.calls += 1
            if self.calls <= 4:
                raise VideoDownloadingError("still downloading")

    export_surface = _DownloadingThenReadySurface()
    for expected_attempt in range(1, 5):
        current = ledger.get_inbound(event_id)
        assert current is not None
        reader._export_video(current, export_surface)
        after = ledger.get_inbound(event_id)
        assert after is not None
        # Still pending_export even at attempt 4 (> video_export_max_attempts=3)!
        assert after["delivery_status"] == "pending_export"
        assert after["attempt_count"] == expected_attempt
        assert after["last_error"] == "VideoDownloadingError"
        assert after["next_attempt_at"] is not None

    # Attempt 5: download finished -> export succeeds!
    out_file = tmp_path / "media" / f"{event_id}.mp4"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_bytes(b"mp4-bytes")
    with patch("wechat_bridge.reader.export_video", return_value=out_file):
        reader._export_video(ledger.get_inbound(event_id), export_surface)
    done = ledger.get_inbound(event_id)
    assert done is not None
    assert done["delivery_status"] == "pending_webhook"
    assert done["local_file_path"] == str(out_file)


def test_large_video_export_timeout_relaxed_and_safely_bounded(tmp_path: Path) -> None:
    # No longer hard-capped at 20s.
    assert math.isclose(resolve_video_export_timeout_seconds(25.0, None), 25.0)
    assert math.isclose(resolve_video_export_timeout_seconds(45.0, 15), 45.0)
    # Short videos stay responsive at base timeout.
    assert math.isclose(resolve_video_export_timeout_seconds(25.0, 30), 25.0)
    # Long videos scale smoothly with duration.
    assert math.isclose(resolve_video_export_timeout_seconds(25.0, 180), 62.5)
    # Very long videos (e.g. 7:32 = 452s or 30m = 1800s) respect safe upper bound.
    assert math.isclose(
        resolve_video_export_timeout_seconds(25.0, 452),
        MAX_VIDEO_EXPORT_TIMEOUT_SECONDS,
    )
    assert math.isclose(
        resolve_video_export_timeout_seconds(200.0, 1800),
        MAX_VIDEO_EXPORT_TIMEOUT_SECONDS,
    )

    # Verify _export_video passes the relaxed timeout to export_video().
    settings = _settings(tmp_path, video_export_timeout_seconds=25.0)
    ledger = BridgeLedger(settings.ledger_path)
    reader = InboundReader(settings, ledger, notification_surface=_FakeSurface([]), quota=None)
    _, row = ledger.record_inbound(
        {
            "event_id": "vid-timeout-732",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "7:32",
            "received_at": "2026-12-31T13:10:00Z",
            "delivery_status": "pending_export",
            "fingerprint": "vid-timeout-732",
            "duration_seconds": 452,
        }
    )
    seen_timeouts: list[float] = []
    out_file = tmp_path / "media" / "vid-timeout-732.mp4"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_bytes(b"ok")

    def _fake_export(**kwargs):
        seen_timeouts.append(kwargs["timeout_seconds"])
        return out_file

    with patch("wechat_bridge.reader.export_video", side_effect=_fake_export):
        reader._export_video(row, _FakeSurface([]))
    assert seen_timeouts == [MAX_VIDEO_EXPORT_TIMEOUT_SECONDS]
