"""Two- and three-worker contention, lease recovery, stickiness, and isolation."""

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
from wechat_bridge.worker_queue import WorkerQueueStore


class FakeSender:
    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def send(self, **kwargs):
        with self._lock:
            self.calls.append(kwargs)
        return {
            "success": True,
            "sent_count": len(kwargs.get("messages") or [1]),
            "receiver": kwargs.get("receiver"),
        }

    def status(self, idempotency_key, payload_hash_value):
        return {"status": "not_found"}


def _payload(**overrides):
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
        "WECHAT_BRIDGE_ALLOWLIST": "Tt,Ann,Bo",
        "WECHAT_BRIDGE_GROUP_PREFIXES": "Zacks",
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


def _set_claim_expiry(queue_path: Path, event_id: str, expires_at: str) -> None:
    connection = sqlite3.connect(str(queue_path))
    try:
        connection.execute(
            "UPDATE worker_tasks SET claim_expires_at=? WHERE event_id=?",
            (expires_at, event_id),
        )
        connection.commit()
    finally:
        connection.close()


def _enqueue_many(store: WorkerQueueStore) -> list[dict]:
    tasks = [
        _payload(event_id="p-tt", task_id="task-tt", chat_name="Tt", sender="Tt"),
        _payload(event_id="p-ann", task_id="task-ann", chat_name="Ann", sender="Ann"),
        _payload(event_id="p-bo", task_id="task-bo", chat_name="Bo", sender="Bo"),
        _payload(
            event_id="g-alice",
            task_id="task-alice",
            chat_name="Zacks交流",
            sender="Alice",
            is_group=True,
        ),
        _payload(
            event_id="g-bob",
            task_id="task-bob",
            chat_name="Zacks交流",
            sender="Bob",
            is_group=True,
        ),
        _payload(
            event_id="g-cara",
            task_id="task-cara",
            chat_name="Zacks视频测试",
            sender="Cara",
            is_group=True,
        ),
        _payload(
            event_id="p-tt-follow",
            task_id="task-tt",
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            event_type="video_follow_up",
            text="再剪短一点",
        ),
        _payload(
            event_id="g-alice-follow",
            task_id="task-alice",
            chat_name="Zacks交流",
            sender="Alice",
            is_group=True,
            message_type="text",
            event_type="video_follow_up",
            text="步伐再慢一点",
        ),
        _payload(event_id="p-ann-2", task_id="task-ann-2", chat_name="Ann", sender="Ann"),
    ]
    for item in tasks:
        outcome, _row = store.enqueue(item)
        assert outcome == "inserted"
    return tasks


def test_three_workers_claim_every_task_once_without_loss(tmp_path):
    store = WorkerQueueStore(tmp_path / "worker_queue.sqlite3")
    tasks = _enqueue_many(store)
    claimed: dict[str, str] = {}
    lock = threading.Lock()
    barrier = threading.Barrier(3)
    workers = ("Astra-处理1", "Astra-处理2", "Astra-处理3")

    def drain(worker_id: str) -> None:
        barrier.wait()
        while True:
            outcome, row = store.claim(worker_id=worker_id)
            if outcome == "claimed" and row is not None:
                event_id = str(row["event_id"])
                with lock:
                    assert event_id not in claimed
                    claimed[event_id] = worker_id
                store.finish(event_id=event_id, worker_id=worker_id, status="done")
                continue
            if outcome in {"empty", "unavailable", "conflict", "held"}:
                owned = [
                    event_id for event_id, owner in list(claimed.items()) if owner == worker_id
                ]
                finished_any = False
                for event_id in owned:
                    current = store.get_by_event(event_id)
                    if current is not None and current["status"] in {"claimed", "processing"}:
                        store.finish(event_id=event_id, worker_id=worker_id, status="done")
                        finished_any = True
                if finished_any:
                    continue
                if outcome == "empty":
                    return
                continue
            raise AssertionError(f"unexpected claim outcome {outcome}")

    threads = [threading.Thread(target=drain, args=(worker_id,)) for worker_id in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    expected = {item["event_id"] for item in tasks}
    assert set(claimed) == expected
    assert len(claimed) == len(tasks)
    for item in tasks:
        stored = store.get_by_event(item["event_id"])
        assert stored is not None
        assert stored["status"] == "done"
        assert stored["chat_name"] == item["chat_name"]


def test_heartbeat_protects_slow_worker_from_reclaim(tmp_path):
    store = WorkerQueueStore(tmp_path / "worker_queue.sqlite3")
    store.enqueue(_payload())
    outcome, claimed = store.claim(worker_id="Astra-处理1", task_id="task-video-1", ttl_seconds=30)
    assert outcome == "claimed"
    assert claimed is not None
    first_expiry = str(claimed["claim_expires_at"])
    beat, processing = store.heartbeat(
        worker_id="Astra-处理1", task_id="task-video-1", ttl_seconds=300
    )
    assert beat == "extended"
    assert processing is not None
    assert processing["status"] == "processing"
    assert str(processing["claim_expires_at"]) >= first_expiry
    stolen, _row = store.claim(worker_id="Astra-处理2", task_id="task-video-1")
    assert stolen == "unavailable"
    held = store.get_by_event("event-video-1")
    assert held is not None
    assert held["worker_id"] == "Astra-处理1"
    assert held["status"] == "processing"


def test_expired_claim_recovers_and_late_result_is_rejected(tmp_path):
    sender = FakeSender()
    client, patcher, sender, runtime = _client(tmp_path, sender)
    try:
        queued = client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_payload())
        assert queued.status_code == 200
        first = client.post(
            "/v1/wechat/worker/claim",
            headers=_auth(),
            json={"worker_id": "Astra-处理1", "task_id": "task-video-1"},
        )
        assert first.status_code == 200
        _expire_claim(runtime.worker_queue.store.path, "event-video-1")
        recovered = client.post(
            "/v1/wechat/worker/claim",
            headers=_auth(),
            json={"worker_id": "Astra-处理2", "task_id": "task-video-1"},
        )
        assert recovered.status_code == 200
        assert recovered.json()["task"]["worker_id"] == "Astra-处理2"
        done = client.post(
            "/v1/wechat/worker/result",
            headers=_auth(),
            json={
                "worker_id": "Astra-处理2",
                "task_id": "task-video-1",
                "messages": ["二号完成"],
                "idempotency_key": "recover-2",
            },
        )
        assert done.status_code == 200
        late = client.post(
            "/v1/wechat/worker/result",
            headers=_auth(),
            json={
                "worker_id": "Astra-处理1",
                "task_id": "task-video-1",
                "messages": ["过期结果"],
                "idempotency_key": "late-1",
            },
        )
        assert late.status_code in {403, 410}
        assert [call["receiver"] for call in sender.calls] == ["Tt"]
        assert sender.calls[0]["messages"] == ["二号完成"]
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


