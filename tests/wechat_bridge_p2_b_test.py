"""P2-B: local fast/slow split for unambiguous single-operation ffmpeg edits."""

from __future__ import annotations

import shutil
import subprocess
from collections import namedtuple
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.local_fast_path import (
    FAST_PATH_DIRNAME,
    LocalFastPathConfig,
    LocalFastPathPlan,
    LocalFastPathProcessor,
    atempo_chain,
    parse_local_fast_path_intent,
)
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_send import NativeVideoSender

Usage = namedtuple("Usage", "total used free")
MB = 1024 * 1024
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not installed")


def _settings_env(tmp_path: Path, monkeypatch, **extra: str) -> None:
    values = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_VIDEO_CALLBACK_TOKEN": "callback-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_BRIDGE_WORKER_QUEUE_PATH": str(tmp_path / "worker_queue.sqlite3"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path / "locks"),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_GROUP_PREFIXES": "Zacks,zacks",
        "WECHAT_BRIDGE_COMPANION_ENABLED": "false",
        "WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "true",
    }
    values.update(extra)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("WECHAT_BRIDGE_LOCAL_FAST_PATH_ENABLED", raising=False)
    for name, value in extra.items():
        monkeypatch.setenv(name, value)


# --------------------------------------------------------------------------- intent parser


@pytest.mark.parametrize(
    ("instruction", "operation"),
    [
        ("截取 0:10 到 0:25", "trim"),
        ("裁剪00:05-00:20", "trim"),
        ("剪 10秒到25秒", "trim"),
        ("@Zacks 截取 0:02 到 0:05", "trim"),
        ("@zacks\u2005保留 0:03 到 0:18", "trim"),
        ("trim 0:10 to 0:25", "trim"),
        ("cut 10s-25s", "trim"),
        ("截取 10.5秒 到 12.5秒", "trim"),
        ("截取 1分10秒 到 1分20秒", "trim"),
        ("静音", "mute"),
        ("去原声", "mute"),
        ("@Zacks 去掉声音", "mute"),
        ("帮我把这个视频静音吧", "mute"),
        ("remove audio", "mute"),
        ("压缩一下", "compress"),
        ("压小一点", "compress"),
        ("减小体积", "compress"),
        ("compress", "compress"),
        ("2倍速", "speed"),
        ("0.5倍速", "speed"),
        ("慢放0.5倍", "speed"),
        ("1.5x", "speed"),
        ("加速2倍", "speed"),
        ("speed 1.5x", "speed"),
    ],
)
def test_intent_positive_cases(instruction: str, operation: str) -> None:
    plan = parse_local_fast_path_intent(instruction)
    assert plan is not None, instruction
    assert plan.operation == operation


def test_intent_trim_values_and_captions() -> None:
    plan = parse_local_fast_path_intent("截取 0:10 到 0:25")
    assert plan == LocalFastPathPlan("trim", start_seconds=10.0, end_seconds=25.0)
    assert plan.caption == "已帮你完成本地剪辑处理（截取 0:10–0:25），请查收。"
    assert parse_local_fast_path_intent("2倍速").caption == "已帮你调整为 2x 倍速，请查收。"
    assert parse_local_fast_path_intent("静音").caption == "已帮你去掉视频原声，请查收。"
    assert parse_local_fast_path_intent("压缩").caption == "已帮你压缩视频，请查收。"
    for plan in (
        parse_local_fast_path_intent("静音"),
        parse_local_fast_path_intent("压缩"),
        parse_local_fast_path_intent("2倍速"),
    ):
        assert "网球" not in plan.caption


@pytest.mark.parametrize(
    "instruction",
    [
        "",
        "   ",
        "@Zacks",
        "[视频]",
        "剪一个高光集锦",
        "帮我剪个朋友圈大片",
        "加字幕和配乐",
        "分析一下我的发球动作",
        "截取 0:10 到 0:25 然后加个炫酷转场和BGM",
        "静音并帮我挑精彩片段",
        "截取 0:25 到 0:10",
        "截取 0:10 到 0:10.2",
        "1倍速",
        "10倍速",
        "0.1x",
        "慢放2倍",
        "静音并压缩",
        "压缩成适合发的格式",
        "截取 0:10",
        "帮我看看",
        "自动剪辑",
        "剪辑一下",
    ],
)
def test_intent_negative_cases_go_to_astra(instruction: str) -> None:
    assert parse_local_fast_path_intent(instruction) is None, instruction


