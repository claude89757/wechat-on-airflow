"""Upload exported videos to a configured Google Drive folder."""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from wechat_bridge.http import outbound_session

LOGGER = logging.getLogger(__name__)
TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DRIVE_SCOPE = f"{DRIVE_FILE_SCOPE} {DRIVE_READONLY_SCOPE}"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
AUTH_MODES = frozenset({"auto", "oauth", "service_account"})
ALLOWED_TOKEN_URIS = frozenset(
    {
        TOKEN_URL,
        "https://www.googleapis.com/oauth2/v4/token",
        "https://accounts.google.com/o/oauth2/token",
    }
)


class DriveUploadError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


class DriveDownloadError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def requested_auth_mode(value: str | None = None) -> str:
    raw = (value if value is not None else os.environ.get("GOOGLE_DRIVE_AUTH_MODE", "")).strip()
    mode = raw.lower() or "auto"
    if mode not in AUTH_MODES:
        raise DriveUploadError("drive_auth_mode_invalid", retryable=False)
    return mode


def detect_credential_mode(credentials: dict[str, Any]) -> str:
    cred_type = str(credentials.get("type") or "").strip().lower()
    has_service_account = bool(credentials.get("client_email") and credentials.get("private_key"))
    has_oauth = bool(
        credentials.get("client_id")
        and credentials.get("client_secret")
        and credentials.get("refresh_token")
    )
    if cred_type == "service_account" or (has_service_account and not has_oauth):
        return "service_account"
    if cred_type in {"authorized_user", "oauth"} or has_oauth:
        return "oauth"
    raise DriveUploadError("Google Drive credentials are incomplete", retryable=False)


def resolve_auth_mode(credentials: dict[str, Any], requested: str | None = None) -> str:
    detected = detect_credential_mode(credentials)
    mode = requested_auth_mode(requested)
    if mode == "auto":
        return detected
    if mode != detected:
        raise DriveUploadError("drive_auth_mode_mismatch", retryable=False)
    return mode


def oauth_token_uri(credentials: dict[str, Any]) -> str:
    token_uri = str(credentials.get("token_uri") or TOKEN_URL).strip() or TOKEN_URL
    if token_uri not in ALLOWED_TOKEN_URIS:
        raise DriveUploadError("drive_token_uri_rejected", retryable=False)
    return token_uri


def load_credentials(path: str) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DriveUploadError("drive_credentials_unreadable", retryable=False) from exc
    if not isinstance(payload, dict):
        raise DriveUploadError("Google Drive credentials are incomplete", retryable=False)
    return payload


def service_account_assertion(credentials: dict[str, Any], *, now: int | None = None) -> str:
    issued = int(time.time() if now is None else now)
    header = {"alg": "RS256", "typ": "JWT"}
    if credentials.get("private_key_id"):
        header["kid"] = credentials["private_key_id"]
    claims = {
        "iss": credentials["client_email"],
        "scope": DRIVE_SCOPE,
        "aud": TOKEN_URL,
        "iat": issued,
        "exp": issued + 3600,
    }
    signing_input = (
        f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}."
        f"{_b64url(json.dumps(claims, separators=(',', ':')).encode())}"
    )
    key = serialization.load_pem_private_key(
        credentials["private_key"].encode(),
        password=None,
    )
    signature = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


