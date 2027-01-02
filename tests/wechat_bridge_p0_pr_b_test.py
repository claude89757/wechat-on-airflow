"""Regression tests for P0 PR-B:
1. Callback local video cache reuse on device_busy retry + terminal & stale cleanup.
2. Outbound send priority & reader sweep yielding between chats.
3. Same-session video + caption send with idempotent ledger recording & safe fallback.
4. Gallery tile duration badge OCR hardening & MediaStore metadata integration.
"""

from __future__ import annotations

import io
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

from wechat_bridge.adb import (
    MediaStoreVideoInfo,
    parse_mediastore_video_row,
    wait_for_mediastore_video_info,
)
from wechat_bridge.device_lock import DeviceLock
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_send import (
    AppiumVideoSurface,
    NativeVideoSender,
    _ocr_tile_duration_badge_fallback,
)


class _RecordingReplySender:
    def __init__(self, events: list[str] | None = None):
        self.calls: list[dict] = []
        self.events = events if events is not None else []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        self.events.append(f"reply:{kwargs.get('receiver')}")
        return {"success": True, "sent_count": len(kwargs.get("messages") or [1])}

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


class _RecordingDrive:
    def __init__(self, payload: bytes = b"fake-mp4-bytes"):
        self.payload = payload
        self.downloads: list[str] = []

    def download(self, file_id: str, destination: Path, *, max_bytes: int) -> Path:
        self.downloads.append(file_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.payload)
        return destination


class _InlineCaptionSurface:
    def __init__(
        self,
        *,
        caption_succeeds: bool = True,
        raise_on_caption: bool = False,
        events: list[str] | None = None,
    ):
        self.caption_succeeds = caption_succeeds
        self.raise_on_caption = raise_on_caption
        self.events = events if events is not None else []
        self.opened: list[str] = []
        self.video_durations: list[int | None] = []
        self.inline_captions: list[str] = []

    def open_chat(self, chat_name: str) -> bool:
        self.opened.append(chat_name)
        self.events.append(f"open_chat:{chat_name}")
        return True

    def send_album_video(self, expected_duration_seconds: int | None = None) -> None:
        self.video_durations.append(expected_duration_seconds)
        self.events.append("send_album_video")

    def send_text_in_open_chat(self, text: str) -> bool:
        self.inline_captions.append(text)
        self.events.append(f"inline_caption:{text}")
        if self.raise_on_caption:
            raise RuntimeError("transient ui glitch")
        return self.caption_succeeds

    def close(self) -> None:
        return None


def _make_settings(tmp_path: Path):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_VIDEO_CALLBACK_TOKEN": "callback-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_GROUP_PREFIXES": "Zacks,zacks",
        "WECHAT_BRIDGE_COMPANION_ENABLED": "false",
    }
    with patch.dict(os.environ, env, clear=False):
        settings = load_settings()
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    return settings


def test_callback_reuses_local_video_cache_on_device_busy_retry_and_cleans_up_after_sent(
    tmp_path: Path,
):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    reply_sender = _RecordingReplySender()
    replies = ReplyService(ledger, reply_sender, "phone")
    drive = _RecordingDrive(b"cached-video-payload")
    surface = _InlineCaptionSurface()
    native = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=lambda device, path, remote: remote,
        scanner=lambda device, remote: None,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
        duration_reader=lambda _path: 30,
    )
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=native,
        replies=replies,
    )

    # Hold the phone lock so the first dispatch hits device_busy.
    holder = DeviceLock("phone", settings.lock_dir, owner="other-worker")
    assert holder.acquire(timeout=0) is True
    try:
        status_code, payload = callbacks.enqueue(
            receiver="Tt",
            file_id="drive-file-42",
            caption="剪辑好了",
            idempotency_key="cb-busy-retry",
        )
    finally:
        holder.release()

    assert status_code == 202
    assert payload["queued"] is True
    assert payload["error"] == "device_busy"
    assert drive.downloads == ["drive-file-42"]

    # Local cache file MUST be preserved after device_busy.
    cached_files = list((settings.media_dir / "callback").glob("*"))
    assert len(cached_files) == 1
    assert cached_files[0].read_bytes() == b"cached-video-payload"

    # Immediately due on retry (0s delay for device_busy) and reuses cache without re-downloading.
    assert ledger.has_due_outbound_work() is True
    callbacks.dispatch_due()

    assert drive.downloads == ["drive-file-42"]  # Drive download called ONLY ONCE!
    assert surface.opened == ["Tt"]
    assert surface.inline_captions == ["剪辑好了"]
    assert reply_sender.calls == []  # Caption sent in same session!
    stored = ledger.get_video_callback("cb-busy-retry")
    assert stored is not None
    assert stored["status"] == "sent"
    # Local cache file MUST be cleaned up once terminal status 'sent' is reached.
    assert list((settings.media_dir / "callback").glob("*")) == []