def test_atempo_chain_splits_outside_half_to_double() -> None:
    assert atempo_chain(0.25) == "atempo=0.5,atempo=0.5"
    assert atempo_chain(4.0) == "atempo=2,atempo=2"
    assert atempo_chain(1.5) == "atempo=1.5"
    assert atempo_chain(0.5) == "atempo=0.5"


# --------------------------------------------------------------------------- real ffmpeg


def _make_video(path: Path, *, seconds: float = 6.0, audio: bool = True, size: str = "640x360"):
    path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={size}:rate=30",
    ]
    if audio:
        command.extend(["-f", "lavfi", "-i", "sine=frequency=440"])
    command.extend(["-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast"])
    if audio:
        command.extend(["-c:a", "aac"])
    command.append(str(path))
    subprocess.run(command, check=True, timeout=120)
    return path


def _probe(path: Path, entries: str, *, select: str | None = None) -> str:
    command = ["ffprobe", "-v", "error"]
    if select:
        command.extend(["-select_streams", select])
    command.extend(["-show_entries", entries, "-of", "csv=p=0", str(path)])
    return subprocess.run(
        command, capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()


def _duration(path: Path) -> float:
    return float(_probe(path, "format=duration").splitlines()[0])


def _audio_streams(path: Path) -> list[str]:
    out = _probe(path, "stream=codec_type", select="a")
    return [line for line in out.splitlines() if line.strip()]


def _fast_dir_files(media: Path) -> list[Path]:
    directory = media / FAST_PATH_DIRNAME
    return sorted(directory.iterdir()) if directory.is_dir() else []


@pytest.fixture
def source_video(tmp_path: Path) -> Path:
    return _make_video(tmp_path / "media" / "source.mp4")


@needs_ffmpeg
def test_real_trim(tmp_path: Path, source_video: Path) -> None:
    processor = LocalFastPathProcessor(tmp_path / "media", LocalFastPathConfig(min_free_bytes=0))
    plan = parse_local_fast_path_intent("截取 0:01 到 0:03")
    result = processor.execute(source_video, plan, event_id="evt-trim")
    assert result.success, result.reason
    assert result.output_path is not None and result.output_path.stat().st_size > 0
    assert abs(_duration(result.output_path) - 2.0) < 0.35
    assert _audio_streams(result.output_path)
    assert not list((tmp_path / "media" / FAST_PATH_DIRNAME).glob("*.part.mp4"))


@needs_ffmpeg
def test_real_trim_start_beyond_duration_fails_cleanly(tmp_path: Path, source_video: Path) -> None:
    processor = LocalFastPathProcessor(tmp_path / "media", LocalFastPathConfig(min_free_bytes=0))
    plan = LocalFastPathPlan("trim", start_seconds=30.0, end_seconds=40.0)
    result = processor.execute(source_video, plan, event_id="evt-trim-bad")
    assert result.success is False
    assert result.reason == "trim_start_beyond_duration"
    assert _fast_dir_files(tmp_path / "media") == []


@needs_ffmpeg
def test_real_mute_removes_audio(tmp_path: Path, source_video: Path) -> None:
    processor = LocalFastPathProcessor(tmp_path / "media", LocalFastPathConfig(min_free_bytes=0))
    result = processor.execute(
        source_video, parse_local_fast_path_intent("去原声"), event_id="evt-mute"
    )
    assert result.success, result.reason
    assert result.output_path is not None and result.output_path.stat().st_size > 0
    assert _audio_streams(result.output_path) == []


@needs_ffmpeg
def test_real_compress(tmp_path: Path) -> None:
    source = _make_video(tmp_path / "media" / "big.mp4", seconds=4.0, size="1920x1080")
    # Make the source large enough that compression shrinks it.
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-qp",
            "0",
            "-c:a",
            "copy",
            str(tmp_path / "media" / "lossless.mp4"),
        ],
        check=True,
        timeout=120,
    )
    lossless = tmp_path / "media" / "lossless.mp4"
    processor = LocalFastPathProcessor(tmp_path / "media", LocalFastPathConfig(min_free_bytes=0))
    result = processor.execute(
        lossless, parse_local_fast_path_intent("压缩一下"), event_id="evt-compress"
    )
    assert result.success, result.reason
    assert result.output_path is not None
    assert 0 < result.output_path.stat().st_size < lossless.stat().st_size


