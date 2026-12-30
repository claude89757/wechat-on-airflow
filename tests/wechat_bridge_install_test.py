"""Isolated installer and systemd unit never touch the live Sender checkout."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts/install_wechat_bridge.sh"
UNIT = ROOT / "deploy/systemd/wechat-bridge.service"
SENDER_UNIT = ROOT / "deploy/systemd/wechat-sender.service"
REQUIREMENTS = ROOT / "wechat_bridge/requirements.txt"
PYPROJECT = ROOT / "pyproject.toml"


def test_systemd_unit_uses_isolated_paths_and_load_credential():
    unit = UNIT.read_text(encoding="utf-8")
    sender = SENDER_UNIT.read_text(encoding="utf-8")
    assert "WorkingDirectory=/opt/wechat-bridge/current" in unit
    assert "ExecStart=/opt/wechat-bridge-venv/bin/python -m wechat_bridge" in unit
    assert "LoadCredential=google-drive.json:/etc/wechat-bridge/google-drive.json" in unit
    assert "/opt/wechat-on-airflow" not in unit
    assert "User=wechat-sender" in unit
    assert "EnvironmentFile=/etc/wechat-bridge/bridge.env" in unit
    assert "WorkingDirectory=/opt/wechat-on-airflow" in sender
    assert "POST /v1/wechat/send" not in unit


def test_installer_is_isolated_and_supports_stage_only_and_dry_run():
    installer = INSTALLER.read_text(encoding="utf-8")
    assert "APPLY=false" in installer
    assert "--no-start" in installer
    assert "--install-dir" in installer
    assert "/opt/wechat-bridge-releases" in installer
    assert (
        "/opt/wechat-bridge/current" in installer
        or 'CURRENT_LINK="$INSTALL_DIR/current"' in installer
    )
    assert "/opt/wechat-on-airflow" in installer
    assert "must not use the live wechat-sender directory" in installer
    assert 'git -C "$INSTALL_DIR" checkout' not in installer
    assert "checkout --detach" not in installer
    assert "wechat_bridge/requirements.txt" in installer
    assert "python3.11" in installer
    assert "/etc/wechat-bridge/google-drive.json" in installer
    assert (
        '[[ -f "$ENV_FILE" ]] || fail "missing environment file"'
        not in installer.split('if [[ "$APPLY" != true ]]')[0]
    )


def test_dry_run_does_not_require_env_file_or_live_sender_checkout(tmp_path):
    env = os.environ.copy()
    env.update(
        {
            "WECHAT_BRIDGE_INSTALL_DIR": str(tmp_path / "bridge"),
            "WECHAT_BRIDGE_RELEASES_DIR": str(tmp_path / "releases"),
            "WECHAT_BRIDGE_SRC_CACHE": str(tmp_path / "src"),
            "WECHAT_BRIDGE_VENV_DIR": str(tmp_path / "venv"),
            "WECHAT_BRIDGE_ENV_FILE": str(tmp_path / "missing.env"),
        }
    )
    result = subprocess.run(
        [
            "bash",
            str(INSTALLER),
            "--target-commit",
            "63c6ef071700a5d54bb7141481d4fca45a3797f6",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "dry_run=true" in result.stdout
    assert "env_file_present=false" in result.stdout
    assert "sender_live_dir_untouched=/opt/wechat-on-airflow" in result.stdout
    assert "/opt/wechat-on-airflow" not in result.stdout.split("install_dir=", 1)[1].splitlines()[0]


def test_installer_refuses_live_sender_directory():
    result = subprocess.run(
        [
            "bash",
            str(INSTALLER),
            "--target-commit",
            "63c6ef071700a5d54bb7141481d4fca45a3797f6",
            "--install-dir",
            "/opt/wechat-on-airflow",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "live wechat-sender directory" in result.stderr


def test_standalone_requirements_keep_repo_python_312_contract():
    requirements = REQUIREMENTS.read_text(encoding="utf-8")
    pyproject_text = PYPROJECT.read_text(encoding="utf-8")
    pyproject = tomllib.loads(pyproject_text)
    assert "cryptography==50.0.1" in requirements
    assert "fastapi==0.139.2" in requirements
    assert "Appium-Python-Client==5.3.1" in requirements
    assert "Pillow==13.0.0" in requirements
    assert "Pillow==13.0.0" in pyproject["project"]["optional-dependencies"]["dev"]
    assert 'requires-python = ">=3.12,<3.13"' in pyproject_text
    unit = UNIT.read_text(encoding="utf-8")
    assert "Environment=OMP_THREAD_LIMIT=1" in unit


def test_wechat_bridge_modules_parse_as_python_311():
    for path in sorted((ROOT / "wechat_bridge").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        ast.parse(source, filename=str(path), feature_version=(3, 11))


def test_wechat_bridge_compiles_on_python_311_when_available():
    python311 = shutil.which("python3.11")
    if python311 is None:
        pytest.skip("python3.11 is not installed")
    result = subprocess.run(
        [python311, "-m", "compileall", "-q", str(ROOT / "wechat_bridge")],
        check=False,
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    version = subprocess.run(
        [python311, "-c", "import sys; print('%s.%s' % sys.version_info[:2])"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert version.stdout.strip() == "3.11"