def test_callback_stale_cache_cleanup_protects_recent_active_and_removes_orphans_and_old_files(
    tmp_path: Path,
):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    replies = ReplyService(ledger, _RecordingReplySender(), "phone")
    native = NativeVideoSender(device_name="phone", phone_dir="/sdcard/DCIM/WeChatBridge")
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=_RecordingDrive(),
        sender=native,
        replies=replies,
    )

    cache_dir = settings.media_dir / "callback"
    active_recent = cache_dir / "active_recent.mp4"
    active_recent.write_bytes(b"recent")
    active_old = cache_dir / "active_old.mp4"
    active_old.write_bytes(b"old")
    orphan = cache_dir / "orphan.mp4"
    orphan.write_bytes(b"orphan")

    old_ts = (datetime.now(UTC) - timedelta(hours=30)).timestamp()
    os.utime(active_old, (old_ts, old_ts))

    ledger.claim_video_callback(
        idempotency_key="cb-recent",
        payload_hash_value="h1",
        receiver="Tt",
        file_id="f1",
        caption=None,
        filename="active_recent.mp4",
    )
    ledger.mark_video_callback("cb-recent", "not_submitted", local_file_path=str(active_recent))

    ledger.claim_video_callback(
        idempotency_key="cb-old",
        payload_hash_value="h2",
        receiver="Tt",
        file_id="f2",
        caption=None,
        filename="active_old.mp4",
    )
    ledger.mark_video_callback("cb-old", "not_submitted", local_file_path=str(active_old))

    callbacks.cleanup_stale_local(max_age_hours=24.0)

    assert active_recent.is_file() is True
    assert active_old.exists() is False
    assert orphan.exists() is False


def test_reader_sweep_yields_to_due_outbound_work_before_and_between_chat_scans(
    tmp_path: Path,
):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    events: list[str] = []
    reply_sender = _RecordingReplySender(events=events)
    replies = ReplyService(ledger, reply_sender, "phone")

    # Queue an initial outbound reply BEFORE _sweep_phone runs -> must run on pre_sweep!
    ledger.claim_reply(
        idempotency_key="reply-pre",
        payload_hash_value="hash-pre",
        receiver="Tt",
        messages=["先发确认"],
        device_name="phone",
    )

    class _FakeChatSurface:
        def target_chats(self, allowlist, group_prefixes):
            events.append("target_chats")
            return ["Zacks群A", "Zacks群B", "Zacks群C"]

        def collect_chat(self, chat_name, allowlist, self_names, group_prefixes):
            events.append(f"scan:{chat_name}")
            if chat_name == "Zacks群A":
                # Simulate an outbound reply arriving while scanning Zacks群A.
                ledger.claim_reply(
                    idempotency_key="reply-mid",
                    payload_hash_value="hash-mid",
                    receiver="Zacks群A",
                    messages=["@Alice 收到视频了"],
                    device_name="phone",
                )
            return []

        def close(self) -> None:
            return None

    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
        drive=_RecordingDrive(),
    )
    runtime.reader.chat_surface_factory = _FakeChatSurface
    runtime.reader.collect_notifications = lambda: []  # type: ignore[method-assign]

    with patch("wechat_bridge.runtime.CHAT_LOCK_YIELD_SECONDS", 0.0):
        runtime._sweep_phone()

    assert events.index("reply:Tt") < events.index("target_chats")
    assert (
        events.index("scan:Zacks群A")
        < events.index("reply:Zacks群A")
        < events.index("scan:Zacks群B")
    )
    assert events.index("scan:Zacks群B") < events.index("scan:Zacks群C")


