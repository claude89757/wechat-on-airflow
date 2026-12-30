"""Lightweight text-only companion replies through an OpenAI-compatible API."""

from __future__ import annotations

import logging
from typing import Any

import requests

from wechat_bridge.http import outbound_session
from wechat_bridge.outbound import COMPANION_ERROR_REPLY, COMPANION_FALLBACK_REPLY, brief_reply

LOGGER = logging.getLogger(__name__)
SYSTEM_PROMPT = (
    "你是微信里的网球助手，说话要像朋友，简短、自然、温和。"
    "每次只回一两句中文，不要列点，不要发链接或编号。"
    "可以回答简单问题，并轻轻邀请对方发一段打球视频来做动作分析。"
)


class CompanionError(RuntimeError):
    pass


class CompanionAgent:
    def __init__(
        self,
        *,
        enabled: bool,
        api_key: str,
        base_url: str,
        model: str,
        timeout_seconds: float,
        fallback_enabled: bool = True,
        session: requests.Session | None = None,
    ):
        self.enabled = enabled
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.fallback_enabled = fallback_enabled
        self.session = session or outbound_session()

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "model": self.model,
        }

    def reply(self, user_text: str) -> str | None:
        if not self.enabled:
            return None
        if not self.configured:
            if self.fallback_enabled:
                return brief_reply(COMPANION_FALLBACK_REPLY)
            return None
        try:
            content = self._complete(user_text)
        except CompanionError:
            LOGGER.warning("companion completion failed; using fallback")
            if self.fallback_enabled:
                return brief_reply(COMPANION_ERROR_REPLY)
            return None
        return brief_reply(content) or brief_reply(COMPANION_FALLBACK_REPLY)

    def _complete(self, user_text: str) -> str:
        url = f"{self.base_url}/chat/completions"
        try:
            response = self.session.post(
                url,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_text[:500]},
                    ],
                    "max_tokens": 120,
                    "temperature": 0.6,
                },
                timeout=self.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise CompanionError(type(exc).__name__) from exc
        if response.status_code >= 400:
            raise CompanionError(f"http_{response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise CompanionError("invalid_json") from exc
        if not isinstance(payload, dict):
            raise CompanionError("invalid_payload")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise CompanionError("empty_choices")
        first = choices[0]
        if not isinstance(first, dict):
            raise CompanionError("invalid_choice")
        message = first.get("message")
        if not isinstance(message, dict):
            raise CompanionError("invalid_message")
        content = str(message.get("content") or "").strip()
        if not content:
            raise CompanionError("empty_content")
        return content
