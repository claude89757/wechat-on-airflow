"""P1-A: inbound video ffmpeg pre-compression and media transfer abstraction."""

from __future__ import annotations

import shutil
import subprocess
from collections import namedtuple
from pathlib import Path

import pytest

from wechat_bridge.drive import DriveDownloadError, DriveUploadError
from wechat_bridge.media_transfer import (
    GoogleDriveMediaTransfer,
    MediaTransferBackend,
    MediaTransferRouter,
    UploadedMedia,
    build_media_transfer,
)
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings, load_settings
from wechat_bridge.video_callback import VideoCallbackService
from wechat_bridge.video_precompress import (
    PRECOMPRESS_DIRNAME,
    PrecompressConfig,
    VideoPrecompressor,
    build_ffmpeg_command,
    cleanup_stale_precompress_files,
)

Usage = namedtuple("Usage", "total used free")
MB = 1024 * 1024


def _settings(tmp_path: Path, **overrides) -> BridgeSettings:
    values = dict(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
        group_prefixes=(),
        self_display_names=("Zacks",),
        mention_names=("Zacks",),
        group_video_pair_window_seconds=180,
        ledger_path=tmp_path / "ledger.sqlite3",
        worker_queue_path=tmp_path / "worker_queue.sqlite3",
        media_dir=tmp_path / "media",
        lock_dir=tmp_path / "locks",
        sender_url="http://127.0.0.1:7001/v1/wechat/send",
        reply_token="reply-token",
        webhook_url="",
        webhook_secret="",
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
        companion_enabled=False,
        companion_fallback_enabled=False,
    )
    values.update(overrides)
    return BridgeSettings(**values)


def _sparse(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.truncate(size)
    return path


def _which_all(name: str) -> str | None:
    return {"ffmpeg": "/usr/bin/ffmpeg", "nice": "/usr/bin/nice"}.get(name)


def _plenty(_path: Path) -> Usage:
    return Usage(100 * MB * 1024, 0, 50 * 1024 * MB)


class _FakeRunner:
    """Simulates ffmpeg writing its output file (last argv element)."""

    def __init__(
        self,
        *,
        output_bytes: int | None = 1 * MB,
        returncode: int = 0,
        raises: Exception | None = None,
    ):
        self.output_bytes = output_bytes
        self.returncode = returncode
        self.raises = raises
        self.commands: list[list[str]] = []
        self.timeouts: list[float] = []

    def __call__(self, command, **kwargs):
        self.commands.append(list(command))
        self.timeouts.append(kwargs.get("timeout"))
        if self.output_bytes is not None:
            Path(command[-1]).write_bytes(b"c" * self.output_bytes)
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(command, self.returncode, b"", b"boom")


def _precompressor(tmp_path: Path, runner, **kwargs) -> VideoPrecompressor:
    config = kwargs.pop("config", PrecompressConfig(min_bytes=1 * MB, min_free_bytes=0))
    kwargs.setdefault("which", _which_all)
    kwargs.setdefault("disk_usage", _plenty)
    return VideoPrecompressor(tmp_path / "media", config, runner=runner, **kwargs)


def _temp_files(tmp_path: Path) -> list[Path]:
    directory = tmp_path / "media" / PRECOMPRESS_DIRNAME
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.is_file())


# --------------------------------------------------------------------------- settings


