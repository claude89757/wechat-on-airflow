"""Tests for video export idempotency, stretched-ASCII OCR filtering, and video_follow_up gating."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.reader import (
    DUPLICATE_VIDEO_EXPORT_PROBE_TIMEOUT_SECONDS,
    InboundReader,
    IncomingMessage,
    _align_visual_duplicates,
)
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.video_export import VideoAlreadyExportedError, export_video
from wechat_bridge.visual_chat import (
    OcrBox,
    cluster_ocr_bubbles,
    is_suspicious_ascii_ocr_box,
    parse_tesseract_tsv,
    png_rgb_pixels,
    video_bubble_visual_digest,
)


def _settings(
    tmp_path: Path,
    *,
    worker_dispatch_enabled: bool = True,
    drive_folder_id: str = "folder-1",
) -> BridgeSettings:
    creds = ""
    if drive_folder_id:
        cred_file = tmp_path / "drive_creds.json"
        cred_file.write_text('{"type": "authorized_user"}', encoding="utf-8")
        creds = str(cred_file)
    return BridgeSettings(
        device_name="dev-1",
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
        webhook_url="https://example.test/webhook",
        webhook_secret="secret",
        drive_credentials_path=creds,
        drive_folder_id=drive_folder_id,
        video_media_paths=("/sdcard/Pictures/WeiXin",),
        poll_interval_seconds=15.0,
        max_lock_seconds=20.0,
        video_export_timeout_seconds=90.0,
        webhook_max_attempts=1,
        drive_max_attempts=1,
        cleanup_local_after_delivery=False,
        worker_dispatch_enabled=worker_dispatch_enabled,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=10.0,
        companion_enabled=True,
    )


class _FakeSurface:
    def __init__(self, messages: list[IncomingMessage] | None = None):
        self.messages = list(messages or [])
        self.save_calls: list[dict] = []

    def poll(self) -> list[IncomingMessage]:
        return list(self.messages)

    def save_target_video(self, chat_name: str, **kwargs) -> None:
        self.save_calls.append({"chat_name": chat_name, **kwargs})

    def save_latest_video(self, chat_name: str) -> None:
        self.save_calls.append({"chat_name": chat_name})


class _FakeSender:
    def __init__(self):
        self.calls: list[dict] = []

    def send_text(self, *, receiver: str, messages: list[str], device_name: str):
        self.calls.append(
            {"receiver": receiver, "messages": list(messages), "device_name": device_name}
        )
        return 200, {"success": True}


# ---------------------------------------------------------------------------
# 1. Visual dedup: video placeholder <-> duration badge
# ---------------------------------------------------------------------------


def test_align_visual_duplicates_matches_video_placeholder_and_duration_badge():
    previous = [
        {
            "message_type": "video",
            "text": "[视频]",
            "left": 172,
            "top": 1854,
            "right": 712,
            "bottom": 2158,
        }
    ]
    current_duration = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="7:32",
        received_at="2026-12-31T14:51:26Z",
        fingerprint="ocr:Tt:172,1214,712,1518:7:32",
        left=172,
        top=1214,
        right=712,
        bottom=1518,
    )
    skipped = _align_visual_duplicates([current_duration], previous, [])
    assert id(current_duration) in skipped

    # Reverse direction: previous had duration badge, current scan only saw [视频]
    previous_dur = [
        {
            "message_type": "video",
            "text": "7:32",
            "left": 172,
            "top": 1214,
            "right": 712,
            "bottom": 1518,
        }
    ]
    current_placeholder = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="2026-12-31T14:53:40Z",
        fingerprint="ocr:Tt:172,922,712,1222:[视频]",
        left=172,
        top=922,
        right=712,
        bottom=1222,
    )
    skipped_rev = _align_visual_duplicates([current_placeholder], previous_dur, [])
    assert id(current_placeholder) in skipped_rev


def test_align_visual_duplicates_does_not_skip_legitimate_new_video():
    previous = [
        {
            "message_type": "video",
            "text": "7:32",
            "left": 172,
            "top": 1214,
            "right": 712,
            "bottom": 1518,
        }
    ]
    existing = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="7:32",
        received_at="1",
        fingerprint="ocr:Tt:172,900,712,1204:7:32",
        left=172,
        top=900,
        right=712,
        bottom=1204,
    )
    brand_new = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="0:03",
        received_at="2",
        fingerprint="ocr:Tt:172,1300,712,1604:0:03",
        left=172,
        top=1300,
        right=712,
        bottom=1604,
    )
    skipped = _align_visual_duplicates([existing, brand_new], previous, [])
    assert id(existing) in skipped
    assert id(brand_new) not in skipped


def test_align_visual_duplicates_keeps_new_placeholder_in_previous_newest_slot():
    previous = [
        {
            "message_type": "video",
            "text": "7:32",
            "left": 172,
            "top": 1854,
            "right": 712,
            "bottom": 2158,
        }
    ]
    replacement = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="[视频]",
        received_at="2026-12-31T14:55:00Z",
        fingerprint="ocr:Tt:172,1854,712,2158:[视频]",
        left=172,
        top=1854,
        right=712,
        bottom=2158,
    )
    skipped = _align_visual_duplicates([replacement], previous, [])
    assert id(replacement) not in skipped


def test_align_visual_duplicates_keeps_same_duration_clip_when_thumbnail_digest_differs():
    previous = [
        {
            "message_type": "video",
            "text": "0:08",
            "left": 172,
            "top": 1854,
            "right": 712,
            "bottom": 2158,
            "visual_digest": "vdigest:serve-one",
        }
    ]
    still_visible = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="0:08",
        received_at="1",
        fingerprint="ocr:Tt:172,1854,712,2158:0:08",
        left=172,
        top=1854,
        right=712,
        bottom=2158,
        visual_digest="vdigest:serve-one",
    )
    replacement = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="0:08",
        received_at="2",
        fingerprint="ocr:Tt:172,1854,712,2158:0:08",
        left=172,
        top=1854,
        right=712,
        bottom=2158,
        visual_digest="vdigest:serve-two",
    )
    skipped_same = _align_visual_duplicates([still_visible], previous, [])
    assert id(still_visible) in skipped_same
    skipped_new = _align_visual_duplicates([replacement], previous, [])
    assert id(replacement) not in skipped_new


def test_reader_records_second_same_slot_video_when_thumbnail_digest_differs(tmp_path):
    settings = _settings(tmp_path, drive_folder_id="")
    ledger = BridgeLedger(settings.ledger_path)
    first = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="0:08",
        received_at="2026-12-31T14:51:26Z",
        fingerprint="ocr:Tt:172,1854,712,2158:0:08",
        left=172,
        top=1854,
        right=712,
        bottom=2158,
        duration_seconds=8,
        visual_digest="vdigest:serve-one",
    )
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=_FakeSurface([]),
    )
    first_ids = reader.persist_messages([first])
    assert len(first_ids) == 1

    second = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="video",
        text="0:08",
        received_at="2026-12-31T14:55:00Z",
        fingerprint="ocr:Tt:172,1854,712,2158:0:08",
        left=172,
        top=1854,
        right=712,
        bottom=2158,
        duration_seconds=8,
        visual_digest="vdigest:serve-two",
    )
    second_ids = reader.persist_messages([second])
    assert len(second_ids) == 1
    assert second_ids[0] != first_ids[0]
    stored = ledger.get_inbound(second_ids[0])
    assert stored is not None
    assert stored["delivery_status"] == "pending_export"


def test_video_bubble_visual_digest_ignores_badge_and_separates_clips():
    bounds = (172, 1854, 712, 2158)

    def digest_for(*, fill: tuple[int, int, int], badge: bool) -> str:
        image = Image.new("RGB", (1080, 2340), (237, 237, 237))
        draw = ImageDraw.Draw(image)
        draw.rectangle(bounds, fill=fill)
        if badge:
            draw.rectangle((180, 2110, 280, 2150), fill=(250, 250, 250))
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        pixels, width, height = png_rgb_pixels(buf.getvalue()) or ([], 0, 0)
        return video_bubble_visual_digest(pixels, width=width, height=height, bounds=bounds)

    first = digest_for(fill=(30, 80, 40), badge=False)
    first_badged = digest_for(fill=(30, 80, 40), badge=True)
    other = digest_for(fill=(180, 40, 40), badge=False)
    assert first
    assert first == first_badged
    assert first != other


# ---------------------------------------------------------------------------
# 2. video_export duplicate / already-exported idempotency
# ---------------------------------------------------------------------------


def test_export_video_duplicate_probe_raises_already_exported_when_gallery_unchanged(tmp_path):
    with pytest.raises(VideoAlreadyExportedError):
        export_video(
            device_name="dev-1",
            media_paths=("/sdcard/Pictures/WeiXin",),
            destination_dir=tmp_path / "media",
            event_id="dup-video-1",
            timeout_seconds=0.01,
            save_video=lambda: None,
            sleeper=lambda _s: None,
            lister=lambda _d, _p: ["/sdcard/Pictures/WeiXin/old.mp4"],
            mtime_lister=lambda _d, _p: {"/sdcard/Pictures/WeiXin/old.mp4": 100.0},
            duplicate_probe=True,
        )


def test_reader_export_video_skips_duplicate_with_short_probe_and_cleans_context(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    surface = _FakeSurface()
    reader = InboundReader(settings, ledger, notification_surface=surface)

    # First video already exported & uploaded
    _, orig = ledger.record_inbound(
        {
            "event_id": "orig-video-0001",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T13:42:29Z",
            "delivery_status": "delivered",
            "fingerprint": "ocr:Tt:172,1854,712,2158:[视频]",
            "google_drive_file_id": "drive-orig-1",
            "bubble_left": 172,
            "bubble_top": 1854,
            "bubble_right": 712,
            "bubble_bottom": 2158,
        }
    )
    assert orig["event_id"] == "orig-video-0001"

    # Re-detected duplicate of the same 7:32 video
    _, dup = ledger.record_inbound(
        {
            "event_id": "dup-video-0002",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "7:32",
            "received_at": "2026-12-31T14:51:26Z",
            "delivery_status": "pending_export",
            "fingerprint": "ocr:Tt:172,1214,712,1518:7:32",
            "duration_seconds": 452,
            "bubble_left": 172,
            "bubble_top": 1214,
            "bubble_right": 712,
            "bubble_bottom": 1518,
        }
    )
    ledger.open_video_session(
        chat_name="Tt", sender="Tt", event_id=dup["event_id"], ttl_seconds=600
    )
    task, _ = ledger.issue_task_lease(
        chat_name="Tt",
        sender="Tt",
        event_id=dup["event_id"],
        ttl_seconds=600,
        max_turns=5,
        state="awaiting_option",
    )

    seen_calls: list[dict] = []

    def fake_export_video(**kwargs):
        seen_calls.append(kwargs)
        raise VideoAlreadyExportedError("snapshot unchanged")

    with patch("wechat_bridge.reader.export_video", side_effect=fake_export_video):
        reader._export_video(dup, surface)

    assert len(seen_calls) == 1
    assert seen_calls[0]["duplicate_probe"] is True
    assert seen_calls[0]["timeout_seconds"] <= DUPLICATE_VIDEO_EXPORT_PROBE_TIMEOUT_SECONDS

    updated = ledger.get_inbound(dup["event_id"])
    assert updated is not None
    assert updated["delivery_status"] == "ignored"
    assert updated["last_error"] == "duplicate_of:orig-video-0"
    assert updated["next_attempt_at"] is None
    assert ledger.get_video_session_by_event(dup["event_id"]) is None
    expired_task = ledger.get_task_lease(task["task_id"])
    assert expired_task is not None
    assert expired_task["state"] == "expired"


def test_reader_export_video_allows_real_new_video_even_with_similar_bounds(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    surface = _FakeSurface()
    reader = InboundReader(settings, ledger, notification_surface=surface)

    ledger.record_inbound(
        {
            "event_id": "orig-video-0001",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T13:42:29Z",
            "delivery_status": "delivered",
            "fingerprint": "ocr:Tt:172,1854,712,2158:[视频]",
            "google_drive_file_id": "drive-orig-1",
            "bubble_left": 172,
            "bubble_top": 1854,
            "bubble_right": 712,
            "bubble_bottom": 2158,
        }
    )
    _, fresh = ledger.record_inbound(
        {
            "event_id": "fresh-video-0002",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T14:55:00Z",
            "delivery_status": "pending_export",
            "fingerprint": "ocr:Tt:172,1214,712,1518:[视频]",
            "bubble_left": 172,
            "bubble_top": 1214,
            "bubble_right": 712,
            "bubble_bottom": 1518,
        }
    )
    exported_file = tmp_path / "media" / "fresh-video-0002.mp4"
    exported_file.parent.mkdir(parents=True, exist_ok=True)
    exported_file.write_bytes(b"mp4-bytes")

    with patch("wechat_bridge.reader.export_video", return_value=exported_file):
        reader._export_video(fresh, surface)

    updated = ledger.get_inbound(fresh["event_id"])
    assert updated is not None
    assert updated["delivery_status"] == "pending_upload"
    assert updated["local_file_path"] == str(exported_file)


# ---------------------------------------------------------------------------
# 3. Generic OCR filter for stretched / low-confidence ASCII misreads
# ---------------------------------------------------------------------------


def test_parse_tesseract_tsv_captures_mean_confidence():
    tsv = "\n".join(
        [
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
            "5\t1\t1\t1\t1\t1\t204\t674\t226\t42\t24\tMAR",
            "5\t1\t1\t1\t2\t1\t204\t814\t120\t42\t94\thello",
        ]
    )
    boxes = parse_tesseract_tsv(tsv)
    assert len(boxes) == 2
    assert boxes[0].text == "MAR"
    assert boxes[0].conf == 24.0
    assert boxes[1].text == "hello"
    assert boxes[1].conf == 94.0


def test_suspicious_ascii_ocr_box_filters_stretched_and_low_conf_without_hurting_real_messages():
    # Real Pi coordinates where "这个什么歌" was misread as MAR / SMEAR
    mar_box = OcrBox(text="MAR", left=204, top=674, right=430, bottom=716)
    smear_box = OcrBox(text="SMEAR", left=204, top=814, right=430, bottom=856)
    low_conf_tea = OcrBox(text="TEA?", left=203, top=1507, right=316, bottom=1549, conf=31.0)

    assert is_suspicious_ascii_ocr_box(mar_box) is True
    assert is_suspicious_ascii_ocr_box(smear_box) is True
    assert is_suspicious_ascii_ocr_box(low_conf_tea) is True

    # Real messages that MUST be preserved
    real_zh = OcrBox(text="这个什么歌", left=204, top=1101, right=432, bottom=1159, conf=88.0)
    real_hi = OcrBox(text="hi", left=206, top=515, right=237, bottom=550, conf=92.0)
    real_ok = OcrBox(text="OK", left=204, top=600, right=260, bottom=642, conf=91.0)
    real_hello = OcrBox(text="HELLO", left=204, top=700, right=344, bottom=742, conf=93.0)
    real_digit = OcrBox(text="2", left=205, top=2085, right=226, bottom=2119, conf=95.0)
    real_dur = OcrBox(text="7:32", left=580, top=1470, right=680, bottom=1505, conf=40.0)

    for box in (real_zh, real_hi, real_ok, real_hello, real_digit, real_dur):
        assert is_suspicious_ascii_ocr_box(box) is False

    bubbles = cluster_ocr_bubbles(
        [real_hi, mar_box, real_hello, smear_box, real_zh, low_conf_tea],
        screen_width=1080,
    )
    texts = [b.text for b in bubbles]
    assert "MAR" not in texts
    assert "SMEAR" not in texts
    assert "TEA?" not in texts
    assert "这个什么歌" in texts
    assert "hi" in texts
    assert "HELLO" in texts


# ---------------------------------------------------------------------------
# 4. video_follow_up readiness gate
# ---------------------------------------------------------------------------


def test_video_follow_up_deferred_while_parent_video_pending_then_enqueued_when_ready(tmp_path):
    settings = _settings(tmp_path, worker_dispatch_enabled=True)
    ledger = BridgeLedger(settings.ledger_path)
    sender = _FakeSender()
    replies = ReplyService(ledger, sender, settings.device_name)
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
    )
    leases = runtime.leases

    # Parent video is still pending_export (not exported/uploaded yet)
    _, video = ledger.record_inbound(
        {
            "event_id": "parent-video-pending",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T14:53:40Z",
            "delivery_status": "pending_export",
            "fingerprint": "vid-pending-1",
        }
    )
    ledger.open_video_session(
        chat_name="Tt", sender="Tt", event_id=video["event_id"], ttl_seconds=600
    )
    task = leases.issue_for_admitted_video(video)

    _, follow = ledger.record_inbound(
        {
            "event_id": "follow-text-1",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "text",
            "text": "这个什么歌",
            "received_at": "2026-12-31T14:54:00Z",
            "delivery_status": "pending_webhook",
            "fingerprint": "txt-follow-1",
        }
    )

    with patch("wechat_bridge.worker_queue.deliver_with_retry"):
        runtime._deliver_webhooks()

    # Must NOT be enqueued as orphan video_follow_up
    assert runtime.worker_queue.store.get_by_event(follow["event_id"]) is None
    stored_follow = ledger.get_inbound(follow["event_id"])
    assert stored_follow is not None
    assert stored_follow["delivery_status"] == "pending_webhook"
    assert stored_follow["last_error"] == "waiting_for_parent_video"
    # turn_count must not have been burned
    lease_now = ledger.get_task_lease(task["task_id"])
    assert lease_now is not None
    assert int(lease_now["turn_count"]) == 0

    # Now parent video finishes export & Drive upload
    ledger.update_inbound(
        video["event_id"],
        delivery_status="delivered",
        google_drive_file_id="drive-ready-123",
    )
    ledger.update_inbound(follow["event_id"], next_attempt_at=None)

    with patch("wechat_bridge.worker_queue.deliver_with_retry"):
        runtime._deliver_webhooks()

    queued = runtime.worker_queue.store.get_by_event(follow["event_id"])
    assert queued is not None
    assert queued["event_type"] == "video_follow_up"
    assert queued["task_id"] == task["task_id"]


def test_video_follow_up_not_enqueued_when_parent_video_export_failed(tmp_path):
    settings = _settings(tmp_path, worker_dispatch_enabled=True)
    ledger = BridgeLedger(settings.ledger_path)
    sender = _FakeSender()
    replies = ReplyService(ledger, sender, settings.device_name)
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
    )
    leases = runtime.leases

    _, video = ledger.record_inbound(
        {
            "event_id": "parent-video-failed",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2026-12-31T14:53:40Z",
            "delivery_status": "export_failed",
            "last_error": "AdbError",
            "fingerprint": "vid-failed-1",
        }
    )
    ledger.open_video_session(
        chat_name="Tt", sender="Tt", event_id=video["event_id"], ttl_seconds=600
    )
    task = leases.issue_for_admitted_video(video)

    _, follow = ledger.record_inbound(
        {
            "event_id": "follow-text-after-fail",
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "text",
            "text": "这个什么歌",
            "received_at": "2026-12-31T14:54:00Z",
            "delivery_status": "pending_webhook",
            "fingerprint": "txt-follow-fail-1",
        }
    )

    with patch("wechat_bridge.worker_queue.deliver_with_retry"):
        runtime._deliver_webhooks()

    # Must NOT enqueue orphan video_follow_up; invalid lease/session must be closed
    assert runtime.worker_queue.store.get_by_event(follow["event_id"]) is None
    expired = ledger.get_task_lease(task["task_id"])
    assert expired is not None
    assert expired["state"] == "expired"
    assert ledger.get_video_session_by_event(video["event_id"]) is None