@needs_ffmpeg
@pytest.mark.parametrize(("instruction", "factor"), [("2倍速", 2.0), ("0.5倍速", 0.5)])
def test_real_speed_changes_duration(
    tmp_path: Path, source_video: Path, instruction: str, factor: float
) -> None:
    processor = LocalFastPathProcessor(tmp_path / "media", LocalFastPathConfig(min_free_bytes=0))
    original = _duration(source_video)
    result = processor.execute(
        source_video, parse_local_fast_path_intent(instruction), event_id=f"evt-speed-{factor}"
    )
    assert result.success, result.reason
    assert result.output_path is not None
    assert abs(_duration(result.output_path) - original / factor) < 0.4
    assert _audio_streams(result.output_path)


@needs_ffmpeg
def test_real_speed_without_audio_stream(tmp_path: Path) -> None:
    source = _make_video(tmp_path / "media" / "silent.mp4", seconds=4.0, audio=False)
    processor = LocalFastPathProcessor(tmp_path / "media", LocalFastPathConfig(min_free_bytes=0))
    result = processor.execute(
        source, parse_local_fast_path_intent("2倍速"), event_id="evt-speed-silent"
    )
    assert result.success, result.reason
    assert abs(_duration(result.output_path) - 2.0) < 0.4


# --------------------------------------------------------------------------- safety


def test_disk_guard_skips_without_running_ffmpeg(tmp_path: Path) -> None:
    source = tmp_path / "media" / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"x" * 1024)
    calls: list[list[str]] = []

    def runner(command, **kwargs):
        calls.append(list(command))
        raise AssertionError("ffmpeg must not run when disk is low")

    processor = LocalFastPathProcessor(
        tmp_path / "media",
        LocalFastPathConfig(min_free_bytes=512 * MB),
        runner=runner,
        disk_usage=lambda _p: Usage(10 * MB, 9 * MB, 1 * MB),
    )
    result = processor.execute(source, LocalFastPathPlan("mute"), event_id="evt-disk")
    assert result.success is False
    assert result.reason == "disk_space_low"
    assert calls == []


def test_timeout_cleans_partial_files(tmp_path: Path) -> None:
    source = tmp_path / "media" / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"x" * 1024)

    def runner(command, **kwargs):
        if "ffprobe" in Path(command[0]).name:
            return subprocess.CompletedProcess(command, 0, b"6.0\n", b"")
        Path(command[-1]).write_bytes(b"partial")
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

    processor = LocalFastPathProcessor(
        tmp_path / "media",
        LocalFastPathConfig(min_free_bytes=0),
        runner=runner,
        which=lambda name: f"/usr/bin/{name}",
        disk_usage=lambda _p: Usage(10 * MB, 0, 9 * MB),
    )
    result = processor.execute(source, LocalFastPathPlan("mute"), event_id="evt-timeout")
    assert result.success is False
    assert result.reason == "ffmpeg_timeout"
    assert _fast_dir_files(tmp_path / "media") == []


def test_missing_ffmpeg_fails_cleanly(tmp_path: Path) -> None:
    source = tmp_path / "media" / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"x" * 1024)
    processor = LocalFastPathProcessor(
        tmp_path / "media", LocalFastPathConfig(min_free_bytes=0), which=lambda _n: None
    )
    result = processor.execute(source, LocalFastPathPlan("mute"), event_id="evt-nobin")
    assert result.success is False
    assert result.reason == "ffmpeg_unavailable"


# --------------------------------------------------------------------------- runtime integration


