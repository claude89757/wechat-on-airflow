"""Proxy env is honored for outbound calls; loopback Appium/Sender bypass it."""

from __future__ import annotations

import os
from unittest.mock import patch

from wechat_bridge.http import (
    ensure_loopback_no_proxy,
    is_loopback_url,
    loopback_session,
    outbound_session,
    session_for_url,
)
from wechat_bridge.sender_client import SenderClient
from wechat_bridge.settings import resolve_drive_credentials_path


def test_loopback_urls_are_detected():
    assert is_loopback_url("http://127.0.0.1:6002")
    assert is_loopback_url("http://localhost:7001/v1/wechat/send")
    assert is_loopback_url("http://[::1]:7002/healthz")
    assert not is_loopback_url("https://www.googleapis.com/upload/drive/v3/files")
    assert not is_loopback_url("https://example.invalid/hook")


def test_outbound_session_trusts_proxy_env_and_loopback_session_does_not():
    outbound = outbound_session()
    loopback = loopback_session()
    assert outbound.trust_env is True
    assert loopback.trust_env is False
    assert loopback.proxies == {}
    assert session_for_url("http://127.0.0.1:7001/v1/wechat/send").trust_env is False
    assert session_for_url("https://www.googleapis.com/drive/v3/files").trust_env is True


def test_sender_client_defaults_to_loopback_session():
    client = SenderClient("http://127.0.0.1:7001/v1/wechat/send")
    assert client.session.trust_env is False
    assert client.session.proxies == {}


def test_ensure_loopback_no_proxy_merges_required_hosts(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "example.internal")
    monkeypatch.delenv("no_proxy", raising=False)
    ensure_loopback_no_proxy()
    values = {item.strip() for item in os.environ["NO_PROXY"].split(",")}
    assert "example.internal" in values
    assert "127.0.0.1" in values
    assert "localhost" in values
    assert "::1" in values


def test_credentials_directory_is_preferred(tmp_path, monkeypatch):
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    target = cred_dir / "google-drive.json"
    target.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    monkeypatch.setenv("GOOGLE_DRIVE_CREDENTIALS_PATH", "/etc/wechat-bridge/google-drive.json")
    assert resolve_drive_credentials_path() == str(target)


def test_proxy_environment_does_not_change_loopback_sender_session():
    env = {
        "HTTP_PROXY": "http://127.0.0.1:7890",
        "HTTPS_PROXY": "http://127.0.0.1:7890",
        "NO_PROXY": "127.0.0.1,localhost,::1",
    }
    with patch.dict(os.environ, env, clear=False):
        client = SenderClient("http://127.0.0.1:7001/v1/wechat/send")
        assert client.session.trust_env is False
