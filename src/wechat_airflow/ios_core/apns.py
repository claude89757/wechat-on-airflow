"""APNs HTTP/2 provider token signing, payload builder, and pluggable transport."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol

from .jwt_crypto import sign_es256
from .settings import IosSettings

APNS_PRODUCTION_HOST: Final = "https://api.push.apple.com"
APNS_SANDBOX_HOST: Final = "https://api.sandbox.push.apple.com"
APNS_TOKEN_TTL_SECONDS: Final = 2700  # Apple allows 60 min; refresh every 45 min.
APNS_INVALID_TOKEN_REASONS: Final = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"}
APNS_RETRYABLE_STATUSES: Final = {429, 500, 503}

DEFAULT_SOUND_PREFERENCE: Final = "pure_rally"
CUSTOM_SOUND_FILES: Final[dict[str, str]] = {
    "pure_rally": "pure_rally.caf",
    "wimbledon_strike": "wimbledon_strike.caf",
    "court_bounce": "court_bounce.caf",
    "ace_chime": "ace_chime.caf",
    "clay_marimba": "clay_marimba.caf",
    "usopen_pulse": "usopen_pulse.caf",
    "tennis_pop": "tennis_pop.caf",
}
VALID_SOUND_PREFERENCES: Final[frozenset[str]] = frozenset({*CUSTOM_SOUND_FILES.keys(), "default"})
_EXTENDED_SOUNDS_MIN_BUILD: Final = 4
_BUILD_NUMBER_RE: Final = re.compile(r"(?:\((\d+)\)|\+(\d+))\s*$")
_SEMVER_RE: Final = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?")


def device_supports_extended_sounds(app_version: str | None) -> bool:
    """Return False for Build 1–3 binaries that only bundled `tennis_pop.caf`."""
    if not app_version:
        return True
    trimmed = app_version.strip()
    if not trimmed:
        return True
    build_match = _BUILD_NUMBER_RE.search(trimmed)
    if build_match:
        raw_build = build_match.group(1) or build_match.group(2)
        if raw_build is not None:
            return int(raw_build) >= _EXTENDED_SOUNDS_MIN_BUILD
    semver = _SEMVER_RE.match(trimmed)
    if semver:
        major = int(semver.group(1))
        minor = int(semver.group(2))
        patch = int(semver.group(3) or 0)
        return (major, minor, patch) > (1, 0, 0)
    return True


def resolve_apns_sound(
    sound_preference: str,
    *,
    device_app_version: str | None = None,
) -> str:
    normalized = (sound_preference or "").strip()
    if normalized == "default" or normalized not in CUSTOM_SOUND_FILES:
        return "default"
    if normalized == "tennis_pop":
        return "tennis_pop.caf"
    if device_app_version is not None and not device_supports_extended_sounds(device_app_version):
        return "tennis_pop.caf"
    return CUSTOM_SOUND_FILES[normalized]


@dataclass(frozen=True)
class ApnsDeliveryResult:
    status_code: int
    apns_id: str | None
    reason: str | None
    retryable: bool
    invalid_token: bool
    uncertain: bool


class ApnsTransport(Protocol):
    def send(
        self,
        *,
        device_token: str,
        environment: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> ApnsDeliveryResult: ...


class ApnsTokenProvider:
    """Thread-safe cache for ES256 APNs provider JWTs."""

    def __init__(self, settings: IosSettings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._cached_token: str | None = None
        self._issued_at: float = 0.0

    def token(self, now: datetime) -> str:
        if not self._settings.apns_configured:
            raise RuntimeError("APNs provider key is not configured")
        assert self._settings.apple_team_id is not None
        assert self._settings.apple_apns_key_id is not None
        assert self._settings.apple_apns_private_key_pem is not None
        epoch = now.timestamp()
        with self._lock:
            if self._cached_token and (epoch - self._issued_at) < APNS_TOKEN_TTL_SECONDS:
                return self._cached_token
            fresh = sign_es256(
                {"iss": self._settings.apple_team_id, "iat": int(epoch)},
                self._settings.apple_apns_private_key_pem,
                key_id=self._settings.apple_apns_key_id,
            )
            self._cached_token = fresh
            self._issued_at = epoch
            return fresh


def build_apns_payload(
    *,
    title: str,
    body: str,
    booking_date: str,
    venue_id: str,
    sound_preference: str,
    time_sensitive: bool,
    mini_program_name: str | None = None,
    mini_program_link: str | None = None,
    self_test: bool = False,
    device_app_version: str | None = None,
) -> dict[str, Any]:
    sound_file = resolve_apns_sound(
        sound_preference,
        device_app_version=device_app_version,
    )
    interruption_level = "time-sensitive" if time_sensitive else "active"
    payload: dict[str, Any] = {
        "aps": {
            "alert": {
                "title": title,
                "body": body,
            },
            "sound": sound_file,
            "interruption-level": interruption_level,
            "category": "COURT_ALERT",
            "thread-id": f"day:{booking_date}",
        },
        "venueId": venue_id,
        "bookingDate": booking_date,
        "selfTest": self_test,
    }
    if mini_program_name:
        payload["miniProgramName"] = mini_program_name
    if mini_program_link:
        payload["miniProgramLink"] = mini_program_link
    return payload


def _truncate_utf8(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _sanitize_header_part(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()


def build_apns_headers(
    *,
    bundle_id: str,
    bearer_jwt: str,
    collapse_id: str,
    expiration_epoch: int,
) -> dict[str, str]:
    safe_collapse = _truncate_utf8(_sanitize_header_part(collapse_id), 64)
    return {
        "authorization": f"bearer {_sanitize_header_part(bearer_jwt)}",
        "apns-topic": _sanitize_header_part(bundle_id),
        "apns-push-type": "alert",
        "apns-priority": "10",
        "apns-collapse-id": safe_collapse,
        "apns-expiration": str(max(0, expiration_epoch)),
        "content-type": "application/json",
    }


def classify_apns_http_response(
    status_code: int,
    apns_id: str | None,
    body_text: str,
) -> ApnsDeliveryResult:
    if status_code == 200:
        return ApnsDeliveryResult(
            status_code=200,
            apns_id=apns_id,
            reason=None,
            retryable=False,
            invalid_token=False,
            uncertain=False,
        )
    reason: str | None = None
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict) and parsed.get("reason"):
            reason = str(parsed["reason"])
    except Exception:
        reason = body_text.strip()[:120] or None
    invalid_token = status_code == 410 or (reason in APNS_INVALID_TOKEN_REASONS)
    retryable = status_code in APNS_RETRYABLE_STATUSES
    return ApnsDeliveryResult(
        status_code=status_code,
        apns_id=apns_id,
        reason=reason,
        retryable=retryable,
        invalid_token=invalid_token,
        uncertain=False,
    )


class CurlHttp2ApnsTransport:
    """HTTP/2 APNs transport via `curl --http2` passing auth & payload via stdin config."""

    def __init__(self, *, timeout_seconds: float = 10.0) -> None:
        self._timeout = timeout_seconds

    def send(
        self,
        *,
        device_token: str,
        environment: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> ApnsDeliveryResult:
        host = APNS_SANDBOX_HOST if environment == "sandbox" else APNS_PRODUCTION_HOST
        url = f"{host}/3/device/{device_token}"
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        # Pass headers (including bearer JWT) via stdin config so secrets never appear in argv.
        config_lines = [
            f'url = "{url}"',
            "http2",
            "silent",
            "show-error",
            "include",
            f"max-time = {int(self._timeout)}",
            'request = "POST"',
            'header = "Expect:"',
        ]
        for key, value in headers.items():
            clean_key = _sanitize_header_part(key)
            clean_value = _sanitize_header_part(value)
            escaped = clean_value.replace("\\", "\\\\").replace('"', '\\"')
            config_lines.append(f'header = "{clean_key}: {escaped}"')
        escaped_body = body.replace("\\", "\\\\").replace('"', '\\"')
        config_lines.append(f'data-raw = "{escaped_body}"')
        config_blob = "\n".join(config_lines) + "\n"

        try:
            proc = subprocess.run(
                ["curl", "--config", "-"],
                input=config_blob,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=self._timeout + 2.0,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ApnsDeliveryResult(
                status_code=0,
                apns_id=None,
                reason="timeout",
                retryable=False,
                invalid_token=False,
                uncertain=True,
            )
        except OSError as exc:
            return ApnsDeliveryResult(
                status_code=0,
                apns_id=None,
                reason=f"transport_os_error:{type(exc).__name__}",
                retryable=True,
                invalid_token=False,
                uncertain=False,
            )

        if proc.returncode != 0:
            # Exit code 28 = operation timeout (uncertain if bytes were already sent).
            uncertain = proc.returncode == 28
            return ApnsDeliveryResult(
                status_code=0,
                apns_id=None,
                reason=f"curl_exit_{proc.returncode}",
                retryable=not uncertain,
                invalid_token=False,
                uncertain=uncertain,
            )

        return _parse_curl_http_output(proc.stdout)


def _parse_curl_http_output(raw: str) -> ApnsDeliveryResult:
    normalized = raw.replace("\r\n", "\n")
    remainder = normalized
    header_block = ""
    body = ""
    while True:
        block, sep, rest = remainder.partition("\n\n")
        if not sep:
            header_block = block
            body = ""
            break
        first_line = next((line.strip() for line in block.splitlines() if line.strip()), "")
        parts = first_line.split()
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        is_proxy_connect = code == 200 and "connection established" in first_line.lower()
        is_interim = 100 <= code < 200
        if (is_proxy_connect or is_interim) and rest.lstrip().startswith("HTTP/"):
            remainder = rest
            continue
        header_block = block
        body = rest
        break

    lines = [line.strip() for line in header_block.splitlines() if line.strip()]
    status_code = 0
    apns_id: str | None = None
    if lines:
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1].isdigit():
            status_code = int(parts[1])
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() == "apns-id":
            apns_id = value.strip() or None
    if status_code == 0 or (100 <= status_code < 200):
        return ApnsDeliveryResult(
            status_code=0,
            apns_id=apns_id,
            reason="malformed_apns_response",
            retryable=False,
            invalid_token=False,
            uncertain=True,
        )
    return classify_apns_http_response(status_code, apns_id, body)