class _RecordingDrive:
    def __init__(self) -> None:
        self.uploads: list[Path] = []
        self.downloads: list[str] = []

    def upload(self, path: Path, *, remote_name: str = "", **kwargs) -> dict[str, str]:
        self.uploads.append(Path(path))
        if kwargs.get("on_session_uri") is not None:
            kwargs["on_session_uri"](None)
        return {"file_id": "fid-1", "web_view_link": "https://drive.example/fid-1"}

    def download(self, file_id: str, destination: Path, *, max_bytes: int) -> Path:
        self.downloads.append(file_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"drive-bytes")
        return destination


class _ReplySender:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": True, "sent_count": len(kwargs.get("messages") or [1])}

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


class _Surface:
    def __init__(self) -> None:
        self.inline_captions: list[str] = []
        self.videos = 0

    def open_chat(self, chat_name: str) -> bool:
        return True

    def send_album_video(self, expected_duration_seconds: int | None = None) -> None:
        self.videos += 1

    def send_text_in_open_chat(self, text: str) -> bool:
        self.inline_captions.append(text)
        return True

    def close(self) -> None:
        return None


def _build_runtime(tmp_path: Path, monkeypatch, **extra_env: str):
    _settings_env(tmp_path, monkeypatch, **extra_env)
    settings = load_settings()
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    settings.lock_dir.mkdir(parents=True, exist_ok=True)
    ledger = BridgeLedger(settings.ledger_path)
    drive = _RecordingDrive()
    reply_sender = _ReplySender()
    replies = ReplyService(ledger, reply_sender, "phone")
    surface = _Surface()
    native = NativeVideoSender(
        device_name="phone",
        phone_dir="/sdcard/DCIM/WeChatBridge",
        surface_factory=lambda: surface,
        pusher=lambda device, path, remote: remote,
        scanner=lambda device, remote: None,
        remover=lambda device, remote: None,
        mkdir=lambda device, remote: None,
        sleeper=lambda _delay: None,
        duration_reader=lambda _path: 3,
    )
    callbacks = VideoCallbackService(settings, ledger, drive=drive, sender=native, replies=replies)
    processor = LocalFastPathProcessor(
        settings.media_dir,
        LocalFastPathConfig(
            enabled=settings.local_fast_path_enabled,
            timeout_seconds=settings.local_fast_path_timeout_seconds,
            min_free_bytes=0,
        ),
    )
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=replies,
        drive=drive,
        callbacks=callbacks,
        local_fast_path=processor,
    )
    enqueued: list[dict] = []
    original = runtime.worker_queue.enqueue_task

    def spy(payload):
        enqueued.append(payload)
        return original(payload)

    runtime.worker_queue.enqueue_task = spy  # type: ignore[method-assign]
    return runtime, drive, surface, reply_sender, enqueued


def _record_video(
    runtime: BridgeRuntime,
    path: Path,
    event_id: str,
    *,
    instruction: str,
    chat_name: str = "Tt",
    sender: str = "Tt",
    is_group: bool = False,
    status: str = "pending_upload",
) -> None:
    runtime.ledger.record_inbound(
        {
            "event_id": event_id,
            "chat_name": chat_name,
            "sender": sender,
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2027-01-02T06:17:35Z",
            "local_file_path": str(path),
            "delivery_status": status,
            "fingerprint": event_id,
            "is_group": is_group,
        }
    )
    runtime.ledger.update_inbound(event_id, paired_text=instruction)
    runtime.leases.issue_for_admitted_video(runtime.ledger.get_inbound(event_id))


def _callbacks(runtime: BridgeRuntime) -> list[dict]:
    with runtime.ledger.connection() as database:
        rows = database.execute("SELECT * FROM video_callbacks").fetchall()
    return [dict(row) for row in rows]


