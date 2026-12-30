"""Generate and validate Google Drive OAuth user credentials without printing secrets."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from wechat_bridge.drive import (
    DRIVE_SCOPE,
    TOKEN_URL,
    DriveClient,
    DriveUploadError,
    detect_credential_mode,
    load_credentials,
    oauth_token_uri,
    resolve_auth_mode,
)
from wechat_bridge.http import outbound_session

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_REDIRECT_HOST = "127.0.0.1"
DEFAULT_REDIRECT_PORT = 8765


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def load_client_secrets(path: str) -> dict[str, str]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise DriveUploadError("oauth_client_secrets_invalid", retryable=False)
    nested = payload.get("installed") or payload.get("web") or payload
    if not isinstance(nested, dict):
        raise DriveUploadError("oauth_client_secrets_invalid", retryable=False)
    client_id = str(nested.get("client_id") or "").strip()
    client_secret = str(nested.get("client_secret") or "").strip()
    if not client_id or not client_secret:
        raise DriveUploadError("oauth_client_secrets_incomplete", retryable=False)
    token_uri = str(nested.get("token_uri") or TOKEN_URL).strip() or TOKEN_URL
    return {"client_id": client_id, "client_secret": client_secret, "token_uri": token_uri}


def authorization_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
) -> str:
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DRIVE_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{AUTH_URL}?{query}"


def extract_authorization_code(raw: str, *, expected_state: str) -> str:
    text = raw.strip()
    if not text:
        raise DriveUploadError("oauth_code_missing", retryable=False)
    if "://" in text or text.startswith("http"):
        parsed = urlparse(text)
        params = parse_qs(parsed.query)
        state = (params.get("state") or [""])[0]
        if expected_state and state and state != expected_state:
            raise DriveUploadError("oauth_state_mismatch", retryable=False)
        code = (params.get("code") or [""])[0]
        if not code:
            raise DriveUploadError("oauth_code_missing", retryable=False)
        return code
    return text


def exchange_authorization_code(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    token_uri: str = TOKEN_URL,
    session=None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    client = session or outbound_session()
    try:
        response = client.post(
            token_uri,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            },
            timeout=timeout,
        )
    except Exception as exc:
        raise DriveUploadError(type(exc).__name__, retryable=True) from exc
    if response.status_code != 200:
        raise DriveUploadError("oauth_code_exchange_rejected", retryable=False)
    body = response.json()
    if not isinstance(body, dict) or not body.get("refresh_token"):
        raise DriveUploadError("oauth_refresh_token_missing", retryable=False)
    return body


def write_authorized_user(
    path: Path,
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    token_uri: str,
) -> None:
    payload = {
        "type": "authorized_user",
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "token_uri": token_uri,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


class _LoopbackHandler(BaseHTTPRequestHandler):
    result: dict[str, str] = {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        self.result["code"] = (params.get("code") or [""])[0]
        self.result["state"] = (params.get("state") or [""])[0]
        self.result["error"] = (params.get("error") or [""])[0]
        body = b"Authorization complete. You can close this window."
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


def wait_for_loopback_code(host: str, port: int, *, timeout: float) -> dict[str, str]:
    server = HTTPServer((host, port), _LoopbackHandler)
    _LoopbackHandler.result = {}
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    thread.join(timeout)
    server.server_close()
    if thread.is_alive():
        raise DriveUploadError("oauth_loopback_timeout", retryable=False)
    return dict(_LoopbackHandler.result)


def redact_status(payload: dict[str, Any]) -> dict[str, Any]:
    mode = detect_credential_mode(payload)
    client_id = str(payload.get("client_id") or payload.get("client_email") or "")
    suffix = client_id[-12:] if client_id else ""
    return {
        "mode": mode,
        "client_suffix": suffix,
        "has_refresh_token": bool(payload.get("refresh_token")),
        "has_private_key": bool(payload.get("private_key")),
    }


def validate_credentials(path: str, *, folder_id: str = "") -> dict[str, Any]:
    payload = load_credentials(path)
    mode = resolve_auth_mode(payload)
    client = DriveClient(path, folder_id or "validate")
    token = client.access_token()
    result = redact_status(payload)
    result["token_ok"] = bool(token)
    result["auth_mode"] = mode
    if folder_id:
        session = outbound_session()
        response = session.get(
            f"https://www.googleapis.com/drive/v3/files/{folder_id}",
            headers={"Authorization": f"Bearer {token}"},
            params={"fields": "id,name", "supportsAllDrives": "true"},
            timeout=30,
        )
        result["folder_ok"] = response.status_code == 200
    return result


def _print_status(payload: dict[str, Any]) -> None:
    for key in sorted(payload):
        value = payload[key]
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        else:
            rendered = str(value)
        print(f"{key}={rendered}")


def authorize(args: argparse.Namespace) -> int:
    secrets_payload = load_client_secrets(args.client_secrets)
    redirect_uri = f"http://{args.redirect_host}:{args.redirect_port}/"
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    url = authorization_url(
        client_id=secrets_payload["client_id"],
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=challenge,
    )
    print("Open this URL in a browser signed into the Drive folder owner:")
    print(url)
    print("Secrets are not printed. Paste the redirected URL or authorization code if needed.")
    code = ""
    if not args.paste:
        captured = wait_for_loopback_code(
            args.redirect_host, args.redirect_port, timeout=args.timeout
        )
        if captured.get("error"):
            raise DriveUploadError("oauth_authorization_denied", retryable=False)
        if captured.get("state") and captured["state"] != state:
            raise DriveUploadError("oauth_state_mismatch", retryable=False)
        code = captured.get("code") or ""
    if not code:
        pasted = args.code or sys.stdin.readline()
        code = extract_authorization_code(pasted, expected_state=state)
    token_uri = oauth_token_uri(secrets_payload)
    body = exchange_authorization_code(
        client_id=secrets_payload["client_id"],
        client_secret=secrets_payload["client_secret"],
        code=code,
        redirect_uri=redirect_uri,
        code_verifier=verifier,
        token_uri=token_uri,
    )
    write_authorized_user(
        Path(args.output),
        client_id=secrets_payload["client_id"],
        client_secret=secrets_payload["client_secret"],
        refresh_token=str(body["refresh_token"]),
        token_uri=token_uri,
    )
    print(f"oauth_credentials_written=true path={args.output}")
    return 0


def validate(args: argparse.Namespace) -> int:
    result = validate_credentials(args.credentials, folder_id=args.folder_id)
    _print_status(result)
    if not result.get("token_ok"):
        return 1
    if args.folder_id and not result.get("folder_ok"):
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    authorize_parser = sub.add_parser("authorize", help="Create an authorized_user JSON file")
    authorize_parser.add_argument("--client-secrets", required=True)
    authorize_parser.add_argument("--output", required=True)
    authorize_parser.add_argument("--redirect-host", default=DEFAULT_REDIRECT_HOST)
    authorize_parser.add_argument("--redirect-port", type=int, default=DEFAULT_REDIRECT_PORT)
    authorize_parser.add_argument("--timeout", type=float, default=300.0)
    authorize_parser.add_argument("--paste", action="store_true")
    authorize_parser.add_argument("--code", default="")
    validate_parser = sub.add_parser("validate", help="Refresh a token without printing secrets")
    validate_parser.add_argument("--credentials", required=True)
    validate_parser.add_argument("--folder-id", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "authorize":
            return authorize(args)
        if args.command == "validate":
            return validate(args)
        raise DriveUploadError("oauth_command_invalid", retryable=False)
    except DriveUploadError as exc:
        print(f"error={exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
