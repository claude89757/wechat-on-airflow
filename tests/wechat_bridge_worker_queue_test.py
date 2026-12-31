"""Astra worker queue: atomic claim, idempotent enqueue, lease reclaim, result routing."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import wechat_bridge.app as bridge_app
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import load_settings
from wechat_bridge.worker_queue import WorkerQueueService, WorkerQueueStore, astra_task_eligible


class FakeSender:
    def __init__(self):
        self.calls = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "success": True,
            "sent_count": len(kwargs.get("messages") or [1]),
            "receiver": kwargs.get("receiver"),
        }

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


def _video_payload(**overrides):
    payload = {
        "event_id": "event-video-1",
        "task_id": "task-video-1",
        "chat_name": "Tt",
        "sender": "Tt",
        "is_group": False,
        "message_type": "video",
        "event_type": "video_task_created",
        "text": "[视频]",
        "google_drive_file_id": "drive-file-1",
        "google_drive_web_view_link": "https://drive.example.test/file-1",
        "drive_filename": "私聊-Tt_eventvideo1.mp4",
        "callback_path": "/v1/wechat/video-callback/lease-token",
        "callback_url": "https://bridge.example.test/v1/wechat/video-callback/lease-token",
        "task_lease_expires_at": "2026-12-31T08:00:00Z",
    }
    payload.update(overrides)
    return payload


def _client(tmp_path, sender, **env_overrides):
    env = {
        "WECHAT_BRIDGE_DISABLE_LOOP": "1",
        "WECHAT_REPLY_API_TOKEN": "reply-token",
        "WECHAT_ALLOWED_DEVICE_NAME": "phone",
        "WECHAT_BRIDGE_LEDGER_PATH": str(tmp_path / "ledger.sqlite3"),
        "WECHAT_BRIDGE_MEDIA_DIR": str(tmp_path / "media"),
        "WECHAT_BRIDGE_WORKER_QUEUE_PATH": str(tmp_path / "worker_queue.sqlite3"),
        "WECHAT_DEVICE_LOCK_DIR": str(tmp_path),
        "WECHAT_BRIDGE_ALLOWLIST": "Tt",
        "WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED": "true",
        "WECHAT_BRIDGE_WORKER_CLAIM_TTL_SECONDS": "300",
    }
    env.update(env_overrides)
    patcher = patch.dict(os.environ, env, clear=False)
    patcher.start()
    settings = load_settings()
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    ledger = BridgeLedger(settings.ledger_path)
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=ReplyService(ledger, sender, "phone"),
    )
    bridge_app.RUNTIME = runtime
    bridge_app.WORKER_QUEUE = WorkerQueueService.from_runtime(runtime)
    client = TestClient(bridge_app.app)
    return client, patcher, sender, runtime


def _auth():
    return {"Authorization": "Bearer reply-token"}


def _expire_claim(queue_path: Path, event_id: str) -> None:
    connection = sqlite3.connect(str(queue_path))
    try:
        connection.execute(
            "UPDATE worker_tasks SET claim_expires_at=? WHERE event_id=?",
            ("2020-01-01T00:00:00Z", event_id),
        )
        connection.commit()
    finally:
        connection.close()


def test_plain_text_and_group_consultation_are_not_astra_queue_tasks():
    assert astra_task_eligible(_video_payload()) is True
    assert (
        astra_task_eligible(
            {
                "event_id": "follow-1",
                "task_id": "task-video-1",
                "chat_name": "Tt",
                "message_type": "text",
                "event_type": "video_follow_up",
                "text": "再剪短一点",
            }
        )
        is True
    )
    assert (
        astra_task_eligible(
            {
                "event_id": "text-1",
                "chat_name": "Tt",
                "sender": "Tt",
                "message_type": "text",
                "event_type": "text",
                "text": "今晚有场吗",
            }
        )
        is False
    )
    assert (
        astra_task_eligible(
            {
                "event_id": "group-1",
                "chat_name": "Zacks交流",
                "sender": "Alice",
                "is_group": True,
                "message_type": "text",
                "event_type": "text",
                "text": "@Zacks 怎么收费",
            }
        )
        is False
    )


def test_worker_dispatch_defaults_off_and_blocks_queue_api(tmp_path):
    sender = FakeSender()
    client, patcher, sender, _runtime = _client(
        tmp_path,
        sender,
        WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED="",
    )
    try:
        health = client.get("/healthz")
        assert health.status_code == 200
        payload = health.json()
        assert payload["worker_dispatch_enabled"] is False
        assert payload["worker_queue"] is True
        assert payload["worker_queue_counts"]["queued"] == 0
        assert "companion" in payload
        assert "task_lease_ttl_seconds" in payload
        denied = client.post(
            "/v1/wechat/worker/enqueue",
            headers=_auth(),
            json=_video_payload(),
        )
        assert denied.status_code == 503
        assert denied.json()["error"] == "worker_dispatch_disabled"
        reply = client.post(
            "/v1/wechat/reply",
            headers=_auth(),
            json={
                "receiver": "Tt",
                "messages": ["收到"],
                "idempotency_key": "flag-off-reply",
            },
        )
        assert reply.status_code == 200
        assert sender.calls[0]["receiver"] == "Tt"
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


def test_enqueue_is_idempotent_on_event_id(tmp_path):
    client, patcher, _sender, _runtime = _client(tmp_path, FakeSender())
    try:
        first = client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_video_payload())
        second = client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_video_payload())
        assert first.status_code == 200
        assert first.json()["duplicate"] is False
        assert first.json()["task"]["status"] == "queued"
        assert second.status_code == 200
        assert second.json()["duplicate"] is True
        assert second.json()["task"]["event_id"] == "event-video-1"
        rejected = client.post(
            "/v1/wechat/worker/enqueue",
            headers=_auth(),
            json={
                "event_id": "plain-text-1",
                "task_id": "unused",
                "chat_name": "Tt",
                "sender": "Tt",
                "message_type": "text",
                "event_type": "text",
                "text": "你好",
            },
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"] == "not_astra_task"
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


def test_concurrent_claims_of_the_same_task_only_one_wins(tmp_path):
    store = WorkerQueueStore(tmp_path / "worker_queue.sqlite3")
    store.enqueue(_video_payload())
    winners: list[str] = []
    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def claim(worker_id: str) -> None:
        barrier.wait()
        outcome, row = store.claim(worker_id=worker_id, task_id="task-video-1")
        outcomes.append(outcome)
        if outcome == "claimed" and row is not None:
            winners.append(worker_id)

    threads = [
        threading.Thread(target=claim, args=("Astra-处理1",)),
        threading.Thread(target=claim, args=("Astra-处理2",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert winners in (["Astra-处理1"], ["Astra-处理2"])
    assert outcomes.count("claimed") == 1
    stored = store.get_by_event("event-video-1")
    assert stored is not None
    assert stored["status"] == "claimed"
    assert stored["worker_id"] in {"Astra-处理1", "Astra-处理2"}


def test_expired_claim_returns_task_to_queued(tmp_path):
    store = WorkerQueueStore(tmp_path / "worker_queue.sqlite3")
    store.enqueue(_video_payload())
    outcome, claimed = store.claim(worker_id="Astra-处理1", task_id="task-video-1")
    assert outcome == "claimed"
    assert claimed is not None
    _expire_claim(store.path, "event-video-1")
    reclaimed = store.reclaim_expired_claims()
    assert reclaimed == 1
    queued = store.get_by_event("event-video-1")
    assert queued is not None
    assert queued["status"] == "queued"
    assert queued["worker_id"] is None
    second, row = store.claim(worker_id="Astra-处理2", task_id="task-video-1")
    assert second == "claimed"
    assert row is not None
    assert row["worker_id"] == "Astra-处理2"


def test_result_rejected_for_wrong_worker_or_wrong_task_id(tmp_path):
    client, patcher, sender, _runtime = _client(tmp_path, FakeSender())
    try:
        client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_video_payload())
        claimed = client.post(
            "/v1/wechat/worker/claim",
            headers=_auth(),
            json={"worker_id": "Astra-处理1", "task_id": "task-video-1"},
        )
        assert claimed.status_code == 200
        wrong_worker = client.post(
            "/v1/wechat/worker/result",
            headers=_auth(),
            json={
                "worker_id": "Astra-处理2",
                "task_id": "task-video-1",
                "messages": ["不该发出"],
            },
        )
        assert wrong_worker.status_code == 403
        assert wrong_worker.json()["error"] == "claim_not_owned"
        wrong_task = client.post(
            "/v1/wechat/worker/result",
            headers=_auth(),
            json={
                "worker_id": "Astra-处理1",
                "task_id": "task-other",
                "event_id": "event-video-1",
                "messages": ["不该发出"],
            },
        )
        assert wrong_task.status_code == 409
        assert wrong_task.json()["error"] == "task_mismatch"
        mismatch_receiver = client.post(
            "/v1/wechat/worker/result",
            headers=_auth(),
            json={
                "worker_id": "Astra-处理1",
                "task_id": "task-video-1",
                "receiver": "OtherChat",
                "messages": ["不该发出"],
            },
        )
        assert mismatch_receiver.status_code == 403
        assert mismatch_receiver.json()["error"] == "receiver_mismatch"
        assert sender.calls == []
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


def test_result_routes_reply_to_original_conversation_only(tmp_path):
    client, patcher, sender, _runtime = _client(tmp_path, FakeSender())
    try:
        client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_video_payload())
        client.post(
            "/v1/wechat/worker/enqueue",
            headers=_auth(),
            json=_video_payload(
                event_id="event-video-2",
                task_id="task-video-2",
                chat_name="OtherUser",
                sender="OtherUser",
                google_drive_file_id="drive-file-2",
            ),
        )
        first = client.post(
            "/v1/wechat/worker/claim",
            headers=_auth(),
            json={"worker_id": "Astra-处理1", "task_id": "task-video-1"},
        )
        second = client.post(
            "/v1/wechat/worker/claim",
            headers=_auth(),
            json={"worker_id": "Astra-处理2", "task_id": "task-video-2"},
        )
        assert first.json()["task"]["chat_name"] == "Tt"
        assert second.json()["task"]["chat_name"] == "OtherUser"
        result = client.post(
            "/v1/wechat/worker/result",
            headers=_auth(),
            json={
                "worker_id": "Astra-处理1",
                "task_id": "task-video-1",
                "messages": ["看好了"],
                "idempotency_key": "result-1",
            },
        )
        assert result.status_code == 200
        assert result.json()["receiver"] == "Tt"
        assert result.json()["task_id"] == "task-video-1"
        assert [call["receiver"] for call in sender.calls] == ["Tt"]
        stored = bridge_app.WORKER_QUEUE.store.get_by_event("event-video-1")
        other = bridge_app.WORKER_QUEUE.store.get_by_event("event-video-2")
        assert stored is not None and stored["status"] == "done"
        assert other is not None and other["status"] == "claimed"
        assert other["chat_name"] == "OtherUser"
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


def test_same_user_sticks_to_free_worker_without_blocking_other_users(tmp_path):
    store = WorkerQueueStore(tmp_path / "worker_queue.sqlite3")
    store.enqueue(_video_payload())
    store.enqueue(
        _video_payload(
            event_id="event-follow-1",
            task_id="task-video-1",
            message_type="text",
            event_type="video_follow_up",
            text="再详细一点",
        )
    )
    store.enqueue(
        _video_payload(
            event_id="event-video-2",
            task_id="task-video-2",
            chat_name="OtherUser",
            sender="OtherUser",
        )
    )
    first, claimed = store.claim(worker_id="Astra-处理1", task_id="task-video-1")
    assert first == "claimed"
    assert claimed is not None
    assert claimed["event_id"] == "event-video-1"
    store.finish(event_id=str(claimed["event_id"]), worker_id="Astra-处理1", status="done")
    sticky, follow = store.claim(worker_id="Astra-处理1")
    other, other_task = store.claim(worker_id="Astra-处理2")
    assert sticky == "claimed"
    assert follow is not None
    assert follow["event_id"] == "event-follow-1"
    assert other == "claimed"
    assert other_task is not None
    assert other_task["event_id"] == "event-video-2"


def test_worker_api_requires_bearer_token(tmp_path):
    client, patcher, _sender, _runtime = _client(tmp_path, FakeSender())
    try:
        denied = client.post("/v1/wechat/worker/claim", json={"worker_id": "Astra-处理1"})
        assert denied.status_code == 401
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None