@needs_ffmpeg
def test_runtime_fast_path_enqueues_local_callback_without_drive_or_astra(
    tmp_path: Path, monkeypatch
) -> None:
    runtime, drive, surface, reply_sender, enqueued = _build_runtime(tmp_path, monkeypatch)
    source = _make_video(tmp_path / "media" / "group.mp4")
    _record_video(
        runtime,
        source,
        "evt-group-1",
        instruction="@Zacks 截取 0:01 到 0:03",
        chat_name="Zacks网球群",
        sender="Alice",
        is_group=True,
    )

    runtime._upload_videos()

    inbound = runtime.ledger.get_inbound("evt-group-1")
    assert inbound["delivery_status"] == "delivered"
    assert inbound["last_error"] == "local_fast_path_done"
    assert drive.uploads == []
    rows = _callbacks(runtime)
    assert len(rows) == 1
    row = rows[0]
    assert row["idempotency_key"] == "local-fast-evt-group-1"
    assert row["file_id"] == "local:evt-group-1"
    assert row["status"] == "queued"
    assert row["caption"] == "已帮你完成本地剪辑处理（截取 0:01–0:03），请查收。"
    assert Path(row["local_file_path"]).is_file()
    assert _fast_dir_files(tmp_path / "media") == []

    # Webhook stage must not enqueue the video to Astra.
    runtime._deliver_webhooks()
    assert enqueued == []

    # Outbound dispatch sends the cached local file and never downloads from Drive.
    runtime.callbacks.dispatch_due()
    sent = runtime.ledger.get_video_callback("local-fast-evt-group-1")
    assert sent["status"] == "sent", sent["last_error"]
    assert drive.downloads == []
    assert surface.videos == 1
    captions = surface.inline_captions + [
        m for call in reply_sender.calls for m in (call.get("messages") or [])
    ]
    assert any(text.startswith("@Alice ") for text in captions), captions
    assert not Path(row["local_file_path"]).exists()

    # Re-running upload does nothing (already delivered).
    runtime._upload_videos()
    assert len(_callbacks(runtime)) == 1


@needs_ffmpeg
def test_runtime_semantic_instruction_goes_to_drive_and_astra(tmp_path: Path, monkeypatch) -> None:
    runtime, drive, _surface, _reply, enqueued = _build_runtime(tmp_path, monkeypatch)
    source = _make_video(tmp_path / "media" / "semantic.mp4", seconds=2.0)
    _record_video(runtime, source, "evt-semantic", instruction="剪一个高光集锦")
    runtime._upload_videos()
    assert len(drive.uploads) == 1
    assert _callbacks(runtime) == []
    runtime._deliver_webhooks()
    assert len(enqueued) == 1


@needs_ffmpeg
def test_runtime_disabled_flag_routes_to_astra_and_healthz(tmp_path: Path, monkeypatch) -> None:
    runtime, drive, _surface, _reply, enqueued = _build_runtime(
        tmp_path, monkeypatch, WECHAT_BRIDGE_LOCAL_FAST_PATH_ENABLED="false"
    )
    assert runtime.settings.local_fast_path_enabled is False
    monkeypatch.setattr(bridge_app, "RUNTIME", runtime)
    monkeypatch.setattr(bridge_app, "WORKER_QUEUE", runtime.worker_queue)
    client = TestClient(bridge_app.app)
    assert client.get("/healthz").json()["local_fast_path_enabled"] is False

    source = _make_video(tmp_path / "media" / "disabled.mp4", seconds=2.0)
    _record_video(runtime, source, "evt-disabled", instruction="静音")
    runtime._upload_videos()
    assert len(drive.uploads) == 1
    assert _callbacks(runtime) == []
    runtime._deliver_webhooks()
    assert len(enqueued) == 1


def test_healthz_default_enabled(tmp_path: Path, monkeypatch) -> None:
    runtime, *_ = _build_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge_app, "RUNTIME", runtime)
    monkeypatch.setattr(bridge_app, "WORKER_QUEUE", runtime.worker_queue)
    body = TestClient(bridge_app.app).get("/healthz").json()
    assert body["local_fast_path_enabled"] is True
    assert runtime.settings.local_fast_path_timeout_seconds == 120.0
    assert runtime.settings.local_fast_path_min_free_bytes == 512 * MB


