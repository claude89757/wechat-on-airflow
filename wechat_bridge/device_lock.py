"""Share the Sender phone flock. Tennis-court alerts keep priority."""

from __future__ import annotations

import fcntl
import logging
import os
import re
import time
from pathlib import Path

LOGGER = logging.getLogger(__name__)
DEVICE_NAME_PATTERN = re.compile(r"[A-Za-z0-9._:-]+")


class DeviceLock:
    """Non-blocking exclusive flock on `/run/wechat-device/device-<serial>.lock`."""

    def __init__(self, device_name: str, lock_dir: Path, *, owner: str = "wechat-bridge"):
        if not DEVICE_NAME_PATTERN.fullmatch(device_name):
            raise ValueError("invalid device name")
        self.device_name = device_name
        self.path = Path(lock_dir) / f"device-{device_name}.lock"
        self.owner = owner
        self.fd: int | None = None
        self.acquired_at = 0.0

    def acquire(self, timeout: float = 0) -> bool:
        if self.fd is not None:
            return True
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o660)
        if os.fstat(fd).st_uid == os.getuid():
            os.fchmod(fd, 0o660)
        deadline = time.monotonic() + max(timeout, 0)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        os.close(fd)
                        return False
                    time.sleep(0.05)
            os.ftruncate(fd, 0)
            os.write(fd, f"pid={os.getpid()} owner={self.owner}".encode())
            self.fd = fd
            self.acquired_at = time.monotonic()
            return True
        except BaseException:
            os.close(fd)
            raise

    def held_seconds(self) -> float:
        if self.fd is None:
            return 0.0
        return time.monotonic() - self.acquired_at

    def release(self) -> None:
        fd, self.fd = self.fd, None
        self.acquired_at = 0.0
        if fd is not None:
            os.close(fd)

    def __enter__(self) -> DeviceLock:
        if not self.acquire(timeout=0):
            raise BlockingIOError("phone is owned by another worker")
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def phone_busy(device_name: str, lock_dir: Path) -> bool:
    probe = DeviceLock(device_name, lock_dir, owner="wechat-bridge-probe")
    try:
        acquired = probe.acquire(timeout=0)
    except FileNotFoundError:
        LOGGER.warning("shared phone lock directory is unavailable")
        return True
    if acquired:
        probe.release()
        return False
    return True
