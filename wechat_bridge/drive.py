"""Upload exported videos to a configured Google Drive folder."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

LOGGER = logging.getLogger(__name__)
TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"


class DriveUploadError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


def _b64url(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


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
    ):
        self.credentials_path = credentials_path
        self.folder_id = folder_id
        self.session = session or requests.Session()
        self.timeout = timeout
        self._token = ""
        self._token_expiry = 0.0

    def _credentials(self) -> dict[str, Any]:
        payload = json.loads(Path(self.credentials_path).read_text(encoding="utf-8"))
        if not payload.get("client_email") or not payload.get("private_key"):
            raise DriveUploadError("Google Drive credentials are incomplete", retryable=False)
        return payload

    def access_token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        assertion = service_account_assertion(self._credentials())
        try:
            response = self.session.post(
                TOKEN_URL,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise DriveUploadError(type(exc).__name__, retryable=True) from exc
        if response.status_code >= 500:
            raise DriveUploadError("drive_token_unavailable", retryable=True)
        if response.status_code != 200:
            raise DriveUploadError("drive_token_rejected", retryable=False)
        body = response.json()
        token = str(body.get("access_token") or "")
        if not token:
            raise DriveUploadError("drive_token_missing", retryable=True)
        self._token = token
        self._token_expiry = time.time() + int(body.get("expires_in") or 3600)
        return token

    def upload(self, local_path: Path, *, mime_type: str = "video/mp4") -> dict[str, str]:
        token = self.access_token()
        metadata = {"name": local_path.name, "parents": [self.folder_id]}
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


def upload_with_retry(
    client: DriveClient,
    local_path: Path,
    *,
    attempts: int,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, str]:
    delay = 1.0
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return client.upload(local_path)
        except DriveUploadError as exc:
            last_error = exc
            LOGGER.warning("Drive upload attempt %s failed retryable=%s", attempt, exc.retryable)
            if not exc.retryable or attempt == attempts:
                raise
            sleeper(delay)
            delay = min(delay * 2, 30.0)
    raise DriveUploadError(str(last_error or "drive_upload_failed"), retryable=True)