def test_same_session_video_and_group_caption_records_sent_and_avoids_duplicate(tmp_path: Path):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    reply_sender = _RecordingReplySender()
    replies = ReplyService(ledger, reply_sender, "phone")
    drive = _RecordingDrive(b"group-video")
    surface = _InlineCaptionSurface(caption_succeeds=True)
    native = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=lambda device, path, remote: remote,
        scanner=lambda device, remote: None,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
        duration_reader=lambda _path: 29,
    )
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=native,
        replies=replies,
    )

    status_code, payload = callbacks.enqueue(
        receiver="Zacks网球群",
        file_id="drive-grp-1",
        caption="剪辑好了，发你看看。",
        idempotency_key="cb-grp-inline",
        sender="Carol",
    )

    assert status_code == 200
    assert payload["success"] is True
    assert payload["caption_same_session"] is True
    assert surface.opened == ["Zacks网球群"]
    assert surface.inline_captions == ["@Carol 剪辑好了，发你看看。"]
    # Reply sender must NOT be called to reopen chat separately.
    assert reply_sender.calls == []
    caption_row = ledger.get_reply("cb-grp-inline:caption")
    assert caption_row is not None
    assert caption_row["status"] == "sent"

    # Replaying callback must NOT send caption or video again.
    replay_code, replay_payload = callbacks.enqueue(
        receiver="Zacks网球群",
        file_id="drive-grp-1",
        caption="剪辑好了，发你看看。",
        idempotency_key="cb-grp-inline",
        sender="Carol",
    )
    assert replay_code == 200
    assert replay_payload["replayed"] is True
    assert len(surface.inline_captions) == 1
    assert reply_sender.calls == []


def test_same_session_caption_failure_falls_back_to_reply_queue_without_losing_caption(
    tmp_path: Path,
):
    settings = _make_settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    reply_sender = _RecordingReplySender()
    replies = ReplyService(ledger, reply_sender, "phone")
    drive = _RecordingDrive(b"fallback-video")
    surface = _InlineCaptionSurface(caption_succeeds=False, raise_on_caption=True)
    native = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=lambda device, path, remote: remote,
        scanner=lambda device, remote: None,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
        duration_reader=lambda _path: 25,
    )
    callbacks = VideoCallbackService(
        settings,
        ledger,
        drive=drive,
        sender=native,
        replies=replies,
    )

    status_code, payload = callbacks.enqueue(
        receiver="Tt",
        file_id="drive-fb-1",
        caption="兜底说明文字",
        idempotency_key="cb-fb-1",
    )

    assert status_code == 200
    assert payload["success"] is True
    assert payload["caption_same_session"] is False
    # Video still succeeded, and fallback queued & dispatched the caption via ReplyService.
    assert len(reply_sender.calls) == 1
    assert reply_sender.calls[0]["receiver"] == "Tt"
    assert reply_sender.calls[0]["messages"] == ["兜底说明文字"]
    caption_row = ledger.get_reply("cb-fb-1:caption")
    assert caption_row is not None
    assert caption_row["status"] == "sent"


