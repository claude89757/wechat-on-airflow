"""Runtime settings and root-owned secret loaders for the native iOS subsystem."""

from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

_SECRET_ROOT = Path(os.environ.get("ZACKS_SECRET_DIR", "/run/secrets"))
_FALLBACK_SECRET_DIR = Path("/etc/wechat-on-airflow/secrets")
_DEFAULT_BUNDLE_ID: Final = "com.zacks.tennisalerts"


def _secret_file(name: str) -> str | None:
    candidates = (_SECRET_ROOT / name, _FALLBACK_SECRET_DIR / name)
    for path in candidates:
        try:
            content = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if content:
            return content
    return None


def _env_or_secret(secret_name: str, *env_names: str) -> str | None:
    for env_name in env_names:
        raw = os.environ.get(env_name)
        if raw is not None and raw.strip():
            return raw.strip()
    return _secret_file(secret_name)


def _positive_int(env_name: str, default: int) -> int:
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _derive_ios_secret(label: str) -> str:
    material = (
        _env_or_secret("zacks_host_master_key", "ZACKS_HOST_MASTER_KEY")
        or _env_or_secret("airflow_fernet_key", "AIRFLOW__CORE__FERNET_KEY")
        or os.environ.get("ZACKS_VERIFICATION_PEPPER", "").strip()
        or os.environ.get("ZACKS_EDGE_TOKEN", "").strip()
    )
    if not material:
        raise RuntimeError("iOS host secret material is unavailable")
    digest = hashlib.sha256(f"zacks_ios:{label}\0{material}".encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


@dataclass(frozen=True)
class IosSettings:
    bundle_id: str
    apple_team_id: str | None
    apple_siwa_key_id: str | None
    apple_siwa_private_key_pem: str | None
    apple_apns_key_id: str | None
    apple_apns_private_key_pem: str | None
    access_jwt_secret: str
    refresh_token_pepper: str
    apple_refresh_fernet_key: str
    access_token_ttl_seconds: int
    refresh_token_ttl_days: int
    refresh_grace_seconds: int
    deployment_commit: str
    demand_comments_mode: str = "disabled"

    @property
    def siwa_revoke_configured(self) -> bool:
        return bool(
            self.apple_team_id and self.apple_siwa_key_id and self.apple_siwa_private_key_pem
        )

    @property
    def apns_configured(self) -> bool:
        return bool(
            self.apple_team_id and self.apple_apns_key_id and self.apple_apns_private_key_pem
        )


def load_ios_settings() -> IosSettings:
    bundle_id = _env_or_secret("apple_bundle_id", "APPLE_BUNDLE_ID") or _DEFAULT_BUNDLE_ID
    team_id = _env_or_secret("apple_team_id", "APPLE_TEAM_ID")
    siwa_key_id = _env_or_secret("apple_siwa_key_id", "APPLE_SIWA_KEY_ID")
    siwa_pem = _env_or_secret("apple_siwa_key.p8", "APPLE_SIWA_PRIVATE_KEY_PEM")
    apns_key_id = _env_or_secret("apple_apns_key_id", "APPLE_APNS_KEY_ID")
    apns_pem = _env_or_secret("apple_apns_key.p8", "APPLE_APNS_PRIVATE_KEY_PEM")

    access_jwt_secret = _env_or_secret("ios_access_jwt_secret", "IOS_ACCESS_JWT_SECRET") or (
        _derive_ios_secret("access_jwt")
    )
    refresh_pepper = _env_or_secret("ios_refresh_pepper", "IOS_REFRESH_PEPPER") or (
        _derive_ios_secret("refresh_pepper")
    )
    fernet_raw = hashlib.sha256(
        f"fernet:{_derive_ios_secret('apple_refresh_token')}".encode()
    ).digest()
    apple_refresh_fernet_key = base64.urlsafe_b64encode(fernet_raw).decode()

    raw_comments_mode = (
        os.environ.get("IOS_DEMAND_COMMENTS_MODE", "disabled").strip().lower() or "disabled"
    )
    demand_comments_mode = (
        raw_comments_mode if raw_comments_mode in {"disabled", "moderated", "open"} else "disabled"
    )

    return IosSettings(
        bundle_id=bundle_id,
        apple_team_id=team_id,
        apple_siwa_key_id=siwa_key_id,
        apple_siwa_private_key_pem=siwa_pem,
        apple_apns_key_id=apns_key_id,
        apple_apns_private_key_pem=apns_pem,
        access_jwt_secret=access_jwt_secret,
        refresh_token_pepper=refresh_pepper,
        apple_refresh_fernet_key=apple_refresh_fernet_key,
        access_token_ttl_seconds=_positive_int("IOS_ACCESS_TOKEN_TTL_SECONDS", 900),
        refresh_token_ttl_days=_positive_int("IOS_REFRESH_TOKEN_TTL_DAYS", 90),
        refresh_grace_seconds=_positive_int("IOS_REFRESH_GRACE_SECONDS", 30),
        deployment_commit=os.environ.get("DEPLOYMENT_COMMIT", "unknown").strip() or "unknown",
        demand_comments_mode=demand_comments_mode,
    )
