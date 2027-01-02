"""Authenticated generic WeChat reply API and inbound bridge process."""

from __future__ import annotations

import hmac
import logging
import os
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from wechat_bridge import APP_NAME
from wechat_bridge.http import ensure_loopback_no_proxy
from wechat_bridge.matching import (
    EXCLUDED_CHAT_DIGEST_PREFIX,
    chat_is_group,
    outbound_receiver_allowed,
)
from wechat_bridge.quota import normalize_user_key
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings
from wechat_bridge.worker_queue import WorkerQueueService, worker_dispatch_enabled

LOGGER = logging.getLogger(__name__)
RUNTIME: BridgeRuntime | None = None
WORKER_QUEUE: WorkerQueueService | None = None


def get_runtime() -> BridgeRuntime:
    global RUNTIME
    if RUNTIME is None:
        RUNTIME = BridgeRuntime()
    return RUNTIME


def get_worker_queue() -> WorkerQueueService:
    global WORKER_QUEUE
    runtime = get_runtime()
    runtime_queue = getattr(runtime, "worker_queue", None)
    if runtime_queue is not None:
        WORKER_QUEUE = runtime_queue
        return runtime_queue
    if WORKER_QUEUE is None or WORKER_QUEUE.replies is not runtime.replies:
        WORKER_QUEUE = WorkerQueueService.from_runtime(runtime)
    return WORKER_QUEUE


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


