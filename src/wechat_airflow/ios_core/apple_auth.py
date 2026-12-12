"""Sign in with Apple JWKS verification, token exchange, and `/auth/revoke` client."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol

import requests

from .jwt_crypto import JwtError, decode_unverified_jwt, sign_es256, verify_rs256_jwk
from .settings import IosSettings

APPLE_ISSUER: Final = "https://appleid.apple.com"
APPLE_JWKS_URL: Final = "https://appleid.apple.com/auth/keys"
APPLE_TOKEN_URL: Final = "https://appleid.apple.com/auth/token"
APPLE_REVOKE_URL: Final = "https://appleid.apple.com/auth/revoke"
JWKS_CACHE_TTL_SECONDS: Final = 3600
JWKS_FORCE_REFRESH_COOLDOWN_SECONDS: Final = 60


class AppleAuthError(RuntimeError):
    """Raised when Sign in with Apple verification or revocation fails."""


@dataclass(frozen=True)
class VerifiedAppleIdentity:
    subject: str
    is_private_email: bool | None


class AppleAuthClient(Protocol):
    def verify_identity_token(
        self,
        identity_token: str,
        *,
        raw_nonce: str | None,
        now: datetime,
    ) -> VerifiedAppleIdentity: ...

    def exchange_authorization_code(
        self, authorization_code: str, *, now: datetime
    ) -> str | None: ...

    def revoke_refresh_token(self, refresh_token: str, *, now: datetime) -> None: ...


class HttpAppleAuthClient:
    """Production Sign in with Apple client with bounded JWKS caching and strict timeouts."""

    def __init__(self, settings: IosSettings, *, timeout_seconds: float = 5.0) -> None:
        self._settings = settings
        self._timeout = timeout_seconds
        self._lock = threading.Lock()
        self._jwks_by_kid: dict[str, dict[str, Any]] = {}
        self._jwks_fetched_at = 0.0
        self._last_force_fetch_at: float | None = None

    def _fetch_jwks(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        now_mono = time.monotonic()
        with self._lock:
            if (
                not force
                and self._jwks_by_kid
                and (now_mono - self._jwks_fetched_at) < JWKS_CACHE_TTL_SECONDS
            ):
                return dict(self._jwks_by_kid)
            if (
                force
                and self._jwks_by_kid
                and self._last_force_fetch_at is not None
                and (now_mono - self._last_force_fetch_at) < JWKS_FORCE_REFRESH_COOLDOWN_SECONDS
            ):
                return dict(self._jwks_by_kid)
        try:
            response = requests.get(APPLE_JWKS_URL, timeout=self._timeout)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            raise AppleAuthError("无法获取 Apple 公钥集合，请稍后重试") from exc
        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list):
            raise AppleAuthError("Apple JWKS 响应格式无效")
        mapped = {
            str(item["kid"]): dict(item)
            for item in keys
            if isinstance(item, dict) and item.get("kid")
        }
        fetched_mono = time.monotonic()
        with self._lock:
            self._jwks_by_kid = mapped
            self._jwks_fetched_at = fetched_mono
            if force:
                self._last_force_fetch_at = fetched_mono
        return mapped

    def _client_secret(self, *, now: datetime) -> str:
        if not self._settings.siwa_revoke_configured:
            raise AppleAuthError("服务端未配置 Sign in with Apple 吊销密钥")
        assert self._settings.apple_team_id is not None
        assert self._settings.apple_siwa_key_id is not None
        assert self._settings.apple_siwa_private_key_pem is not None
        iat = int(now.timestamp())
        return sign_es256(
            {
                "iss": self._settings.apple_team_id,
                "iat": iat,
                "exp": iat + 300,
                "aud": APPLE_ISSUER,
                "sub": self._settings.bundle_id,
            },
            self._settings.apple_siwa_private_key_pem,
            key_id=self._settings.apple_siwa_key_id,
        )

    def verify_identity_token(
        self,
        identity_token: str,
        *,
        raw_nonce: str | None,
        now: datetime,
    ) -> VerifiedAppleIdentity:
        try:
            header, _, _, _ = decode_unverified_jwt(identity_token)
        except JwtError as exc:
            raise AppleAuthError("Apple 登录凭证格式无效") from exc
        kid = str(header.get("kid") or "")
        if not kid:
            raise AppleAuthError("Apple 登录凭证缺少密钥标识")
        jwks = self._fetch_jwks(force=False)
        jwk = jwks.get(kid)
        if jwk is None:
            jwks = self._fetch_jwks(force=True)
            jwk = jwks.get(kid)
        if jwk is None:
            raise AppleAuthError("未找到匹配的 Apple 签名公钥")
        try:
            claims = verify_rs256_jwk(
                identity_token,
                jwk,
                now=now,
                expected_issuer=APPLE_ISSUER,
                expected_audience=self._settings.bundle_id,
                expected_raw_nonce=raw_nonce,
            )
        except JwtError as exc:
            raise AppleAuthError("Apple 登录凭证校验失败") from exc
        raw_private = claims.get("is_private_email")
        is_private: bool | None = None
        if isinstance(raw_private, bool):
            is_private = raw_private
        elif isinstance(raw_private, str):
            is_private = raw_private.lower() == "true"
        return VerifiedAppleIdentity(subject=str(claims["sub"]), is_private_email=is_private)

    def exchange_authorization_code(self, authorization_code: str, *, now: datetime) -> str | None:
        if not authorization_code.strip() or not self._settings.siwa_revoke_configured:
            return None
        secret = self._client_secret(now=now)
        try:
            response = requests.post(
                APPLE_TOKEN_URL,
                data={
                    "client_id": self._settings.bundle_id,
                    "client_secret": secret,
                    "code": authorization_code.strip(),
                    "grant_type": "authorization_code",
                },
                timeout=self._timeout,
            )
            response.raise_for_status()
            body: Mapping[str, Any] = response.json()
        except Exception as exc:
            raise AppleAuthError("Apple 授权码换取令牌失败") from exc
        token = body.get("refresh_token")
        return str(token) if isinstance(token, str) and token.strip() else None

    def revoke_refresh_token(self, refresh_token: str, *, now: datetime) -> None:
        if not refresh_token.strip():
            return
        secret = self._client_secret(now=now)
        try:
            response = requests.post(
                APPLE_REVOKE_URL,
                data={
                    "client_id": self._settings.bundle_id,
                    "client_secret": secret,
                    "token": refresh_token.strip(),
                    "token_type_hint": "refresh_token",
                },
                timeout=self._timeout,
            )
        except Exception as exc:
            raise AppleAuthError("调用 Apple 吊销令牌接口失败") from exc
        if response.status_code >= 400:
            raise AppleAuthError(f"Apple 吊销令牌返回异常状态码 ({response.status_code})")