def test_settings_defaults_and_env_overrides(monkeypatch) -> None:
    for name in (
        "WECHAT_BRIDGE_VIDEO_PRECOMPRESS_ENABLED",
        "WECHAT_BRIDGE_VIDEO_PRECOMPRESS_MIN_BYTES",
        "WECHAT_BRIDGE_VIDEO_PRECOMPRESS_TIMEOUT_SECONDS",
        "WECHAT_BRIDGE_VIDEO_PRECOMPRESS_MIN_FREE_BYTES",
        "WECHAT_BRIDGE_MEDIA_STORAGE_BACKEND",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings()
    assert settings.video_precompress_enabled is True
    assert settings.video_precompress_min_bytes == 5 * MB
    assert settings.video_precompress_timeout_seconds == 180.0
    assert settings.video_precompress_min_free_bytes == 512 * MB
    assert settings.media_storage_backend == "drive"

    monkeypatch.setenv("WECHAT_BRIDGE_VIDEO_PRECOMPRESS_ENABLED", "false")
    monkeypatch.setenv("WECHAT_BRIDGE_VIDEO_PRECOMPRESS_MIN_BYTES", str(6 * MB))
    monkeypatch.setenv("WECHAT_BRIDGE_VIDEO_PRECOMPRESS_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("WECHAT_BRIDGE_VIDEO_PRECOMPRESS_MIN_FREE_BYTES", str(256 * MB))
    monkeypatch.setenv("WECHAT_BRIDGE_MEDIA_STORAGE_BACKEND", "R2")
    settings = load_settings()
    assert settings.video_precompress_enabled is False
    assert settings.video_precompress_min_bytes == 6 * MB
    assert settings.video_precompress_timeout_seconds == 90.0
    assert settings.video_precompress_min_free_bytes == 256 * MB
    assert settings.media_storage_backend == "r2"


def test_ffmpeg_command_uses_nice_and_requested_flags() -> None:
    command = build_ffmpeg_command("ffmpeg", Path("a.mp4"), Path("b.mp4"), nice="nice")
    assert command[:3] == ["nice", "-n", "10"]
    joined = " ".join(command)
    for flag in ("libx264", "ultrafast", "-crf 28", "-threads 2", "-r 30", "+faststart"):
        assert flag in joined
    assert "-c:a aac -b:a 96k" in joined
    assert "force_divisible_by=2" in joined
    assert build_ffmpeg_command("ffmpeg", Path("a.mp4"), Path("b.mp4"))[0] == "ffmpeg"


# --------------------------------------------------------------------------- precompress unit


def test_precompress_happy_path_and_cleanup(tmp_path: Path) -> None:
    source = _sparse(tmp_path / "media" / "in.mp4", 10 * MB)
    runner = _FakeRunner(output_bytes=2 * MB)
    pre = _precompressor(
        tmp_path, runner, config=PrecompressConfig(min_bytes=MB, timeout_seconds=77)
    )
    prepared = pre.prepare(source, event_id="evt-happy")
    assert prepared.compressed is True
    assert prepared.reason == "compressed"
    assert prepared.upload_path != source
    assert prepared.upload_path.parent.name == PRECOMPRESS_DIRNAME
    assert prepared.upload_bytes == 2 * MB
    assert prepared.original_bytes == 10 * MB
    assert runner.commands[0][:3] == ["/usr/bin/nice", "-n", "10"]
    assert runner.timeouts == [77.0]
    assert _temp_files(tmp_path) == [prepared.upload_path]
    assert pre.active_paths()
    prepared.cleanup()
    prepared.cleanup()
    assert _temp_files(tmp_path) == []
    assert not pre.active_paths()
    assert source.is_file()


def test_precompress_falls_back_to_ffmpeg_without_nice(tmp_path: Path) -> None:
    source = _sparse(tmp_path / "media" / "in.mp4", 10 * MB)
    runner = _FakeRunner(output_bytes=2 * MB)
    pre = _precompressor(
        tmp_path, runner, which=lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None
    )
    prepared = pre.prepare(source, event_id="evt-nonice")
    assert prepared.compressed
    assert runner.commands[0][0] == "/usr/bin/ffmpeg"
    prepared.cleanup()


def test_precompress_skips_below_threshold(tmp_path: Path) -> None:
    source = _sparse(tmp_path / "media" / "small.mp4", 2 * MB)
    runner = _FakeRunner()
    pre = _precompressor(tmp_path, runner, config=PrecompressConfig(min_bytes=5 * MB))
    prepared = pre.prepare(source, event_id="evt-small")
    assert prepared.compressed is False
    assert prepared.reason == "below_min_bytes"
    assert prepared.upload_path == source
    assert runner.commands == []


def test_precompress_skips_when_disabled(tmp_path: Path) -> None:
    source = _sparse(tmp_path / "media" / "big.mp4", 8 * MB)
    runner = _FakeRunner()
    pre = _precompressor(tmp_path, runner, config=PrecompressConfig(enabled=False, min_bytes=MB))
    prepared = pre.prepare(source, event_id="evt-off")
    assert prepared.reason == "disabled"
    assert prepared.upload_path == source
    assert runner.commands == []


def test_precompress_skips_when_ffmpeg_missing(tmp_path: Path) -> None:
    source = _sparse(tmp_path / "media" / "big.mp4", 8 * MB)
    runner = _FakeRunner()
    pre = _precompressor(tmp_path, runner, which=lambda _name: None)
    prepared = pre.prepare(source, event_id="evt-noffmpeg")
    assert prepared.reason == "ffmpeg_unavailable"
    assert prepared.upload_path == source
    assert runner.commands == []


@pytest.mark.parametrize(
    ("src_mb", "free_mb", "min_free_mb", "expect_skip"),
    [
        (10, 300, 512, True),  # below 512 MiB floor
        (400, 700, 512, True),  # below src_size * 2 = 800 MiB
        (10, 600, 512, False),
        (400, 900, 512, False),
    ],
)
def test_precompress_disk_guard(
    tmp_path: Path, src_mb: int, free_mb: int, min_free_mb: int, expect_skip: bool, caplog
) -> None:
    source = _sparse(tmp_path / "media" / "big.mp4", src_mb * MB)
    runner = _FakeRunner(output_bytes=1 * MB)
    pre = _precompressor(
        tmp_path,
        runner,
        config=PrecompressConfig(min_bytes=MB, min_free_bytes=min_free_mb * MB),
        disk_usage=lambda _p: Usage(0, 0, free_mb * MB),
    )
    prepared = pre.prepare(source, event_id="evt-disk")
    if expect_skip:
        assert prepared.reason == "disk_space_low"
        assert prepared.upload_path == source
        assert runner.commands == []
        assert "low disk space" in caplog.text
    else:
        assert prepared.compressed is True
    prepared.cleanup()


@pytest.mark.parametrize(
    ("runner_kwargs", "reason"),
    [
        ({"returncode": 1, "output_bytes": 1 * MB}, "ffmpeg_failed"),
        (
            {"raises": subprocess.TimeoutExpired(cmd="ffmpeg", timeout=1), "output_bytes": MB},
            "ffmpeg_timeout",
        ),
        ({"raises": OSError("exec failed"), "output_bytes": None}, "ffmpeg_error"),
        ({"output_bytes": None}, "output_missing_or_empty"),
        ({"output_bytes": 0}, "output_missing_or_empty"),
        ({"output_bytes": 9 * MB}, "insufficient_size_gain"),
        ({"output_bytes": 10 * MB}, "insufficient_size_gain"),
    ],
)
def test_precompress_falls_back_to_original_and_cleans_temp(
    tmp_path: Path, runner_kwargs: dict, reason: str
) -> None:
    source = _sparse(tmp_path / "media" / "big.mp4", 10 * MB)
    runner = _FakeRunner(**runner_kwargs)
    pre = _precompressor(tmp_path, runner)
    prepared = pre.prepare(source, event_id="evt-fail")
    assert prepared.compressed is False
    assert prepared.reason == reason
    assert prepared.upload_path == source
    assert _temp_files(tmp_path) == []
    assert not pre.active_paths()
    assert source.stat().st_size == 10 * MB


def test_stale_precompress_cleanup_keeps_active(tmp_path: Path) -> None:
    media = tmp_path / "media"
    directory = media / PRECOMPRESS_DIRNAME
    directory.mkdir(parents=True)
    orphan = directory / "old.precompress.mp4"
    partial = directory / "half.precompress.part.mp4"
    active = directory / "live.precompress.mp4"
    beside = media / "legacy.precompress.mp4"
    keep = media / "original.mp4"
    for path in (orphan, partial, active, beside, keep):
        path.write_bytes(b"x")
    deleted = cleanup_stale_precompress_files(media, protected_paths={active})
    assert set(deleted) == {orphan, partial, beside}
    assert active.is_file() and keep.is_file()


def test_runtime_cleanup_media_removes_orphan_precompress_files(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime = BridgeRuntime(settings, drive=_RecordingDrive())
    directory = settings.media_dir / PRECOMPRESS_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    orphan = directory / "crashed.precompress.mp4"
    orphan.write_bytes(b"x" * 10)
    deleted = runtime.cleanup_media()
    assert orphan in deleted
    assert not orphan.exists()


# --------------------------------------------------------------------------- runtime integration


class _RecordingDrive:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.uploads: list[dict] = []

    def upload(self, path: Path, *, remote_name: str = "", **kwargs) -> dict[str, str]:
        self.uploads.append(
            {
                "path": Path(path),
                "size": Path(path).stat().st_size,
                "remote_name": remote_name,
                "session_uri": kwargs.get("session_uri"),
                "has_session_cb": kwargs.get("on_session_uri") is not None,
                "exists_during_upload": Path(path).is_file(),
            }
        )
        if kwargs.get("on_session_uri") is not None:
            kwargs["on_session_uri"]("https://upload.example.invalid/s")
        if self.fail:
            raise DriveUploadError("drive_upload_unavailable", retryable=True)
        return {"file_id": "fid-1", "web_view_link": "https://drive.google.com/file/d/fid-1/view"}


def _record_pending_video(runtime: BridgeRuntime, path: Path, event_id: str, **extra) -> None:
    session_uri = extra.pop("drive_upload_session_uri", None)
    runtime.ledger.record_inbound(
        {
            "event_id": event_id,
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": "2027-01-02T06:17:35Z",
            "local_file_path": str(path),
            "delivery_status": "pending_upload",
            "fingerprint": event_id,
            **extra,
        }
    )
    if session_uri:
        runtime.ledger.update_inbound(event_id, drive_upload_session_uri=session_uri)


def _runtime_with_fake_precompress(tmp_path: Path, drive, runner, **settings_overrides):
    settings = _settings(tmp_path, **settings_overrides)
    pre = VideoPrecompressor(
        settings.media_dir,
        PrecompressConfig(min_bytes=5 * MB, min_free_bytes=0),
        runner=runner,
        which=_which_all,
        disk_usage=_plenty,
    )
    runtime = BridgeRuntime(settings, drive=drive, precompressor=pre)
    return settings, runtime


def test_runtime_uploads_compressed_file_and_deletes_temp(tmp_path: Path, caplog) -> None:
    drive = _RecordingDrive()
    runner = _FakeRunner(output_bytes=3 * MB)
    settings, runtime = _runtime_with_fake_precompress(tmp_path, drive, runner)
    source = _sparse(settings.media_dir / "big.mp4", 12 * MB)
    _record_pending_video(
        runtime,
        source,
        "evt-runtime-ok",
        drive_upload_session_uri="https://upload.example.invalid/old-original-session",
    )
    caplog.set_level("INFO")
    runtime._upload_videos()

    assert len(drive.uploads) == 1
    call = drive.uploads[0]
    assert call["size"] == 3 * MB
    assert call["path"].parent.name == PRECOMPRESS_DIRNAME
    assert call["exists_during_upload"] is True
    # Compressed uploads never resume or persist a Drive session.
    assert call["session_uri"] is None
    row = runtime.ledger.get_inbound("evt-runtime-ok")
    assert row["delivery_status"] in {"pending_webhook", "delivered"}
    assert row["google_drive_file_id"] == "fid-1"
    assert _temp_files(tmp_path) == []
    assert source.is_file()
    assert "video precompress event_id=evt-runtime" in caplog.text
    assert "compressed=True" in caplog.text


def test_runtime_upload_failure_still_deletes_temp(tmp_path: Path) -> None:
    drive = _RecordingDrive(fail=True)
    runner = _FakeRunner(output_bytes=3 * MB)
    settings, runtime = _runtime_with_fake_precompress(tmp_path, drive, runner)
    source = _sparse(settings.media_dir / "big.mp4", 12 * MB)
    _record_pending_video(runtime, source, "evt-runtime-fail")
    runtime._upload_videos()
    assert drive.uploads and drive.uploads[0]["size"] == 3 * MB
    row = runtime.ledger.get_inbound("evt-runtime-fail")
    assert row["delivery_status"] == "pending_upload"
    assert row["drive_upload_session_uri"] in (None, "")
    assert _temp_files(tmp_path) == []


def test_runtime_ffmpeg_failure_uploads_original(tmp_path: Path) -> None:
    drive = _RecordingDrive()
    runner = _FakeRunner(returncode=1, output_bytes=1 * MB)
    settings, runtime = _runtime_with_fake_precompress(tmp_path, drive, runner)
    source = _sparse(settings.media_dir / "big.mp4", 12 * MB)
    _record_pending_video(
        runtime,
        source,
        "evt-runtime-fallback",
        drive_upload_session_uri="https://upload.example.invalid/resume-me",
    )
    runtime._upload_videos()
    assert len(drive.uploads) == 1
    assert drive.uploads[0]["path"] == source
    assert drive.uploads[0]["size"] == 12 * MB
    # Original-file uploads keep resumable session behaviour.
    assert drive.uploads[0]["session_uri"] == "https://upload.example.invalid/resume-me"
    assert _temp_files(tmp_path) == []
    row = runtime.ledger.get_inbound("evt-runtime-fallback")
    assert row["google_drive_file_id"] == "fid-1"


def test_runtime_small_video_uploads_original_without_ffmpeg(tmp_path: Path) -> None:
    drive = _RecordingDrive()
    runner = _FakeRunner()
    settings, runtime = _runtime_with_fake_precompress(tmp_path, drive, runner)
    source = settings.media_dir / "small.mp4"
    source.write_bytes(b"tiny")
    _record_pending_video(runtime, source, "evt-runtime-small")
    runtime._upload_videos()
    assert runner.commands == []
    assert drive.uploads[0]["path"] == source


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_real_ffmpeg_precompress_reduces_size(tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir(parents=True)
    source = media / "real.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1920x1080:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "4",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-qp",
            "0",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        timeout=120,
    )
    pre = VideoPrecompressor(media, PrecompressConfig(min_bytes=1, min_free_bytes=0))
    prepared = pre.prepare(source, event_id="evt-real")
    assert prepared.compressed is True, prepared.reason
    assert prepared.upload_bytes < prepared.original_bytes * 0.9
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height",
            "-of",
            "csv=p=0",
            str(prepared.upload_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "h264" in probe.stdout
    assert "1280,720" in probe.stdout
    assert "aac" in probe.stdout
    prepared.cleanup()
    assert _temp_files(tmp_path) == []


# --------------------------------------------------------------------------- media transfer


class _FakeDriveClient:
    def __init__(
        self, *, upload_error: Exception | None = None, download_error: Exception | None = None
    ):
        self.upload_error = upload_error
        self.download_error = download_error
        self.upload_calls: list[dict] = []
        self.download_calls: list[str] = []

    def upload(self, path: Path, *, remote_name: str | None = None, **kwargs):
        self.upload_calls.append({"path": Path(path), "remote_name": remote_name, **kwargs})
        if self.upload_error is not None:
            raise self.upload_error
        return {"file_id": "drive-1", "web_view_link": "https://drive/drive-1"}

    def download(self, file_id: str, destination: Path, *, max_bytes: int) -> Path:
        self.download_calls.append(file_id)
        if self.download_error is not None:
            raise self.download_error
        Path(destination).write_bytes(b"drive-bytes")
        return Path(destination)


class _MemoryBackend:
    def __init__(self, name: str, *, configured: bool = True, fail: bool = False):
        self.name = name
        self.configured = configured
        self.fail = fail
        self.uploads = 0
        self.downloads = 0

    def is_configured(self) -> bool:
        return self.configured

    def upload_video(self, local_path, *, remote_name=None, session_uri=None, on_session_uri=None):
        self.uploads += 1
        if self.fail:
            raise RuntimeError(f"{self.name}_upload_failed")
        return UploadedMedia(
            file_id=f"{self.name}-id",
            web_view_link=f"https://{self.name}/obj",
            storage_backend=self.name,
            object_key=f"videos/{self.name}",
        )

    def download_video(self, file_id, destination, *, max_bytes):
        self.downloads += 1
        if self.fail:
            raise RuntimeError(f"{self.name}_download_failed")
        Path(destination).write_bytes(self.name.encode())
        return Path(destination)


def test_google_drive_adapter_is_compatible(tmp_path: Path) -> None:
    client = _FakeDriveClient()
    adapter = GoogleDriveMediaTransfer(client)
    assert isinstance(adapter, MediaTransferBackend)
    assert adapter.name == "drive"
    assert adapter.is_configured()
    video = tmp_path / "v.mp4"
    video.write_bytes(b"abc")
    uploaded = adapter.upload_video(video, remote_name="remote.mp4")
    assert uploaded.file_id == "drive-1"
    assert uploaded.web_view_link == "https://drive/drive-1"
    assert uploaded.storage_backend == "drive"
    assert uploaded.as_drive_result() == {
        "file_id": "drive-1",
        "web_view_link": "https://drive/drive-1",
    }
    # Narrow test double signature: no session kwargs forwarded when unused.
    assert "session_uri" not in client.upload_calls[0]

    saved: list = []
    adapter.upload_video_with_retry(
        video, attempts=2, remote_name="r.mp4", session_uri="uri-1", on_session_uri=saved.append
    )
    assert client.upload_calls[-1]["session_uri"] == "uri-1"

    dest = adapter.download_video("drive-1", tmp_path / "out.mp4", max_bytes=100)
    assert dest.read_bytes() == b"drive-bytes"
    assert GoogleDriveMediaTransfer(None).is_configured() is False


def test_router_primary_success_does_not_touch_fallback(tmp_path: Path) -> None:
    primary = _MemoryBackend("r2")
    drive = GoogleDriveMediaTransfer(_FakeDriveClient())
    router = MediaTransferRouter(primary, [drive])
    assert isinstance(router, MediaTransferBackend)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"abc")
    uploaded = router.upload_video(video, remote_name="x.mp4")
    assert uploaded.storage_backend == "r2"
    assert uploaded.object_key == "videos/r2"
    dest = router.download_video("r2-id", tmp_path / "d.mp4", max_bytes=10)
    assert dest.read_bytes() == b"r2"


def test_router_falls_back_to_drive_on_primary_failure(tmp_path: Path) -> None:
    primary = _MemoryBackend("r2", fail=True)
    client = _FakeDriveClient()
    router = MediaTransferRouter(primary, [GoogleDriveMediaTransfer(client)])
    video = tmp_path / "v.mp4"
    video.write_bytes(b"abc")
    uploaded = router.upload_video_with_retry(video, attempts=2, remote_name="x.mp4")
    assert uploaded.storage_backend == "drive"
    assert uploaded.file_id == "drive-1"
    assert primary.uploads == 1
    dest = router.download_video("drive-1", tmp_path / "d.mp4", max_bytes=100)
    assert dest.read_bytes() == b"drive-bytes"
    assert client.download_calls == ["drive-1"]


def test_router_skips_unconfigured_primary_and_propagates_last_error(tmp_path: Path) -> None:
    primary = _MemoryBackend("r2", configured=False)
    client = _FakeDriveClient()
    router = MediaTransferRouter(primary, [GoogleDriveMediaTransfer(client)])
    video = tmp_path / "v.mp4"
    video.write_bytes(b"abc")
    assert router.upload_video(video).file_id == "drive-1"
    assert primary.uploads == 0

    failing_drive = _FakeDriveClient(
        upload_error=DriveUploadError("drive_upload_rejected", retryable=False)
    )
    router = MediaTransferRouter(
        _MemoryBackend("r2", fail=True), [GoogleDriveMediaTransfer(failing_drive)]
    )
    with pytest.raises(DriveUploadError):
        router.upload_video(video)


def test_build_media_transfer_defaults_and_unknown_backend() -> None:
    assert build_media_transfer(None) is None
    router = build_media_transfer(_FakeDriveClient())
    assert router is not None and router.name == "drive"
    # R2 requested but not registered -> Drive fallback.
    router = build_media_transfer(_FakeDriveClient(), backend="r2")
    assert router is not None and router.name == "drive"
    r2 = _MemoryBackend("r2")
    router = build_media_transfer(_FakeDriveClient(), backend="r2", extra_backends={"r2": r2})
    assert router is not None
    assert router.name == "r2"
    assert [b.name for b in router.backends] == ["r2", "drive"]


def test_runtime_accepts_injected_media_transfer(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    backend = _MemoryBackend("r2")
    runtime = BridgeRuntime(
        settings,
        media_transfer=MediaTransferRouter(backend),
        precompressor=VideoPrecompressor(settings.media_dir, PrecompressConfig(enabled=False)),
    )
    source = settings.media_dir / "v.mp4"
    source.write_bytes(b"video")
    _record_pending_video(runtime, source, "evt-injected")
    runtime._upload_videos()
    assert backend.uploads == 1
    row = runtime.ledger.get_inbound("evt-injected")
    assert row["google_drive_file_id"] == "r2-id"


def test_runtime_without_drive_keeps_legacy_transition(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime = BridgeRuntime(settings)
    assert runtime.drive is None
    source = settings.media_dir / "v.mp4"
    source.write_bytes(b"video")
    _record_pending_video(runtime, source, "evt-nodrive")
    runtime._upload_videos()
    row = runtime.ledger.get_inbound("evt-nodrive")
    assert row["delivery_status"] in {"pending_webhook", "delivered"}


class _StubSender:
    pass


class _StubReplies:
    pass


def _callback_row(service: VideoCallbackService, key: str) -> dict:
    service.enqueue(receiver="Tt", file_id="drive-1", filename="a.mp4", idempotency_key=key)
    return {"idempotency_key": key, "file_id": "drive-1", "filename": "a.mp4"}


def test_callback_download_routes_through_transfer_and_legacy_drive(tmp_path: Path) -> None:
    from wechat_bridge.ledger import BridgeLedger

    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    client = _FakeDriveClient()
    service = VideoCallbackService(
        settings, ledger, drive=client, sender=_StubSender(), replies=_StubReplies()
    )
    path = service._download(_callback_row(service, "k1"))
    assert path.read_bytes() == b"drive-bytes"
    path.unlink()

    # Legacy: drive assigned after construction still works.
    service.drive = None
    service.media_transfer = None
    with pytest.raises(DriveDownloadError):
        service._download(_callback_row(service, "k2"))
    service.drive = client
    path = service._download(_callback_row(service, "k3"))
    assert path.read_bytes() == b"drive-bytes"

    # Primary backend fails -> Drive fallback serves the callback download.
    router = MediaTransferRouter(
        _MemoryBackend("r2", fail=True), [GoogleDriveMediaTransfer(client)]
    )
    service = VideoCallbackService(
        settings,
        ledger,
        drive=client,
        sender=_StubSender(),
        replies=_StubReplies(),
        media_transfer=router,
    )
    path = service._download(_callback_row(service, "k4"))
    assert path.read_bytes() == b"drive-bytes"
