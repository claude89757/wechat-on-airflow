"""Pre-sales customer-service desk replies through an OpenAI-compatible API."""

from __future__ import annotations

import logging
from typing import Any

import requests

from wechat_bridge.http import outbound_session
from wechat_bridge.matching import canonical_chat_name, is_unknown_sender
from wechat_bridge.outbound import COMPANION_ERROR_REPLY, COMPANION_FALLBACK_REPLY, brief_reply

LOGGER = logging.getLogger(__name__)
SYSTEM_PROMPT = (
    "你在微信里回消息，像真人随手打字，不要像客服热线。"
    "默认只回一句很短的中文，最多两句。语气友好、礼貌、自然，不要生硬敷衍。"
    "禁止使用这些套话：您好、请问有什么可以帮您、想了解哪方面、很高兴为您服务。"
    "不要列点，不要发链接，不要客套铺垫，不要重复邀请。"
    "可以随口回答简单问题。对方要处理视频时，让对方把视频发过来并说想怎么弄。"
    "例如：在的，发视频或者直接说需求就行。或者：视频发过来就行，想怎么处理说一声。"
    "严禁冒充人工客服，严禁承诺你实际无法执行的操作（如私发小程序、代问技术团队、新增球场监控、处理会员或退款等）。"
    "你只负责视频分析与剪辑，遇到超出视频分析/剪辑范围的问题（如 App 功能、场地监控、会员售后、小程序等），"
    "请如实说明自己是视频分析剪辑助手，让对方等群主本人回复。"
)
THINKING_DISABLED = {"type": "disabled"}


def desk_context_key(*, chat_name: str, is_group: bool, sender: str = "") -> str:
    """Isolate desk state: one private user, or one group member."""
    identity = canonical_chat_name(chat_name)
    if is_group:
        member = (sender or "unknown").strip() or "unknown"
        if is_unknown_sender(member):
            return f"group:{identity}:unknown:ephemeral"
        return f"group:{identity}:{member}"
    return f"private:{identity}"


def desk_group_key(*, chat_name: str) -> str:
    return f"group:{canonical_chat_name(chat_name)}"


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

    def reply(
        self,
        user_text: str,
        *,
        history: list[dict[str, str]] | None = None,
        group: bool = False,
    ) -> str | None:
        if not self.enabled:
            return None
        if not self.configured:
            if self.fallback_enabled:
                return brief_reply(COMPANION_FALLBACK_REPLY)
            return None
        try:
            content = self._complete(user_text, history=history, group=group)
        except CompanionError:
            LOGGER.warning("pre-sales desk completion failed; using fallback")
            if self.fallback_enabled:
                return brief_reply(COMPANION_ERROR_REPLY)
            return None
        return brief_reply(content) or brief_reply(COMPANION_FALLBACK_REPLY)

    def _complete(
        self,
        user_text: str,
        *,
        history: list[dict[str, str]] | None = None,
        group: bool = False,
    ) -> str:
        url = f"{self.base_url}/chat/completions"
        prompt = SYSTEM_PROMPT
        if group:
            prompt += "这是群聊，只回应当前这位成员，保持简短友好，不要点名其他人。"
        messages: list[dict[str, str]] = [{"role": "system", "content": prompt}]
        for item in history or []:
            role = str(item.get("role") or "")
            text = str(item.get("text") or "").strip()
            if role in {"user", "assistant"} and text:
                messages.append({"role": role, "content": text[:500]})
        messages.append({"role": "user", "content": user_text[:500]})
        try:
            response = self.session.post(
                url,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self.model,
                    "messages": messages,
                    "max_tokens": 80,
                    "temperature": 0.4,
                    "thinking": THINKING_DISABLED,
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