class VideoCallbackRequest(BaseModel):
    receiver: str = Field(min_length=1)
    file_id: str = Field(min_length=1)
    caption: str | None = None
    filename: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=256)

    @field_validator("receiver", "file_id")
    @classmethod
    def non_blank_required(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator("caption", "filename", "idempotency_key")
    @classmethod
    def optional_strip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class LeaseVideoCallbackRequest(BaseModel):
    file_id: str = Field(min_length=1)
    receiver: str | None = None
    caption: str | None = None
    filename: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=256)

    @field_validator("file_id")
    @classmethod
    def non_blank_file_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator("receiver", "caption", "filename", "idempotency_key")
    @classmethod
    def optional_lease_strip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class TaskLeaseMintRequest(BaseModel):
    chat_name: str = Field(min_length=1)
    sender: str | None = None
    event_id: str | None = Field(default=None, max_length=256)
    is_group: bool | None = None

    @field_validator("chat_name")
    @classmethod
    def non_blank_chat_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator("sender", "event_id")
    @classmethod
    def optional_mint_strip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class WorkerEnqueueRequest(BaseModel):
    event_id: str = Field(min_length=1, max_length=256)
    task_id: str = Field(min_length=1, max_length=256)
    chat_name: str = Field(min_length=1)
    sender: str | None = None
    is_group: bool = False
    message_type: str | None = None
    event_type: str | None = None
    text: str | None = None
    paired_text: str | None = None
    google_drive_file_id: str | None = None
    google_drive_web_view_link: str | None = None
    drive_filename: str | None = None
    callback_path: str | None = None
    callback_url: str | None = None
    task_lease_expires_at: str | None = None
    user_key: str | None = None

    @field_validator("event_id", "task_id", "chat_name")
    @classmethod
    def non_blank_enqueue_required(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator(
        "sender",
        "message_type",
        "event_type",
        "text",
        "paired_text",
        "google_drive_file_id",
        "google_drive_web_view_link",
        "drive_filename",
        "callback_path",
        "callback_url",
        "task_lease_expires_at",
        "user_key",
    )
    @classmethod
    def optional_enqueue_strip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class WorkerClaimRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    task_id: str | None = Field(default=None, max_length=256)

    @field_validator("worker_id")
    @classmethod
    def non_blank_worker_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator("task_id")
    @classmethod
    def optional_claim_task_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class WorkerHeartbeatRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=256)

    @field_validator("worker_id", "task_id")
    @classmethod
    def non_blank_heartbeat_fields(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()


class WorkerResultRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=256)
    event_id: str | None = Field(default=None, max_length=256)
    receiver: str | None = None
    messages: list[str] | None = None
    file_id: str | None = None
    caption: str | None = None
    filename: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=256)
    failed: bool = False
    error: str | None = None

    @field_validator("worker_id", "task_id")
    @classmethod
    def non_blank_result_fields(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator(
        "event_id",
        "receiver",
        "file_id",
        "caption",
        "filename",
        "idempotency_key",
        "error",
    )
    @classmethod
    def optional_result_strip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("messages")
    @classmethod
    def optional_result_messages(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if any(not isinstance(message, str) or not message.strip() for message in value):
            raise ValueError("messages must contain only non-empty strings")
        return value


class QuotaUpdateRequest(BaseModel):
    user: str = Field(min_length=1)
    action: str = Field(min_length=1)
    paid_credits: int = Field(default=0, ge=0, le=100)
    chat_name: str | None = None
    sender: str | None = None
    is_group: bool = False

    @field_validator("user", "action")
    @classmethod
    def non_blank_quota_fields(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()


def _json_error(status_code: int, error: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"success": False, "error": error, "message": message},
    )


def _authorized(authorization: str | None, token: str | None = None) -> bool:
    expected = token if token is not None else load_settings().reply_token
    if not expected or not authorization or not authorization.startswith("Bearer "):
        return False
    provided = authorization[7:].strip()
    return bool(provided) and hmac.compare_digest(provided.encode(), expected.encode())


def _receiver_rejection(receiver: str):
    settings = load_settings()
    if not settings.allow_all_private_chats:
        return None
    if outbound_receiver_allowed(
        receiver,
        settings.allowlisted_chats,
        settings.group_prefixes,
        allow_all_private_chats=True,
    ):
        getter = getattr(get_runtime().ledger, "get_chat_list_scan_state", None)
        stored = getter(receiver) if callable(getter) else None
        digest = str((stored or {}).get("preview_digest") or "")
        if not digest.startswith(EXCLUDED_CHAT_DIGEST_PREFIX):
            return None
    return _json_error(403, "chat_not_allowed", "receiver is not an allowed chat")


_WORKER_REQUEST_MODELS: dict[str, type[BaseModel]] = {
    "/v1/wechat/worker/enqueue": WorkerEnqueueRequest,
    "/v1/wechat/worker/claim": WorkerClaimRequest,
    "/v1/wechat/worker/heartbeat": WorkerHeartbeatRequest,
    "/v1/wechat/worker/result": WorkerResultRequest,
}


def _worker_authorized(authorization: str | None, path: str) -> bool:
    expected = load_settings().reply_token
    if _authorized(authorization, expected):
        return True
    if not expected:
        reason = "server_token_unconfigured"
    elif not authorization:
        reason = "missing_header"
    elif not authorization.startswith("Bearer "):
        reason = "empty_token" if authorization == "Bearer" else "invalid_scheme"
    elif not authorization[7:].strip():
        reason = "empty_token"
    else:
        reason = "token_mismatch"
    LOGGER.warning("worker request rejected path=%s status=401 reason=%s", path, reason)
    return False


def _worker_response(path: str, status: int, payload: dict, request: BaseModel):
    if status == 400:
        errors = [{"field": "body", "type": "invalid_request"}]
        message = payload.get("message")
        if payload.get("error") == "not_astra_task":
            errors = [
                {"field": "body.message_type", "type": "not_astra_task"},
                {"field": "body.event_type", "type": "not_astra_task"},
            ]
        elif message == "result requires messages or file_id":
            errors = [
                {"field": "body.messages", "type": "missing"},
                {"field": "body.file_id", "type": "missing"},
            ]
        elif message == "event_id, task_id, and chat_name are required":
            data = request.model_dump()
            errors = [
                {"field": f"body.{name}", "type": "missing"}
                for name in ("event_id", "task_id", "chat_name")
                if not str(data.get(name) or "").strip()
            ]
        LOGGER.warning("worker request rejected path=%s status=400 errors=%s", path, errors)
    return JSONResponse(status_code=status, content=payload)


@app.exception_handler(RequestValidationError)
def validation_exception_handler(_request, _exc):
    path = _request.url.path
    if path.startswith("/v1/wechat/worker/"):
        model = _WORKER_REQUEST_MODELS.get(path)
        known = set(model.model_fields) if model is not None else set()
        errors = []
        for error in _exc.errors():
            location = list(error.get("loc") or ())
            parts = []
            for index, part in enumerate(location):
                if isinstance(part, int):
                    parts.append(str(part))
                elif (index == 0 and part in {"body", "query", "header", "path", "cookie"}) or (
                    part in known
                ):
                    parts.append(str(part))
                else:
                    parts.append("<unknown>")
            error_type = str(error.get("type") or "unknown")
            if not re.fullmatch(r"[a-z0-9_.]{1,64}", error_type):
                error_type = "unknown"
            errors.append({"field": ".".join(parts) or "body", "type": error_type})
        safe_path = path if model is not None else "/v1/wechat/worker/<unknown>"
        LOGGER.warning("worker request rejected path=%s status=400 errors=%s", safe_path, errors)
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
        "allow_all_private_chats": settings.allow_all_private_chats,
        "webhook_configured": settings.webhook_configured,
        "drive_configured": settings.drive_configured,
        "companion": runtime.companion.status(),
        "gpt_project_name": settings.gpt_project_name,
        "free_video_limit": settings.free_video_limit,
        "public_base_url_configured": bool(settings.public_base_url),
        "task_lease_ttl_seconds": settings.task_lease_ttl_seconds,
        "task_max_turns": settings.task_max_turns,
        "worker_dispatch_enabled": settings.worker_dispatch_enabled,
        "worker_claim_ttl_seconds": settings.worker_claim_ttl_seconds,
        "direct_worker_wake_targets": len(settings.worker_wake_targets),
        "video_progress_updates_enabled": settings.video_progress_updates_enabled,
        "local_fast_path_enabled": settings.local_fast_path_enabled,
        "worker_queue": get_worker_queue().store.ready(),
        "worker_queue_counts": get_worker_queue().store.status_counts(),
    }


@app.post("/v1/wechat/reply")
def reply_wechat(request: ReplyRequest, authorization: str | None = Header(default=None)):
    if not _authorized(authorization):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    settings = load_settings()
    if request.device_name and settings.device_name and request.device_name != settings.device_name:
        return _json_error(403, "device_not_allowed", "requested device is not allowed")
    rejection = _receiver_rejection(request.receiver)
    if rejection is not None:
        return rejection
    status, payload = get_runtime().replies.enqueue(
        receiver=request.receiver,
        messages=request.messages,
        device_name=request.device_name,
        idempotency_key=request.idempotency_key,
    )
    return JSONResponse(status_code=status, content=payload)


@app.post("/v1/wechat/video-callback")
def video_callback(
    request: VideoCallbackRequest,
    authorization: str | None = Header(default=None),
):
    settings = load_settings()
    if not _authorized(authorization, settings.video_callback_token or settings.reply_token):
        return _json_error(401, "unauthorized", "callback token is missing or invalid")
    rejection = _receiver_rejection(request.receiver)
    if rejection is not None:
        return rejection
    status, payload = get_runtime().callbacks.enqueue(
        receiver=request.receiver,
        file_id=request.file_id,
        caption=request.caption,
        filename=request.filename,
        idempotency_key=request.idempotency_key,
    )
    return JSONResponse(status_code=status, content=payload)


@app.post("/v1/wechat/video-callback/{lease_token}")
def lease_video_callback(lease_token: str, request: LeaseVideoCallbackRequest):
    status, payload = get_runtime().leases.handle_callback(
        lease_token,
        file_id=request.file_id,
        caption=request.caption,
        filename=request.filename,
        idempotency_key=request.idempotency_key,
        receiver=request.receiver,
    )
    return JSONResponse(status_code=status, content=payload)


@app.post("/v1/wechat/task-lease")
def mint_task_lease(
    request: TaskLeaseMintRequest,
    authorization: str | None = Header(default=None),
):
    if not _authorized(authorization):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    settings = load_settings()
    is_group = (
        request.is_group
        if request.is_group is not None
        else chat_is_group(
            request.chat_name,
            group_prefixes=settings.group_prefixes,
            title=request.chat_name,
            allowlisted_chats=settings.allowlisted_chats,
        )
    )
    default_sender = "unknown" if is_group else request.chat_name
    payload = get_runtime().leases.mint(
        chat_name=request.chat_name,
        sender=request.sender or default_sender,
        event_id=request.event_id,
    )
    return payload


def _quota_user_key(
    *,
    user: str | None,
    chat_name: str | None,
    sender: str | None,
    is_group: bool,
) -> str:
    if user and (user.startswith("private:") or user.startswith("group:")):
        return user
    return normalize_user_key(
        chat_name=chat_name or user or "",
        sender=sender or user or "",
        is_group=is_group,
    )


@app.get("/v1/wechat/quota")
def get_quota(
    authorization: str | None = Header(default=None),
    user: str | None = Query(default=None),
    chat_name: str | None = Query(default=None),
    sender: str | None = Query(default=None),
    is_group: bool = Query(default=False),
):
    if not _authorized(authorization):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    if not (user or chat_name or sender):
        return _json_error(400, "invalid_request", "user identity is required")
    snapshot = get_runtime().quota.inspect(
        _quota_user_key(user=user, chat_name=chat_name, sender=sender, is_group=is_group)
    )
    return {
        "success": True,
        "user_key": snapshot.user_key,
        "free_limit": snapshot.free_limit,
        "free_used_count": snapshot.free_used_count,
        "paid_credits": snapshot.paid_credits,
        "remaining_free": snapshot.remaining_free,
        "remaining_total": snapshot.remaining_total,
        "paid_unlock_available": get_runtime().quota.paid_unlock.available(),
    }


def _require_worker_dispatch() -> JSONResponse | None:
    if load_settings().worker_dispatch_enabled or worker_dispatch_enabled():
        return None
    return _json_error(503, "worker_dispatch_disabled", "worker dispatch is disabled")


@app.post("/v1/wechat/worker/enqueue")
def worker_enqueue(
    request: WorkerEnqueueRequest,
    authorization: str | None = Header(default=None),
):
    if not _worker_authorized(authorization, "/v1/wechat/worker/enqueue"):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    disabled = _require_worker_dispatch()
    if disabled is not None:
        return disabled
    status, payload = get_worker_queue().enqueue(request.model_dump())
    return _worker_response("/v1/wechat/worker/enqueue", status, payload, request)


@app.post("/v1/wechat/worker/claim")
def worker_claim(
    request: WorkerClaimRequest,
    authorization: str | None = Header(default=None),
):
    if not _worker_authorized(authorization, "/v1/wechat/worker/claim"):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    disabled = _require_worker_dispatch()
    if disabled is not None:
        return disabled
    status, payload = get_worker_queue().claim(
        worker_id=request.worker_id,
        task_id=request.task_id,
    )
    return _worker_response("/v1/wechat/worker/claim", status, payload, request)


@app.post("/v1/wechat/worker/heartbeat")
def worker_heartbeat(
    request: WorkerHeartbeatRequest,
    authorization: str | None = Header(default=None),
):
    if not _worker_authorized(authorization, "/v1/wechat/worker/heartbeat"):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    disabled = _require_worker_dispatch()
    if disabled is not None:
        return disabled
    status, payload = get_worker_queue().heartbeat(
        worker_id=request.worker_id,
        task_id=request.task_id,
    )
    return _worker_response("/v1/wechat/worker/heartbeat", status, payload, request)


@app.post("/v1/wechat/worker/result")
def worker_result(
    request: WorkerResultRequest,
    authorization: str | None = Header(default=None),
):
    if not _worker_authorized(authorization, "/v1/wechat/worker/result"):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    disabled = _require_worker_dispatch()
    if disabled is not None:
        return disabled
    status, payload = get_worker_queue().submit_result(
        worker_id=request.worker_id,
        task_id=request.task_id,
        event_id=request.event_id,
        receiver=request.receiver,
        messages=request.messages,
        file_id=request.file_id,
        caption=request.caption,
        filename=request.filename,
        idempotency_key=request.idempotency_key,
        failed=request.failed,
        error=request.error,
    )
    return _worker_response("/v1/wechat/worker/result", status, payload, request)


@app.post("/v1/wechat/quota")
def update_quota(
    request: QuotaUpdateRequest,
    authorization: str | None = Header(default=None),
):
    if not _authorized(authorization):
        return _json_error(401, "unauthorized", "reply token is missing or invalid")
    user_key = _quota_user_key(
        user=request.user,
        chat_name=request.chat_name,
        sender=request.sender,
        is_group=request.is_group,
    )
    action = request.action.casefold()
    if action == "reset":
        snapshot = get_runtime().quota.reset(user_key)
    elif action == "grant":
        snapshot = get_runtime().quota.grant_paid(
            user_key,
            request.paid_credits or 1,
            reason="admin",
        )
    else:
        return _json_error(400, "invalid_request", "action must be grant or reset")
    return {
        "success": True,
        "user_key": snapshot.user_key,
        "free_limit": snapshot.free_limit,
        "free_used_count": snapshot.free_used_count,
        "paid_credits": snapshot.paid_credits,
        "remaining_total": snapshot.remaining_total,
    }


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
