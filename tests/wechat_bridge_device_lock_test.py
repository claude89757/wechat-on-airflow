"""Reader lock uses the Sender flock and yields immediately when the phone is busy."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from wechat_bridge.device_lock import DeviceLock, phone_busy
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings


def test_bridge_lock_excludes_sender_lease_and_releases(tmp_path):
    env = {"WECHAT_DEVICE_LOCK_DIR": str(tmp_path)}
    with patch.dict(os.environ, env):
        lock = DeviceLock("phone", tmp_path)
        assert lock.acquire(timeout=0)
        code = (
            "from sender_agent.device_lease import DeviceLease; import sys; "
            "sys.exit(0 if DeviceLease('phone').acquire() else 7)"
        )
        busy = subprocess.run([sys.executable, "-c", code], check=False)
        assert busy.returncode == 7
        assert Path(lock.path).name == "device-phone.lock"
        lock.release()
        free = subprocess.run([sys.executable, "-c", code], check=False)
        assert free.returncode == 0


def test_reader_sweep_skips_when_sender_owns_phone(tmp_path):
    env = {
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_ALLOWLIST": "Zacks",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
    }
    with patch.dict(os.environ, env, clear=False):
        holder = DeviceLock("phone", tmp_path, owner="wechat-sender")
        assert holder.acquire(timeout=0)
        runtime = BridgeRuntime(load_settings())
        swept = {"called": False}

        def fail_sweep(*, deadline):
            swept["called"] = True
            raise AssertionError("reader must not sweep while the sender owns the phone")

        runtime.reader.sweep = fail_sweep  # type: ignore[method-assign]
        runtime._sweep_phone()
        holder.release()
        assert swept["called"] is False
        assert phone_busy("phone", tmp_path) is False


def test_zacks_lock_dir_alias_is_accepted(tmp_path, monkeypatch):
    monkeypatch.delenv("WECHAT_DEVICE_LOCK_DIR", raising=False)
    monkeypatch.setenv("ZACKS_DEVICE_LOCK_DIR", str(tmp_path))
    from wechat_bridge.settings import lock_directory

    assert lock_directory() == tmp_path
