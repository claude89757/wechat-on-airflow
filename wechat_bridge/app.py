"""Authenticated generic WeChat reply API and inbound bridge process."""

from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from wechat_bridge import APP_NAME
from wechat_bridge.http import ensure_loopback_no_proxy
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings

LOGGER = logging.getLogger(__name__)
RUNTIME: BridgeRuntime | None = None


def get_runtime() -> BridgeRuntime:
    global RUNTIME
    if RUNTIME is None:
        RUNTIME = BridgeRuntime()
    return RUNTIME


@asynccontextmanager
async def lifespan(_app: FastAPI):
    runtime = get_runtime()
    if os.environ.get("WECHAT_BRIDGE_DISABLE_LOOP", "").strip() not in {"1", "true"}:
        runtime.start()
    try:
        yield
    finally:
        runtime.stop()


app = FastAPI(title=APP_NAME, lifespan=lifespan)


class ReplyRequest(BaseModel):
    receiver: str = Field(min_length=1)
    messages: list[str] = Field(min_length=1)
    device_name: str | None = Field(default=None, min_length=1)
    idempotency_key: str = Field(min_length=1, max_length=256)

    @field_validator("receiver")
    @classmethod
    def non_blank_receiver(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator("messages")
    @classmethod
    def non_blank_messages(cls, value: list[str]) -> list[str]:
        if any(not isinstance(message, str) or not message.strip() for message in value):
            raise ValueError("messages must contain only non-empty strings")
        return value

    @field_validator("device_name")
    @classmethod
    def non_blank_device(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()


def _json_error(status_code: int, error: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"success": False, "error": error, "message": message},
    )


def _authorized(authorization: str | None) -> bool:
    token = load_settings().reply_token
    if not token or not authorization or not authorization.startswith("Bearer "):
        return False
    provided = authorization[7:].strip()
    return bool(provided) and hmac.compare_digest(provided.encode(), token.encode())


@app.exception_handler(RequestValidationError)
def validation_exception_handler(_request, _exc):
    return _json_error(400, "invalid_request", "request payload is invalid")


@app.get("/healthz")
def healthz():
    settings = load_settings()
    runtime = get_runtime()
    return {
        "ok": bool(settings.reply_token and runtime.ledger.ready()),
        "service": APP_NAME,
        "ledger": runtime.ledger.ready(),
        "allowlisted_chats": len(settings.allowlisted_chats),
        "group_prefixes": len(settings.group_prefixes),
        "webhook_configured": settings.webhook_configured,
        "drive_configured": settings.drive_configured,
    }


@app.post("/v1/wechat/reply")
def reply_wechat(request: ReplyRequest, authorization: str | None = Header(default=None)):
    if not _authorized(authorization):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    settings = load_settings()
    if request.device_name and settings.device_name and request.device_name != settings.device_name:
        return _json_error(403, "device_not_allowed", "requested device is not allowed")
    status, payload = get_runtime().replies.enqueue(
        receiver=request.receiver,
        messages=request.messages,
        device_name=request.device_name,
        idempotency_key=request.idempotency_key,
    )
    return JSONResponse(status_code=status, content=payload)


def main() -> None:
    import uvicorn

    logging.basicConfig(level=os.environ.get("WECHAT_BRIDGE_LOG_LEVEL", "INFO"))
    ensure_loopback_no_proxy()
    settings = load_settings()
    uvicorn.run(
        "wechat_bridge.app:app",
        host=settings.bind_host,
        port=settings.bind_port,
        workers=1,
        log_level=os.environ.get("WECHAT_BRIDGE_LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    main()
