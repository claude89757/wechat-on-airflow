"""Video export waits for a new Huawei media file and Drive upload can retry."""

from pathlib import Path

from wechat_bridge.drive import DriveUploadError, upload_with_retry
from wechat_bridge.video_export import export_video, newest_new_video


def test_newest_new_video_ignores_previous_files():
    before = {"/sdcard/Movies/WeiXin/old.mp4"}
    after = before | {"/sdcard/Movies/WeiXin/new.mp4"}
    assert newest_new_video(before, after) == "/sdcard/Movies/WeiXin/new.mp4"


def test_export_video_pulls_new_file(tmp_path):
    listings = [
        ["/sdcard/Movies/WeiXin/old.mp4"],
        ["/sdcard/Movies/WeiXin/old.mp4"],
        ["/sdcard/Movies/WeiXin/old.mp4", "/sdcard/Movies/WeiXin/clip.mp4"],
    ]

    def lister(_device, _remote):
        return (
            listings.pop(0)
            if listings
            else [
                "/sdcard/Movies/WeiXin/old.mp4",
                "/sdcard/Movies/WeiXin/clip.mp4",
            ]
        )

    def puller(_device, remote, local: Path):
        local.write_bytes(b"fake-video")
        return local

    saved = {"called": False}

    def save_video():
        saved["called"] = True

    path = export_video(
        device_name="phone",
        media_paths=("/sdcard/Movies/WeiXin",),
        destination_dir=tmp_path,
        event_id="abc123",
        timeout_seconds=3,
        save_video=save_video,
        sleeper=lambda _delay: None,
        lister=lister,
        puller=puller,
    )
    assert saved["called"] is True
    assert path.name == "abc123.mp4"
    assert path.read_bytes() == b"fake-video"


class FlakyDrive:
    def __init__(self):
        self.calls = 0

    def upload(self, local_path):
        self.calls += 1
        if self.calls < 3:
            raise DriveUploadError("drive_upload_unavailable", retryable=True)
        return {"file_id": "file-1", "web_view_link": "https://drive.google.com/file/d/file-1/view"}


def test_drive_upload_retries_transient_errors(tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    client = FlakyDrive()
    sleeps = []
    result = upload_with_retry(client, video, attempts=4, sleeper=sleeps.append)
    assert result["file_id"] == "file-1"
    assert client.calls == 3
    assert sleeps == [1.0, 2.0]