@needs_ffmpeg
def test_runtime_disk_low_falls_back_to_drive_and_astra(tmp_path: Path, monkeypatch) -> None:
    runtime, drive, _surface, _reply, enqueued = _build_runtime(tmp_path, monkeypatch)
    runtime.local_fast_path._disk_usage = lambda _p: Usage(10 * MB, 9 * MB, 1 * MB)
    runtime.local_fast_path.config = LocalFastPathConfig(min_free_bytes=512 * MB)
    source = _make_video(tmp_path / "media" / "disk.mp4", seconds=2.0)
    _record_video(runtime, source, "evt-disk", instruction="静音")
    runtime._upload_videos()
    assert len(drive.uploads) == 1
    assert _callbacks(runtime) == []
    assert _fast_dir_files(tmp_path / "media") == []
    runtime._deliver_webhooks()
    assert len(enqueued) == 1


@needs_ffmpeg
def test_runtime_ffmpeg_failure_falls_back_and_cleans(tmp_path: Path, monkeypatch) -> None:
    runtime, drive, _surface, _reply, enqueued = _build_runtime(tmp_path, monkeypatch)
    real_runner = subprocess.run

    def failing(command, **kwargs):
        if "ffprobe" in Path(command[0]).name:
            return real_runner(command, **kwargs)
        Path(command[-1]).write_bytes(b"partial")
        return subprocess.CompletedProcess(command, 1, b"", b"boom")

    runtime.local_fast_path._runner = failing
    source = _make_video(tmp_path / "media" / "fail.mp4", seconds=2.0)
    _record_video(runtime, source, "evt-fail", instruction="压缩一下")
    runtime._upload_videos()
    assert len(drive.uploads) == 1
    assert _callbacks(runtime) == []
    assert _fast_dir_files(tmp_path / "media") == []
    runtime._deliver_webhooks()
    assert len(enqueued) == 1


@needs_ffmpeg
def test_runtime_invalid_trim_beyond_duration_falls_back(tmp_path: Path, monkeypatch) -> None:
    runtime, drive, _surface, _reply, enqueued = _build_runtime(tmp_path, monkeypatch)
    source = _make_video(tmp_path / "media" / "short.mp4", seconds=2.0)
    _record_video(runtime, source, "evt-range", instruction="截取 0:30 到 0:40")
    runtime._upload_videos()
    assert len(drive.uploads) == 1
    assert _callbacks(runtime) == []
    assert _fast_dir_files(tmp_path / "media") == []
    runtime._deliver_webhooks()
    assert len(enqueued) == 1


@needs_ffmpeg
def test_runtime_drive_disabled_webhook_stage_uses_fast_path(tmp_path: Path, monkeypatch) -> None:
    runtime, drive, _surface, _reply, enqueued = _build_runtime(tmp_path, monkeypatch)
    source = _make_video(tmp_path / "media" / "nodrive.mp4", seconds=3.0)
    _record_video(runtime, source, "evt-nodrive", instruction="去掉声音", status="pending_webhook")
    runtime._deliver_webhooks()
    assert enqueued == []
    assert drive.uploads == []
    inbound = runtime.ledger.get_inbound("evt-nodrive")
    assert inbound["delivery_status"] == "delivered"
    rows = _callbacks(runtime)
    assert len(rows) == 1 and rows[0]["idempotency_key"] == "local-fast-evt-nodrive"


def test_local_callback_missing_file_never_calls_drive(tmp_path: Path, monkeypatch) -> None:
    runtime, drive, _surface, _reply, _enqueued = _build_runtime(tmp_path, monkeypatch)
    status, _payload = runtime.callbacks.enqueue_local_video(
        receiver="Tt",
        local_path=tmp_path / "missing.mp4",
        event_id="evt-missing",
        caption="已帮你压缩视频，请查收。",
        sender="Tt",
    )
    assert status == 500
    row = runtime.ledger.get_video_callback("local-fast-evt-missing")
    assert row["status"] == "failed"
    assert drive.downloads == []


def test_cleanup_media_removes_orphan_fast_path_files_but_keeps_active(
    tmp_path: Path, monkeypatch
) -> None:
    runtime, *_ = _build_runtime(tmp_path, monkeypatch)
    directory = tmp_path / "media" / FAST_PATH_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    orphan = directory / "orphan.part.mp4"
    active = directory / "active.part.mp4"
    orphan.write_bytes(b"x")
    active.write_bytes(b"y")
    runtime.local_fast_path.protect(active)
    runtime.cleanup_media()
    assert not orphan.exists()
    assert active.exists()