class DriveClient:
    def __init__(
        self,
        credentials_path: str,
        folder_id: str,
        *,
        session: requests.Session | None = None,
        timeout: float = 30.0,
        auth_mode: str | None = None,
    ):
        self.credentials_path = credentials_path
        self.folder_id = folder_id
        self.session = session or outbound_session()
        self.timeout = timeout
        self.auth_mode = auth_mode
        self._token = ""
        self._token_expiry = 0.0

    def _credentials(self) -> dict[str, Any]:
        payload = load_credentials(self.credentials_path)
        resolve_auth_mode(payload, self.auth_mode)
        return payload

    def _store_token(self, body: dict[str, Any]) -> str:
        token = str(body.get("access_token") or "")
        if not token:
            raise DriveUploadError("drive_token_missing", retryable=True)
        self._token = token
        self._token_expiry = time.time() + int(body.get("expires_in") or 3600)
        return token

    def _post_token(self, url: str, data: dict[str, str]) -> dict[str, Any]:
        try:
            response = self.session.post(url, data=data, timeout=self.timeout)
        except requests.RequestException as exc:
            raise DriveUploadError(type(exc).__name__, retryable=True) from exc
        if response.status_code >= 500:
            raise DriveUploadError("drive_token_unavailable", retryable=True)
        if response.status_code != 200:
            raise DriveUploadError("drive_token_rejected", retryable=False)
        body = response.json()
        if not isinstance(body, dict):
            raise DriveUploadError("drive_token_missing", retryable=True)
        return body

    def _service_account_token(self, credentials: dict[str, Any]) -> str:
        if not credentials.get("client_email") or not credentials.get("private_key"):
            raise DriveUploadError("Google Drive credentials are incomplete", retryable=False)
        assertion = service_account_assertion(credentials)
        body = self._post_token(
            TOKEN_URL,
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
        return self._store_token(body)

    def _oauth_token(self, credentials: dict[str, Any]) -> str:
        client_id = str(credentials.get("client_id") or "")
        client_secret = str(credentials.get("client_secret") or "")
        refresh_token = str(credentials.get("refresh_token") or "")
        if not client_id or not client_secret or not refresh_token:
            raise DriveUploadError("Google Drive credentials are incomplete", retryable=False)
        body = self._post_token(
            oauth_token_uri(credentials),
            {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
            },
        )
        return self._store_token(body)

    def access_token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        credentials = self._credentials()
        mode = resolve_auth_mode(credentials, self.auth_mode)
        if mode == "oauth":
            return self._oauth_token(credentials)
        if mode == "service_account":
            return self._service_account_token(credentials)
        raise DriveUploadError("drive_auth_mode_invalid", retryable=False)

    def upload(
        self,
        local_path: Path,
        *,
        mime_type: str = "video/mp4",
        remote_name: str | None = None,
    ) -> dict[str, str]:
        token = self.access_token()
        metadata = {"name": remote_name or local_path.name, "parents": [self.folder_id]}
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(local_path.stat().st_size),
        }
        try:
            start = self.session.post(
                f"{DRIVE_UPLOAD_URL}?{urlencode({'uploadType': 'resumable', 'fields': 'id,webViewLink', 'supportsAllDrives': 'true'})}",
                headers=headers,
                data=json.dumps(metadata),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise DriveUploadError(type(exc).__name__, retryable=True) from exc
        if start.status_code >= 500 or start.status_code == 429:
            raise DriveUploadError("drive_upload_unavailable", retryable=True)
        if start.status_code not in {200, 201}:
            raise DriveUploadError("drive_upload_rejected", retryable=False)
        location = start.headers.get("Location")
        if not location:
            raise DriveUploadError("drive_upload_session_missing", retryable=True)
        try:
            with local_path.open("rb") as handle:
                finish = self.session.put(
                    location,
                    data=handle,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": mime_type,
                    },
                    timeout=max(self.timeout, 120.0),
                )
        except requests.RequestException as exc:
            raise DriveUploadError(type(exc).__name__, retryable=True) from exc
        if finish.status_code >= 500 or finish.status_code == 429:
            raise DriveUploadError("drive_upload_unavailable", retryable=True)
        if finish.status_code not in {200, 201}:
            raise DriveUploadError("drive_upload_rejected", retryable=False)
        body = finish.json()
        file_id = str(body.get("id") or "")
        link = str(body.get("webViewLink") or "")
        if not file_id:
            raise DriveUploadError("drive_file_id_missing", retryable=True)
        if not link:
            link = f"https://drive.google.com/file/d/{file_id}/view"
        LOGGER.info("uploaded video to Google Drive")
        return {"file_id": file_id, "web_view_link": link}

    def download(
        self,
        file_id: str,
        destination: Path,
        *,
        max_bytes: int,
    ) -> Path:
        cleaned_id = file_id.strip()
        if not cleaned_id:
            raise DriveDownloadError("drive_file_id_missing", retryable=False)
        try:
            token = self.access_token()
        except DriveUploadError as exc:
            raise DriveDownloadError(str(exc), retryable=exc.retryable) from exc
        headers = {"Authorization": f"Bearer {token}"}
        try:
            metadata = self.session.get(
                f"{DRIVE_FILES_URL}/{cleaned_id}",
                headers=headers,
                params={"fields": "id,name,size,mimeType", "supportsAllDrives": "true"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise DriveDownloadError(type(exc).__name__, retryable=True) from exc
        if metadata.status_code >= 500 or metadata.status_code == 429:
            raise DriveDownloadError("drive_download_unavailable", retryable=True)
        if metadata.status_code != 200:
            raise DriveDownloadError("drive_download_rejected", retryable=False)
        body = metadata.json()
        if not isinstance(body, dict):
            raise DriveDownloadError("drive_download_rejected", retryable=False)
        declared = int(body.get("size") or 0)
        if declared > max_bytes:
            raise DriveDownloadError("drive_file_too_large", retryable=False)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            response = self.session.get(
                f"{DRIVE_FILES_URL}/{cleaned_id}",
                headers=headers,
                params={"alt": "media", "supportsAllDrives": "true"},
                timeout=max(self.timeout, 120.0),
                stream=True,
            )
        except requests.RequestException as exc:
            raise DriveDownloadError(type(exc).__name__, retryable=True) from exc
        if response.status_code >= 500 or response.status_code == 429:
            raise DriveDownloadError("drive_download_unavailable", retryable=True)
        if response.status_code != 200:
            raise DriveDownloadError("drive_download_rejected", retryable=False)
        written = 0
        try:
            with destination.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        raise DriveDownloadError("drive_file_too_large", retryable=False)
                    handle.write(chunk)
        except DriveDownloadError:
            destination.unlink(missing_ok=True)
            raise
        except OSError as exc:
            destination.unlink(missing_ok=True)
            raise DriveDownloadError("drive_download_write_failed", retryable=True) from exc
        if written <= 0:
            destination.unlink(missing_ok=True)
            raise DriveDownloadError("drive_file_empty", retryable=False)
        LOGGER.info("downloaded Drive video bytes=%s", written)
        return destination


def upload_with_retry(
    client: DriveClient,
    local_path: Path,
    *,
    attempts: int,
    sleeper: Callable[[float], None] = time.sleep,
    remote_name: str | None = None,
) -> dict[str, str]:
    delay = 1.0
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            if remote_name:
                return client.upload(local_path, remote_name=remote_name)
            return client.upload(local_path)
        except DriveUploadError as exc:
            last_error = exc
            LOGGER.warning("Drive upload attempt %s failed retryable=%s", attempt, exc.retryable)
            if not exc.retryable or attempt == attempts:
                raise
            sleeper(delay)
            delay = min(delay * 2, 30.0)
    raise DriveUploadError(str(last_error or "drive_upload_failed"), retryable=True)