def test_appium_video_surface_send_text_in_open_chat_uses_operator_without_reopening():
    class _FakeProgress:
        def __init__(self):
            self.confirmed_count = 0

    class _FakeOperator:
        def __init__(self):
            self.current_receiver = None
            self.progress = _FakeProgress()
            self.accessible_calls: list[list[str]] = []
            self.visual_calls: list[list[str]] = []

        def _has_accessible_message_input(self) -> bool:
            return False

        def _send_accessible_messages(self, messages: list[str]) -> None:
            self.accessible_calls.append(messages)
            self.progress.confirmed_count += len(messages)

        def _send_visual_messages(self, messages: list[str]) -> None:
            self.visual_calls.append(messages)
            self.progress.confirmed_count += len(messages)

    class _FakeChat:
        def __init__(self):
            self.operator = _FakeOperator()
            self.reopened = 0

        def _header_matches(self, chat_name: str) -> bool:
            return chat_name == "Tt"

        def open_chat(self, chat_name: str) -> bool:
            self.reopened += 1
            return True

        def close(self) -> None:
            return None

    chat = _FakeChat()
    surface = AppiumVideoSurface(chat=chat)
    surface.chat_name = "Tt"

    assert surface.send_text_in_open_chat("同会话附言") is True
    assert chat.operator.current_receiver == "Tt"
    assert chat.operator.visual_calls == [["同会话附言"]]
    assert chat.reopened == 0


def test_mediastore_video_info_parses_metadata_and_provides_duration_fallback(tmp_path: Path):
    row_out = "Row: 0 _id=123, duration=30120, date_added=1798731449, date_modified=1798731450\n"
    parsed = parse_mediastore_video_row(row_out)
    assert parsed == MediaStoreVideoInfo(
        row_id=123,
        duration_ms=30120,
        date_added=1798731449,
        date_modified=1798731450,
    )
    assert parsed.duration_seconds == 30

    with patch(
        "wechat_bridge.adb.run_adb",
        return_value=SimpleNamespace(returncode=0, stdout=row_out, stderr=""),
    ):
        info = wait_for_mediastore_video_info(
            "phone",
            "/sdcard/DCIM/WeChatBridge/0123456789abcdef0123456789abcdef.mp4",
            sleeper=lambda _d: None,
        )
    assert info == parsed

    # NativeVideoSender falls back to MediaStore duration when local duration_reader returns None.
    local = tmp_path / "clip.mp4"
    local.write_bytes(b"video-bytes")
    surface = _InlineCaptionSurface()
    sender = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=lambda device, path, remote: remote,
        scanner=lambda device, remote: None,
        mediastore_waiter=lambda device, remote: parsed,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
        duration_reader=lambda _path: None,
    )
    result = sender.send_with_result(receiver="Tt", local_path=local, caption_text="说明")
    assert result.caption_sent is True
    assert surface.video_durations == [30]


def test_duration_badge_fallback_reads_bright_background_bottom_right_tile():
    # Render a bright sunlit tennis-court-like tile (gray ~195) with pure white (250) "00:30"
    # in the bottom-right corner — the exact scenario where threshold 185 merges text & background,
    # while high-threshold 215 + bottom-right crop + quiet-zone padding isolates the digits cleanly.
    image = Image.new("RGB", (300, 300), (195, 195, 195))
    draw = ImageDraw.Draw(image)
    draw.text((195, 250), "00:30", fill=(250, 250, 250))
    tile = {"left": 5, "top": 10, "right": 270, "bottom": 275}

    seen_calls: list[bytes] = []

    def fake_runner(cmd, *, input=b"", **kwargs):
        seen_calls.append(input)
        variant_img = Image.open(io.BytesIO(input)).convert("L")
        # Quiet-zone border must be pure white (255), and isolated digits must exist (0).
        assert variant_img.getpixel((0, 0)) == 255
        pixels = list(variant_img.getdata())
        dark_ratio = sum(1 for value in pixels if value == 0) / len(pixels)
        if 0.002 <= dark_ratio <= 0.25:
            return SimpleNamespace(returncode=0, stdout="00:30\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    observed = _ocr_tile_duration_badge_fallback(image, tile, runner=fake_runner)
    assert observed == 30
    assert len(seen_calls) >= 1
