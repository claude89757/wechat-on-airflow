"""OAuth refresh-token Drive upload and credential-mode selection."""

from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from wechat_bridge.drive import (
    DriveClient,
    DriveUploadError,
    detect_credential_mode,
    resolve_auth_mode,
    upload_with_retry,
)
from wechat_bridge.drive_oauth import (
    extract_authorization_code,
    load_client_secrets,
    redact_status,
    write_authorized_user,
)


class FakeResponse:
    def __init__(self, status_code, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}

    def json(self):
        return dict(self._payload)


class FakeSession:
    def __init__(self):
        self.calls = []
        self.token_payload = {"access_token": "oauth-access", "expires_in": 3600}
        self.start_headers = {"Location": "https://upload.example.invalid/session"}
        self.finish_payload = {
            "id": "file-oauth",
            "webViewLink": "https://drive.google.com/file/d/file-oauth/view",
        }

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append(
            {"method": "POST", "url": url, "data": data, "headers": headers, "timeout": timeout}
        )
        if "oauth2" in url or url.endswith("/token"):
            return FakeResponse(200, self.token_payload)
        return FakeResponse(200, headers=self.start_headers)

    def put(self, url, data=None, headers=None, timeout=None):
        self.calls.append(
            {"method": "PUT", "url": url, "headers": headers, "timeout": timeout, "data": data}
        )
        return FakeResponse(200, self.finish_payload)


def _oauth_credentials() -> dict[str, str]:
    return {
        "type": "authorized_user",
        "client_id": "client-id.apps.googleusercontent.com",
        "client_secret": "client-secret-value",
        "refresh_token": "refresh-token-value",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


def _service_account_credentials() -> dict[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return {
        "type": "service_account",
        "client_email": "bridge@example.iam.gserviceaccount.com",
        "private_key": pem,
        "private_key_id": "kid-1",
    }


def test_detect_oauth_and_service_account_modes():
    assert detect_credential_mode(_oauth_credentials()) == "oauth"
    assert detect_credential_mode(_service_account_credentials()) == "service_account"
    assert resolve_auth_mode(_oauth_credentials(), "auto") == "oauth"
    with pytest.raises(DriveUploadError):
        resolve_auth_mode(_oauth_credentials(), "service_account")


def test_oauth_refresh_token_uploads_with_resumable_session(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_DRIVE_AUTH_MODE", "oauth")
    credentials = tmp_path / "oauth.json"
    credentials.write_text(json.dumps(_oauth_credentials()), encoding="utf-8")
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video-bytes")
    session = FakeSession()
    client = DriveClient(str(credentials), "folder-1", session=session, auth_mode="oauth")
    uploaded = upload_with_retry(client, video, attempts=2, sleeper=lambda _delay: None)
    assert uploaded["file_id"] == "file-oauth"
    token_call = session.calls[0]
    assert token_call["data"]["grant_type"] == "refresh_token"
    assert token_call["data"]["refresh_token"] == "refresh-token-value"
    assert token_call["data"]["client_id"] == "client-id.apps.googleusercontent.com"
    assert session.calls[1]["method"] == "POST"
    assert "uploadType=resumable" in session.calls[1]["url"]
    assert session.calls[2]["method"] == "PUT"
    assert session.calls[2]["url"] == "https://upload.example.invalid/session"


def test_service_account_mode_still_exchanges_jwt(tmp_path):
    credentials = tmp_path / "sa.json"
    credentials.write_text(json.dumps(_service_account_credentials()), encoding="utf-8")
    session = FakeSession()
    client = DriveClient(str(credentials), "folder-1", session=session, auth_mode="service_account")
    token = client.access_token()
    assert token == "oauth-access"
    assert session.calls[0]["data"]["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert "assertion" in session.calls[0]["data"]


def test_oauth_helper_writes_and_redacts_secrets(tmp_path, capsys):
    secrets_path = tmp_path / "client.json"
    secrets_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "abc.apps.googleusercontent.com",
                    "client_secret": "super-secret",
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = load_client_secrets(str(secrets_path))
    assert loaded["client_id"].endswith("googleusercontent.com")
    output = tmp_path / "authorized.json"
    write_authorized_user(
        output,
        client_id=loaded["client_id"],
        client_secret=loaded["client_secret"],
        refresh_token="refresh-token-value",
        token_uri="https://oauth2.googleapis.com/token",
    )
    payload = json.loads(output.read_text(encoding="utf-8"))
    status = redact_status(payload)
    rendered = json.dumps(status)
    assert "refresh-token-value" not in rendered
    assert "super-secret" not in rendered
    assert status["mode"] == "oauth"
    assert oct(output.stat().st_mode & 0o777) == "0o600"
    code = extract_authorization_code(
        "http://127.0.0.1:8765/?code=auth-code&state=xyz",
        expected_state="xyz",
    )
    assert code == "auth-code"
    captured = capsys.readouterr()
    assert "refresh-token-value" not in captured.out
    assert "super-secret" not in captured.out
