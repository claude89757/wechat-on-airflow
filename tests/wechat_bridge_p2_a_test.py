"""P2-A: idempotent, non-blocking video processing progress notifications."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.device_lock import DeviceLock
from wechat_bridge.ledger import BridgeLedger, utc_now
from wechat_bridge.outbound import VIDEO_PROGRESS_REPLY, VIDEO_RECEIVED_ACK, format_group_reply_text
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings
from wechat_bridge.worker_queue import WorkerQueueService

AUTH = {"Authorization": "Bearer reply-token"}
EVENT = "event-progress-1"
TASK = "task-progress-1"
KEY = f"{TASK}:progress-processing"


class FakeSender:
    def __init__(self):
        self.calls = []
        self.response = {"success": True, "sent_count": 1}

    def send(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.response, Exception):
            raise self.response
        return dict(self.response)

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    values = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_BRIDGE_WORKER_QUEUE_PATH": str(tmp_path / "custom-worker.sqlite3"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "true",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("WECHAT_BRIDGE_VIDEO_PROGRESS_UPDATES_ENABLED", raising=False)
    settings = load_settings()
    ledger = BridgeLedger(settings.ledger_path)
    sender = FakeSender()
    replies = ReplyService(ledger, sender, "phone")
    runtime = BridgeRuntime(settings, ledger=ledger, replies=replies)
    monkeypatch.setattr(bridge_app, "RUNTIME", runtime)
    monkeypatch.setattr(bridge_app, "WORKER_QUEUE", runtime.worker_queue)
    return SimpleNamespace(
        client=TestClient(bridge_app.app),
        runtime=runtime,
        ledger=ledger,
        sender=sender,
        replies=replies,
        queue=runtime.worker_queue,
        tmp_path=tmp_path,
    )


def add_task(env, **overrides):
    payload = {
        "event_id": EVENT,
        "task_id": TASK,
        "chat_name": "Tt",
        "sender": "Tt",
        "is_group": False,
        "message_type": "video",
        "event_type": "video_task_created",
        "text": "[视频]",
        "google_drive_file_id": "drive-file-1",
    }
    payload.update(overrides)
    env.queue.store.enqueue(payload)
    return payload


def claim(env, worker="worker-1", task_id=None):
    body = {"worker_id": worker}
    if task_id:
        body["task_id"] = task_id
    return env.client.post("/v1/wechat/worker/claim", json=body, headers=AUTH)


def progress(env):
    with env.ledger.connection() as db:
        rows = db.execute(
            "SELECT * FROM replies WHERE idempotency_key LIKE '%:progress-processing'"
        ).fetchall()
    return [dict(row) for row in rows]


def callback(env, *, task_id=TASK, key="result-video", status="queued"):
    env.ledger.claim_video_callback(
        idempotency_key=key,
        payload_hash_value="hash",
        receiver="Tt",
        file_id="result-file",
        caption=None,
        filename=None,
        task_id=task_id,
    )
    with env.ledger.connection() as db:
        db.execute("UPDATE video_callbacks SET status=? WHERE idempotency_key=?", (status, key))


def set_task(env, status):
    with env.queue.store.connection() as db:
        db.execute("UPDATE worker_tasks SET status=? WHERE event_id=?", (status, EVENT))


def add_inbound(env):
    env.ledger.record_inbound(
        {
            "event_id": EVENT,
            "chat_name": "Tt",
            "sender": "Tt",
            "message_type": "video",
            "text": "[视频]",
            "received_at": utc_now(),
            "delivery_status": "delivered",
            "google_drive_file_id": "drive-file-1",
        }
    )


def add_lease(env):
    lease, _ = env.ledger.issue_task_lease(
        chat_name="Tt",
        sender="Tt",
        event_id=EVENT,
        ttl_seconds=1800,
        max_turns=2,
        state="processing",
    )
    return str(lease["task_id"])


def queue_ack(env, group=False):
    receiver = "测试群" if group else "Tt"
    message = format_group_reply_text(
        VIDEO_RECEIVED_ACK,
        is_group=group,
        sender="Alice" if group else "Tt",
        chat_name=receiver,
    )
    return env.replies.enqueue_or_get(
        receiver=receiver,
        messages=[message],
        device_name="phone",
        idempotency_key=f"video-ack:{EVENT}",
    )


def dispatch(env):
    env.runtime._dispatch_queued_phone_work()


def test_private_video_first_claim_enqueues_one_progress_reply(env):
    add_task(env)
    queue_ack(env)
    env.replies.dispatch(f"video-ack:{EVENT}")
    response = claim(env)
    assert response.status_code == 200
    assert response.json()["claimed"] is True
    rows = progress(env)
    assert len(rows) == 1
    assert rows[0]["idempotency_key"] == KEY
    assert rows[0]["status"] == "queued"
    assert rows[0]["receiver"] == "Tt"
    assert len(env.sender.calls) == 1

    assert claim(env, task_id=TASK).json()["held"] is True
    heartbeat = env.client.post(
        "/v1/wechat/worker/heartbeat",
        json={"worker_id": "worker-1", "task_id": TASK},
        headers=AUTH,
    )
    assert heartbeat.status_code == 200
    dispatch(env)
    dispatch(env)
    assert [call["idempotency_key"] for call in env.sender.calls] == [f"video-ack:{EVENT}", KEY]
    assert env.sender.calls[-1]["messages"] == [
        "视频已上传完成，已分配处理中，完成后第一时间发给你。"
    ]
    assert "网球" not in VIDEO_PROGRESS_REPLY
    assert "打球" not in VIDEO_PROGRESS_REPLY
    assert env.ledger.get_reply(KEY)["status"] == "sent"


@pytest.mark.parametrize(
    ("sender", "expected"),
    [
        ("Alice", "@Alice " + VIDEO_PROGRESS_REPLY),
        ("unknown", VIDEO_PROGRESS_REPLY),
        ("测试群", VIDEO_PROGRESS_REPLY),
    ],
)
def test_group_video_progress_uses_group_attribution(env, sender, expected):
    add_task(env, chat_name="测试群", sender=sender, is_group=True)
    assert claim(env).json()["claimed"] is True
    dispatch(env)
    assert len(env.sender.calls) == 1
    assert env.sender.calls[0]["receiver"] == "测试群"
    assert env.sender.calls[0]["messages"] == [expected]


@pytest.mark.parametrize("deliver_first", [False, True])
def test_reclaim_after_lease_expiry_and_restart_does_not_duplicate(env, deliver_first):
    lease_task = add_lease(env)
    add_task(env, task_id=lease_task)
    assert claim(env).json()["claimed"] is True
    if deliver_first:
        dispatch(env)
    with env.queue.store.connection() as db:
        db.execute(
            "UPDATE worker_tasks SET claim_expires_at=? WHERE event_id=?",
            ("2020-01-01T00:00:00Z", EVENT),
        )
    reopened = BridgeLedger(env.ledger.path)
    restarted = WorkerQueueService(
        env.queue.store,
        replies=ReplyService(reopened, env.sender, "phone"),
        device_name="phone",
        ledger=reopened,
        worker_dispatch_enabled=True,
    )
    status, body = restarted.claim(worker_id="worker-2", task_id=lease_task)
    assert status == 200
    assert body["task"]["worker_id"] == "worker-2"
    assert len(progress(env)) == 1
    dispatch(env)
    assert len(env.sender.calls) == 1


def test_concurrent_progress_enqueue_creates_one_reply(env):
    add_task(env)
    outcome, _ = env.queue.store.claim(worker_id="worker-1")
    assert outcome == "claimed"
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: env.queue.enqueue_video_progress(EVENT), range(12)))
    assert len(progress(env)) == 1


@pytest.mark.parametrize(
    ("message_type", "event_type"),
    [
        ("text", "video_follow_up"),
        ("text", "text"),
        ("image", "image"),
        ("text", "video_task_created"),
    ],
)
def test_non_video_claim_does_not_enqueue_progress(env, message_type, event_type):
    add_task(
        env,
        message_type="text",
        event_type="video_follow_up",
        text="再剪短一点",
    )
    with env.queue.store.connection() as db:
        db.execute(
            "UPDATE worker_tasks SET message_type=?, event_type=? WHERE event_id=?",
            (message_type, event_type, EVENT),
        )
    assert claim(env).json()["claimed"] is True
    assert progress(env) == []


def make_terminal(env, kind, lease_task=None):
    if kind in {"canceled", "cancelled", "completed", "done", "failed"}:
        set_task(env, kind)
    elif kind.startswith("callback_"):
        callback(env, task_id=lease_task or TASK, status=kind.removeprefix("callback_"))
    elif kind == "callback_by_key":
        callback(env, task_id=None, key=f"worker-result:{EVENT}")
    elif kind == "user_cancelled":
        env.ledger.expire_task_lease(str(lease_task), reason="user_cancelled")
    elif kind == "lease_completed":
        env.ledger.consume_task_lease(str(lease_task), idempotency_key="completed-result")
    elif kind in {"inbound_failed", "inbound_superseded"}:
        with env.ledger.connection() as db:
            db.execute(
                "UPDATE inbound_events SET delivery_status=? WHERE event_id=?",
                (kind.removeprefix("inbound_"), EVENT),
            )
    elif kind == "text_result":
        env.replies.record_sent(
            receiver="Tt",
            messages=["处理完成"],
            device_name="phone",
            idempotency_key=f"worker-result:{EVENT}",
        )
    else:
        raise AssertionError(kind)


TERMINAL = [
    "canceled",
    "cancelled",
    "completed",
    "done",
    "failed",
    "callback_queued",
    "callback_sent",
    "callback_by_key",
    "user_cancelled",
    "lease_completed",
    "inbound_failed",
    "inbound_superseded",
    "text_result",
]


@pytest.mark.parametrize("kind", TERMINAL)
def test_terminal_task_does_not_enqueue_progress(env, kind):
    add_inbound(env)
    lease_task = add_lease(env)
    add_task(env, task_id=lease_task)
    assert env.queue.store.claim(worker_id="worker-1")[0] == "claimed"
    make_terminal(env, kind, lease_task)
    assert env.queue.enqueue_video_progress(EVENT) is None
    assert progress(env) == []


def test_claim_endpoint_skips_progress_when_callback_already_exists(env):
    add_task(env)
    callback(env, status="sent")
    response = claim(env)
    assert response.status_code == 200
    assert response.json()["claimed"] is True
    assert progress(env) == []


def test_unrelated_callback_in_same_chat_does_not_suppress_progress(env):
    add_task(env)
    callback(env, task_id="another-task", key="another-result", status="sent")
    assert claim(env).json()["claimed"] is True
    assert len(progress(env)) == 1


@pytest.mark.parametrize("kind", TERMINAL)
def test_progress_becoming_stale_before_delivery_is_suppressed(env, kind):
    env.runtime.callbacks = Mock()
    add_inbound(env)
    lease_task = add_lease(env)
    add_task(env, task_id=lease_task)
    assert claim(env).json()["claimed"] is True
    assert len(progress(env)) == 1
    make_terminal(env, kind, lease_task)
    dispatch(env)
    assert env.sender.calls == []
    row = progress(env)[0]
    assert row["status"] == "failed"
    assert row["last_error"] == "video_progress_suppressed"
    assert env.ledger.has_due_outbound_work() is False or kind == "callback_queued"


def test_worker_result_with_custom_key_suppresses_pending_progress(env):
    add_task(env)
    assert claim(env).json()["claimed"] is True
    response = env.client.post(
        "/v1/wechat/worker/result",
        json={
            "worker_id": "worker-1",
            "task_id": TASK,
            "messages": ["处理完成"],
            "idempotency_key": "custom-final-result",
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    dispatch(env)
    assert [call["idempotency_key"] for call in env.sender.calls] == ["custom-final-result"]


def test_worker_failure_suppresses_pending_progress(env):
    add_task(env)
    assert claim(env).json()["claimed"] is True
    response = env.client.post(
        "/v1/wechat/worker/result",
        json={"worker_id": "worker-1", "task_id": TASK, "failed": True, "error": "failed"},
        headers=AUTH,
    )
    assert response.status_code == 200
    dispatch(env)
    assert env.sender.calls == []


def test_progress_waits_for_initial_ack(env):
    add_task(env)
    assert claim(env).json()["claimed"] is True
    queue_ack(env)
    with env.ledger.connection() as db:
        db.execute(
            "UPDATE replies SET next_attempt_at=? WHERE idempotency_key=?",
            ("2099-01-01T00:00:00Z", f"video-ack:{EVENT}"),
        )
    result = env.replies.dispatch(KEY)
    assert result["queued"] is True
    assert env.sender.calls == []
    with env.ledger.connection() as db:
        db.execute("UPDATE replies SET next_attempt_at=NULL")
    env.replies.dispatch(KEY)
    assert [call["idempotency_key"] for call in env.sender.calls] == [f"video-ack:{EVENT}", KEY]


@pytest.mark.parametrize("value", ["false", "0", "off", "FALSE"])
def test_feature_flag_disables_progress(env, monkeypatch, value):
    assert env.client.get("/healthz").json()["video_progress_updates_enabled"] is True
    monkeypatch.setenv("WECHAT_BRIDGE_VIDEO_PROGRESS_UPDATES_ENABLED", value)
    assert load_settings().video_progress_updates_enabled is False
    assert env.client.get("/healthz").json()["video_progress_updates_enabled"] is False
    add_task(env)
    response = claim(env)
    assert response.status_code == 200
    assert response.json()["claimed"] is True
    dispatch(env)
    assert progress(env) == []
    assert env.sender.calls == []


def test_disabling_flag_suppresses_already_queued_progress(env, monkeypatch):
    add_task(env)
    assert claim(env).json()["claimed"] is True
    monkeypatch.setenv("WECHAT_BRIDGE_VIDEO_PROGRESS_UPDATES_ENABLED", "false")
    dispatch(env)
    assert env.sender.calls == []
    assert progress(env)[0]["last_error"] == "video_progress_suppressed"


@pytest.mark.parametrize("failure", ["busy", "exception"])
def test_claim_returns_while_phone_lock_is_held_and_delivery_fails(env, monkeypatch, failure):
    add_task(env)
    if failure == "busy":
        env.sender.response = {
            "success": False,
            "error": "device_busy",
            "safe_to_retry": True,
        }
    else:
        env.sender.response = RuntimeError("sender failed")

    lock = DeviceLock("phone", env.tmp_path)
    assert lock.acquire()
    acquire = Mock(side_effect=AssertionError("claim must not acquire phone lock"))
    dispatch_mock = Mock(side_effect=AssertionError("claim must not dispatch replies"))
    original_dispatch = env.replies.dispatch
    try:
        with monkeypatch.context() as patch:
            patch.setattr(DeviceLock, "acquire", acquire)
            patch.setattr(env.replies, "dispatch", dispatch_mock)
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(claim, env)
                response = future.result(timeout=3)
        assert response.status_code == 200
        assert response.json()["claimed"] is True
        acquire.assert_not_called()
        dispatch_mock.assert_not_called()
        assert env.sender.calls == []
        assert progress(env)[0]["status"] == "queued"
    finally:
        lock.release()

    assert env.replies.dispatch == original_dispatch
    dispatch(env)
    assert len(env.sender.calls) == 1
    if failure == "busy":
        assert progress(env)[0]["status"] == "not_submitted"
        callback(env, status="sent")
        with env.ledger.connection() as db:
            db.execute("UPDATE replies SET next_attempt_at=NULL")
        env.replies.dispatch_due()
        assert len(env.sender.calls) == 1
        assert progress(env)[0]["last_error"] == "video_progress_suppressed"


def test_claim_does_not_wait_for_blocking_sender(env, monkeypatch):
    add_task(env)
    entered = threading.Event()
    release = threading.Event()

    def blocking_send(**kwargs):
        entered.set()
        release.wait(timeout=5)
        return {"success": True, "sent_count": 1}

    monkeypatch.setattr(env.sender, "send", blocking_send)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(claim, env).result(timeout=3)
        assert response.json()["claimed"] is True
        assert not entered.is_set()
        assert len(progress(env)) == 1
    finally:
        release.set()


@pytest.mark.parametrize("kind", ["none", "mock", "missing", "mock_ledger_none"])
def test_claim_handles_missing_or_mocked_replies(env, kind):
    add_task(env)
    if kind == "none":
        env.queue.replies = None
    elif kind == "missing":
        del env.queue.replies
    elif kind == "mock":
        env.queue.replies = Mock()
    else:
        env.queue.replies = Mock(spec=ReplyService)
    if kind in {"none", "mock_ledger_none"}:
        env.queue.ledger = None
    status, body = env.queue.claim(worker_id="worker-1")
    assert status == 200
    assert body["claimed"] is True
    assert env.sender.calls == []
    if kind == "mock":
        env.queue.replies.enqueue.assert_not_called()


def test_progress_enqueue_failure_does_not_fail_claim(env, monkeypatch):
    add_task(env)
    monkeypatch.setattr(
        env.replies,
        "enqueue_or_get",
        Mock(side_effect=RuntimeError("ledger unavailable")),
    )
    response = claim(env)
    assert response.status_code == 200
    assert response.json()["claimed"] is True
    assert progress(env) == []