def test_duplicate_enqueue_and_duplicate_result_are_idempotent(tmp_path):
    sender = FakeSender()
    client, patcher, sender, _runtime = _client(tmp_path, sender)
    try:
        first = client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_payload())
        second = client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_payload())
        assert first.json()["duplicate"] is False
        assert second.json()["duplicate"] is True
        client.post(
            "/v1/wechat/worker/claim",
            headers=_auth(),
            json={"worker_id": "Astra-处理1", "task_id": "task-video-1"},
        )
        payload = {
            "worker_id": "Astra-处理1",
            "task_id": "task-video-1",
            "messages": ["只发一次"],
            "idempotency_key": "once-1",
        }
        one = client.post("/v1/wechat/worker/result", headers=_auth(), json=payload)
        two = client.post("/v1/wechat/worker/result", headers=_auth(), json=payload)
        assert one.status_code == 200
        assert two.status_code == 200
        assert two.json()["replayed"] is True
        assert len(sender.calls) == 1
        health = client.get("/healthz").json()
        assert health["worker_queue_counts"]["done"] == 1
        assert health["worker_queue_counts"]["queued"] == 0
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


def test_concurrent_results_never_cross_private_or_group_sessions(tmp_path):
    sender = FakeSender()
    client, patcher, sender, _runtime = _client(tmp_path, sender)
    jobs = [
        _payload(event_id="iso-tt", task_id="iso-task-tt", chat_name="Tt", sender="Tt"),
        _payload(event_id="iso-ann", task_id="iso-task-ann", chat_name="Ann", sender="Ann"),
        _payload(
            event_id="iso-alice",
            task_id="iso-task-alice",
            chat_name="Zacks交流",
            sender="Alice",
            is_group=True,
        ),
        _payload(
            event_id="iso-bob",
            task_id="iso-task-bob",
            chat_name="Zacks交流",
            sender="Bob",
            is_group=True,
        ),
        _payload(
            event_id="iso-cara",
            task_id="iso-task-cara",
            chat_name="Zacks视频测试",
            sender="Cara",
            is_group=True,
        ),
    ]
    try:
        for item in jobs:
            assert (
                client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=item).status_code
                == 200
            )
        workers = ("Astra-处理1", "Astra-处理2", "Astra-处理3")
        claimed = []
        for index, item in enumerate(jobs):
            worker_id = workers[index % 3]
            response = client.post(
                "/v1/wechat/worker/claim",
                headers=_auth(),
                json={"worker_id": worker_id, "task_id": item["task_id"]},
            )
            assert response.status_code == 200
            claimed.append((worker_id, item))
        barrier = threading.Barrier(len(claimed))
        errors: list[str] = []

        def submit(worker_id: str, item: dict) -> None:
            barrier.wait()
            response = client.post(
                "/v1/wechat/worker/result",
                headers=_auth(),
                json={
                    "worker_id": worker_id,
                    "task_id": item["task_id"],
                    "event_id": item["event_id"],
                    "messages": [f"reply-{item['event_id']}"],
                    "idempotency_key": f"iso-{item['event_id']}",
                },
            )
            if response.status_code != 200 or response.json().get("receiver") != item["chat_name"]:
                errors.append(f"{item['event_id']}:{response.status_code}:{response.text}")

        threads = [
            threading.Thread(target=submit, args=(worker_id, item)) for worker_id, item in claimed
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        routed = {(call["receiver"], call["messages"][0]) for call in sender.calls}
        expected = {
            (
                item["chat_name"],
                f"@{item['sender']} reply-{item['event_id']}"
                if item["is_group"]
                else f"reply-{item['event_id']}",
            )
            for item in jobs
        }
        assert routed == expected
        assert len(sender.calls) == len(jobs)
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


def test_same_user_stickiness_does_not_block_other_users_on_busy_workers(tmp_path):
    store = WorkerQueueStore(tmp_path / "worker_queue.sqlite3")
    store.enqueue(_payload(event_id="stick-a", task_id="stick-task-a", chat_name="Tt", sender="Tt"))
    first, claimed = store.claim(worker_id="Astra-处理1", task_id="stick-task-a")
    assert first == "claimed"
    assert claimed is not None
    store.finish(event_id="stick-a", worker_id="Astra-处理1", status="done")
    store.enqueue(
        _payload(
            event_id="stick-a-follow",
            task_id="stick-task-a",
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            event_type="video_follow_up",
            text="再详细一点",
        )
    )
    store.enqueue(
        _payload(event_id="stick-b", task_id="stick-task-b", chat_name="Ann", sender="Ann")
    )
    store.enqueue(
        _payload(
            event_id="stick-c",
            task_id="stick-task-c",
            chat_name="Zacks交流",
            sender="Alice",
            is_group=True,
        )
    )
    sticky, follow = store.claim(worker_id="Astra-处理1")
    other, other_task = store.claim(worker_id="Astra-处理2")
    third, third_task = store.claim(worker_id="Astra-处理3")
    assert sticky == "claimed"
    assert follow is not None
    assert follow["event_id"] == "stick-a-follow"
    remaining = {other_task["event_id"], third_task["event_id"]}
    assert remaining == {"stick-b", "stick-c"}
    busy, blocked = store.claim(worker_id="Astra-处理1")
    assert busy == "empty"
    assert blocked is None


def test_default_off_flag_blocks_runtime_enqueue_and_queue_api(tmp_path):
    sender = FakeSender()
    client, patcher, sender, runtime = _client(
        tmp_path,
        sender,
        WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED="false",
        GROK_BOT_WEBHOOK_URL="https://example.invalid/hook",
    )
    delivered = []

    def fake_deliver(*_args, **_kwargs):
        delivered.append(_args[1] if len(_args) > 1 else _kwargs.get("payload"))

    try:
        runtime.ledger.record_inbound(
            {
                "event_id": "off-video-1",
                "chat_name": "Tt",
                "sender": "Tt",
                "message_type": "video",
                "text": "[视频]",
                "received_at": "2026-12-31T07:00:00Z",
                "google_drive_file_id": "drive-off",
                "delivery_status": "pending_webhook",
            }
        )
        runtime.ledger.issue_task_lease(
            chat_name="Tt",
            sender="Tt",
            event_id="off-video-1",
            ttl_seconds=1800,
            max_turns=2,
            state="awaiting_option",
        )
        with patch("wechat_bridge.runtime.deliver_with_retry", side_effect=fake_deliver):
            runtime._deliver_webhooks()
        assert len(delivered) == 1
        assert runtime.worker_queue.store.get_by_event("off-video-1") is None
        denied = client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_payload())
        assert denied.status_code == 503
        health = client.get("/healthz").json()
        assert health["worker_dispatch_enabled"] is False
        assert health["ok"] is True
        reply = client.post(
            "/v1/wechat/reply",
            headers=_auth(),
            json={"receiver": "Tt", "messages": ["收到"], "idempotency_key": "off-reply"},
        )
        assert reply.status_code == 200
        assert sender.calls[0]["receiver"] == "Tt"
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


def test_heartbeat_http_extends_claim_before_forced_expiry(tmp_path):
    sender = FakeSender()
    client, patcher, sender, runtime = _client(tmp_path, sender)
    try:
        client.post("/v1/wechat/worker/enqueue", headers=_auth(), json=_payload())
        client.post(
            "/v1/wechat/worker/claim",
            headers=_auth(),
            json={"worker_id": "Astra-处理1", "task_id": "task-video-1"},
        )
        _set_claim_expiry(
            runtime.worker_queue.store.path,
            "event-video-1",
            "2099-01-01T00:00:00Z",
        )
        beat = client.post(
            "/v1/wechat/worker/heartbeat",
            headers=_auth(),
            json={"worker_id": "Astra-处理1", "task_id": "task-video-1"},
        )
        assert beat.status_code == 200
        assert beat.json()["task"]["status"] == "processing"
        other = client.post(
            "/v1/wechat/worker/claim",
            headers=_auth(),
            json={"worker_id": "Astra-处理2", "task_id": "task-video-1"},
        )
        assert other.status_code == 409
        assert sender.calls == []
    finally:
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None
