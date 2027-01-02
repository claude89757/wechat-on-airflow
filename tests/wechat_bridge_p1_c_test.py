"""P1-C worker CLI, redacted diagnostics, and optional direct worker wakes."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest
import requests

import wechat_bridge.app as bridge_app
from tests.wechat_bridge_worker_queue_test import FakeSender, _client, _video_payload
from wechat_bridge import worker_client
from wechat_bridge.settings import load_settings, parse_worker_wake_targets
from wechat_bridge.webhook import sign_body
from wechat_bridge.worker_queue import WorkerQueueService, WorkerQueueStore, wake_event_id

TOKEN = "x2a7x27-$literal-$(whoami)-\\x27"
ENTRY_URL = "https://entry.example.test/wake"
ENTRY_SECRET = "entry-secret-x27"
TARGETS = [
    {
        "worker_id": "astra-worker-1",
        "url": "https://worker1.example.test/private-hook-1",
        "secret": "worker-secret-one-x27",
    },
    {
        "worker_id": "astra-worker-2",
        "url": "https://worker2.example.test/private-hook-2",
        "secret": "worker-secret-two-x27",
    },
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON", raising=False)
    monkeypatch.delenv("GROK_BOT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GROK_BOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("WECHAT_REPLY_API_TOKEN", raising=False)
    parse_worker_wake_targets.cache_clear()
    yield
    parse_worker_wake_targets.cache_clear()


@contextmanager
def bridge(tmp_path, **overrides):
    env = {"WECHAT_REPLY_API_TOKEN": TOKEN, **overrides}
    client, patcher, sender, runtime = _client(tmp_path, FakeSender(), **env)
    try:
        yield client, sender, runtime
    finally:
        runtime.stop()
        patcher.stop()
        bridge_app.RUNTIME = None
        bridge_app.WORKER_QUEUE = None


@contextmanager
def http_server(handler):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            status, response = handler(self.path, dict(self.headers), body)
            data = response if isinstance(response, bytes) else json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def auth():
    return {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize(
    ("value", "newline"),
    [
        (TOKEN, "\n"),
        (f'"{TOKEN}"', "\r\n"),
        (f"'{TOKEN}'", "\r\n"),
        (f'"{TOKEN}" # inline comment', "\r\n"),
        (f"{TOKEN} # inline comment", "\n"),
    ],
)
def test_env_file_preserves_token_characters(tmp_path, value, newline):
    path = tmp_path / "bridge.env"
    content = newline.join(
        [
            "# comment",
            "",
            "OTHER_TOKEN=ignore-me",
            "# WECHAT_REPLY_API_TOKEN=ignored",
            f"WECHAT_REPLY_API_TOKEN={value}",
            "",
        ]
    )
    path.write_bytes(content.encode())
    assert worker_client.load_token(path) == TOKEN


def test_env_file_export_hash_and_mismatched_quotes(tmp_path):
    path = tmp_path / "bridge.env"
    path.write_bytes(b"export WECHAT_REPLY_API_TOKEN='x#2 7'\r\n")
    assert worker_client.load_token(path) == "x#2 7"
    path.write_text("WECHAT_REPLY_API_TOKEN=\"x27'\n")
    assert worker_client.load_token(path) == "\"x27'"


def test_environment_takes_precedence_over_file(tmp_path, monkeypatch):
    monkeypatch.setenv("WECHAT_REPLY_API_TOKEN", TOKEN + "\r\n")
    assert worker_client.load_token(tmp_path / "missing.env") == TOKEN


def assert_no_token(capsys, *extra):
    captured = capsys.readouterr()
    for secret in (TOKEN, *extra):
        assert secret not in captured.out
        assert secret not in captured.err
    return captured


def test_cli_claim_heartbeat_and_result_use_worker_api(tmp_path, monkeypatch, capsys):
    env_file = tmp_path / "bridge.env"
    env_file.write_bytes(f"# test\r\nWECHAT_REPLY_API_TOKEN='{TOKEN}'\r\n".encode())
    calls = []
    with bridge(tmp_path) as (client, sender, _runtime):
        for index in (1, 2):
            response = client.post(
                "/v1/wechat/worker/enqueue",
                headers=auth(),
                json=_video_payload(event_id=f"event-{index}", task_id=f"task-{index}"),
            )
            assert response.status_code == 200

        def forward(path, headers, body):
            authorization = next(
                (value for key, value in headers.items() if key.lower() == "authorization"), ""
            )
            calls.append((path, json.loads(body)))
            response = client.post(
                path,
                content=body,
                headers={"Authorization": authorization, "Content-Type": "application/json"},
            )
            return response.status_code, response.content

        settings = replace(load_settings(), reply_token=TOKEN)
        monkeypatch.delenv("WECHAT_REPLY_API_TOKEN", raising=False)
        monkeypatch.setattr(bridge_app, "load_settings", lambda: settings)
        with http_server(forward) as base:
            common = [
                "--worker-id",
                "astra-worker-1",
                "--base-url",
                base,
                "--env-file",
                str(env_file),
            ]
            assert worker_client.main(["claim", *common, "--task-id", "task-1"]) == 0
            claimed = json.loads(assert_no_token(capsys).out)
            assert claimed["claimed"] is True
            assert claimed["task"]["task_id"] == "task-1"

            assert (
                worker_client.main(
                    [
                        "heartbeat",
                        *common,
                        "--task-id",
                        "task-1",
                        "--lease-token",
                        "lease-secret",
                    ]
                )
                == 0
            )
            heartbeat = json.loads(assert_no_token(capsys, "lease-secret").out)
            assert heartbeat["task"]["status"] == "processing"

            assert (
                worker_client.main(
                    [
                        "result",
                        *common,
                        "--task-id",
                        "task-1",
                        "--status",
                        "done",
                        "--summary",
                        "完成了",
                    ]
                )
                == 0
            )
            assert json.loads(assert_no_token(capsys).out)["status"] == "done"

            assert worker_client.main(["claim", *common]) == 0
            assert json.loads(assert_no_token(capsys).out)["task"]["task_id"] == "task-2"
            assert (
                worker_client.main(
                    [
                        "result",
                        *common,
                        "--task-id",
                        "task-2",
                        "--status",
                        "failed",
                        "--error",
                        "processing failed",
                    ]
                )
                == 0
            )
            assert json.loads(assert_no_token(capsys).out)["status"] == "failed"

            process = subprocess.run(
                [sys.executable, "-m", "wechat_bridge.worker_client", "claim", *common],
                capture_output=True,
                text=True,
                timeout=20,
                env=dict(os.environ),
            )
            assert process.returncode == 0, process.stderr
            assert json.loads(process.stdout)["claimed"] is False
            assert TOKEN not in process.stdout + process.stderr

    assert calls[0] == (
        "/v1/wechat/worker/claim",
        {"worker_id": "astra-worker-1", "task_id": "task-1"},
    )
    assert calls[1] == (
        "/v1/wechat/worker/heartbeat",
        {"worker_id": "astra-worker-1", "task_id": "task-1"},
    )
    assert calls[2] == (
        "/v1/wechat/worker/result",
        {
            "messages": ["完成了"],
            "worker_id": "astra-worker-1",
            "task_id": "task-1",
            "failed": False,
        },
    )
    assert calls[3] == ("/v1/wechat/worker/claim", {"worker_id": "astra-worker-1"})
    assert calls[4][1]["failed"] is True
    assert calls[4][1]["error"] == "processing failed"
    assert len(sender.calls) == 1


def fake_session(monkeypatch, *, status=200, body=None, error=None):
    response = Mock()
    response.status_code = status
    response.content = (
        body if isinstance(body, bytes) else json.dumps(body or {"success": True}).encode()
    )
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    if error is not None:
        session.post.side_effect = error
    else:
        session.post.return_value = response
    monkeypatch.setattr(worker_client, "session_for_url", lambda _url: session)
    return session


def test_result_json_maps_to_result_schema(monkeypatch, capsys):
    monkeypatch.setenv("WECHAT_REPLY_API_TOKEN", TOKEN)
    session = fake_session(monkeypatch)
    data = {
        "file_id": "drive-1",
        "caption": "成片",
        "filename": "video.mp4",
        "idempotency_key": "key-1",
    }
    code = worker_client.main(
        [
            "result",
            "--worker-id",
            "worker",
            "--task-id",
            "task",
            "--status",
            "done",
            "--result-json",
            json.dumps(data),
        ]
    )
    assert code == 0
    args, kwargs = session.post.call_args
    assert args[0] == "http://127.0.0.1:7002/v1/wechat/worker/result"
    assert json.loads(kwargs["data"]) == {
        **data,
        "worker_id": "worker",
        "task_id": "task",
        "failed": False,
    }
    assert kwargs["timeout"] == 15
    assert kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert_no_token(capsys)


@pytest.mark.parametrize("command", ["claim", "heartbeat", "result"])
@pytest.mark.parametrize("failure", [400, 401, 500, 302, "transport"])
def test_cli_errors_exit_nonzero_and_redact(command, failure, monkeypatch, capsys):
    monkeypatch.setenv("WECHAT_REPLY_API_TOKEN", TOKEN)
    if failure == "transport":
        session = fake_session(
            monkeypatch, error=requests.ConnectionError(f"failed Authorization: Bearer {TOKEN}")
        )
    else:
        session = fake_session(
            monkeypatch,
            status=failure,
            body={"success": False, "error": "invalid_request", "message": f"bad token {TOKEN}"},
        )
    args = [command, "--worker-id", "worker"]
    if command != "claim":
        args += ["--task-id", "task"]
    if command == "result":
        args += ["--status", "failed"]
    assert worker_client.main(args) in (1, 2)
    captured = assert_no_token(capsys)
    assert captured.err.startswith("worker client:")
    if failure != "transport":
        assert f"HTTP {failure}" in captured.err
        assert json.loads(captured.out)["success"] is False
    assert session.post.call_args.kwargs["timeout"] == (15 if command == "result" else 10)


@pytest.mark.parametrize("invalid", ["[]", "{", '{"unknown": "value"}', '{"task_id": "other"}'])
def test_invalid_result_json_does_not_send(invalid, monkeypatch, capsys):
    monkeypatch.setenv("WECHAT_REPLY_API_TOKEN", TOKEN)
    session = fake_session(monkeypatch)
    assert (
        worker_client.main(
            [
                "result",
                "--worker-id",
                "w",
                "--task-id",
                "t",
                "--status",
                "done",
                "--result-json",
                invalid,
            ]
        )
        == 2
    )
    session.post.assert_not_called()
    assert_no_token(capsys)


def test_missing_token_and_parser_errors_are_redacted(tmp_path, monkeypatch, capsys):
    session = fake_session(monkeypatch)
    args = ["claim", "--worker-id", "w", "--env-file", str(tmp_path / "absent")]
    assert worker_client.main(args) == 2
    session.post.assert_not_called()
    monkeypatch.setenv("WECHAT_REPLY_API_TOKEN", TOKEN)
    with pytest.raises(SystemExit) as exc:
        worker_client.main(["result", "--worker-id", "w", "--task-id", "t", "--status", TOKEN])
    assert exc.value.code == 2
    assert_no_token(capsys)


@pytest.mark.parametrize(
    ("authorization", "reason"),
    [
        (None, "missing_header"),
        ("Basic {token}", "invalid_scheme"),
        ("Bearer ", "empty_token"),
        ("Bearer {token}-wrong", "token_mismatch"),
    ],
)
def test_worker_auth_diagnostics(tmp_path, caplog, authorization, reason):
    with bridge(tmp_path, WECHAT_VIDEO_CALLBACK_TOKEN="callback-only") as (client, _, _):
        headers = {}
        if authorization is not None:
            headers["Authorization"] = authorization.format(token=TOKEN)
        with caplog.at_level(logging.WARNING, logger="wechat_bridge.app"):
            for endpoint in ("enqueue", "claim", "heartbeat", "result"):
                payloads = {
                    "enqueue": _video_payload(),
                    "claim": {"worker_id": "w"},
                    "heartbeat": {"worker_id": "w", "task_id": "t"},
                    "result": {"worker_id": "w", "task_id": "t", "failed": True},
                }
                response = client.post(
                    f"/v1/wechat/worker/{endpoint}", headers=headers, json=payloads[endpoint]
                )
                assert response.status_code == 401
                assert response.json()["error"] == "unauthorized"
                assert (
                    f"path=/v1/wechat/worker/{endpoint} status=401 reason={reason}" in caplog.text
                )
    assert len(caplog.records) == 4
    assert TOKEN not in caplog.text
    assert TOKEN[:8] not in caplog.text
    assert "Authorization" not in caplog.text


def test_unconfigured_server_token_diagnostic(tmp_path, caplog):
    with bridge(tmp_path, WECHAT_REPLY_API_TOKEN="") as (client, _, _):
        with caplog.at_level(logging.WARNING, logger="wechat_bridge.app"):
            response = client.post(
                "/v1/wechat/worker/claim", headers=auth(), json={"worker_id": "w"}
            )
        assert response.status_code == 401
    assert "reason=server_token_unconfigured" in caplog.text
    assert TOKEN not in caplog.text


def test_worker_validation_diagnostics_are_redacted(tmp_path, caplog):
    with bridge(tmp_path) as (client, _, _):
        with caplog.at_level(logging.WARNING, logger="wechat_bridge.app"):
            missing = client.post("/v1/wechat/worker/claim", headers=auth(), json={"secret": TOKEN})
            wrong = client.post(
                "/v1/wechat/worker/claim",
                headers=auth(),
                json={"worker_id": [TOKEN], "task_id": TOKEN * 100},
            )
            malformed = client.post(
                "/v1/wechat/worker/heartbeat",
                headers={**auth(), "Content-Type": "application/json"},
                content="{broken",
            )
            client.post("/v1/wechat/worker/enqueue", headers=auth(), json=_video_payload())
            client.post("/v1/wechat/worker/claim", headers=auth(), json={"worker_id": "w"})
            result = client.post(
                "/v1/wechat/worker/result",
                headers=auth(),
                json={"worker_id": "w", "task_id": "task-video-1"},
            )
            for response in (missing, wrong, malformed, result):
                assert response.status_code == 400
            assert missing.json() == {
                "success": False,
                "error": "invalid_request",
                "message": "request payload is invalid",
            }
            before = len(caplog.records)
            other = client.post("/v1/wechat/reply", headers=auth(), json={})
            assert other.status_code == 400
            assert len(caplog.records) == before
    assert "{'field': 'body.worker_id', 'type': 'missing'}" in caplog.text
    assert "{'field': 'body.worker_id', 'type': 'string_type'}" in caplog.text
    assert "{'field': 'body.task_id', 'type': 'string_too_long'}" in caplog.text
    assert "json_invalid" in caplog.text
    assert "body.messages" in caplog.text and "body.file_id" in caplog.text
    assert TOKEN not in caplog.text


def wake_service(tmp_path, *, fallback=True):
    settings = load_settings()
    return WorkerQueueService(
        WorkerQueueStore(tmp_path / "wake.sqlite3"),
        worker_dispatch_enabled=True,
        webhook_url=ENTRY_URL if fallback else "",
        webhook_secret=ENTRY_SECRET,
        worker_wake_targets=settings.worker_wake_targets,
    )


def wait_for_wakes():
    for name in ("worker-queue-wake", "worker-direct-wake"):
        for thread in list(threading.enumerate()):
            if thread.name == name:
                thread.join(timeout=5)
                assert not thread.is_alive()


@pytest.fixture
def webhook_calls(monkeypatch):
    calls = []
    failures = set()
    lock = threading.Lock()

    class Session:
        def post(self, url, *, data, headers, timeout):
            with lock:
                calls.append(
                    {
                        "url": url,
                        "data": data,
                        "payload": json.loads(data),
                        "headers": headers,
                        "timeout": timeout,
                        "thread": threading.current_thread().name,
                    }
                )
            if url in failures:
                raise requests.ConnectionError(f"cannot connect to {url}")
            response = Mock()
            response.status_code = 200
            return response

    monkeypatch.setattr("wechat_bridge.webhook.outbound_session", Session)
    return calls, failures


@pytest.mark.parametrize("configured", [None, "", "[]"])
def test_unconfigured_direct_wake_uses_entry(tmp_path, monkeypatch, webhook_calls, configured):
    if configured is not None:
        monkeypatch.setenv("WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON", configured)
    calls, _ = webhook_calls
    service = wake_service(tmp_path)
    service.enqueue_task(_video_payload())
    assert [call["url"] for call in calls] == [ENTRY_URL]
    assert calls[0]["headers"]["Authorization"] == f"Bearer {ENTRY_SECRET}"
    assert calls[0]["payload"]["event_type"] == "worker_queue_wake"


def test_direct_wakes_are_signed_and_do_not_duplicate_entry(tmp_path, webhook_calls):
    calls, _ = webhook_calls
    with bridge(
        tmp_path,
        WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON=json.dumps(TARGETS),
        GROK_BOT_WEBHOOK_URL=ENTRY_URL,
        GROK_BOT_WEBHOOK_SECRET=ENTRY_SECRET,
    ) as (client, _, _):
        response = client.post("/v1/wechat/worker/enqueue", headers=auth(), json=_video_payload())
        assert response.status_code == 200
        duplicate = client.post("/v1/wechat/worker/enqueue", headers=auth(), json=_video_payload())
        assert duplicate.json()["duplicate"] is True
        wait_for_wakes()
    assert sorted(call["url"] for call in calls) == sorted(target["url"] for target in TARGETS)
    secrets = {target["url"]: target["secret"] for target in TARGETS}
    for call in calls:
        headers = call["headers"]
        secret = secrets[call["url"]]
        assert headers["Authorization"] == f"Bearer {secret}"
        assert headers["X-Wechat-Bridge-Signature"] == sign_body(
            secret, headers["X-Wechat-Bridge-Timestamp"], call["data"]
        )
        assert call["timeout"] == 3
        assert call["thread"] != threading.current_thread().name
        assert call["payload"]["event_id"] == wake_event_id("event-video-1")
        assert call["payload"]["event_type"] == "worker_queue_wake"
        assert "chat_name" not in call["payload"]


def test_all_failed_direct_wakes_fall_back_to_entry(tmp_path, monkeypatch, webhook_calls, caplog):
    monkeypatch.setenv("WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON", json.dumps(TARGETS))
    calls, failures = webhook_calls
    failures.update(target["url"] for target in TARGETS)
    service = wake_service(tmp_path)
    with caplog.at_level(logging.INFO):
        outcome, row = service.enqueue_task(_video_payload())
        wait_for_wakes()
    assert outcome == "inserted"
    assert row["status"] == "queued"
    assert len(calls) == 3
    assert calls[-1]["url"] == ENTRY_URL
    assert calls[-1]["headers"]["Authorization"] == f"Bearer {ENTRY_SECRET}"
    for target in TARGETS:
        assert target["url"] not in caplog.text
        assert target["secret"] not in caplog.text


def test_partial_success_does_not_wake_entry(tmp_path, monkeypatch, webhook_calls):
    monkeypatch.setenv("WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON", json.dumps(TARGETS))
    calls, failures = webhook_calls
    failures.add(TARGETS[0]["url"])
    wake_service(tmp_path).enqueue_task(_video_payload())
    wait_for_wakes()
    assert sorted(call["url"] for call in calls) == sorted(target["url"] for target in TARGETS)


def test_direct_wake_does_not_block_enqueue_and_needs_no_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON", json.dumps(TARGETS[:1]))
    started = threading.Event()
    release = threading.Event()
    delivered = []

    def slow_delivery(url, payload, **_kwargs):
        started.set()
        assert release.wait(timeout=5)
        delivered.append(url)

    monkeypatch.setattr("wechat_bridge.worker_queue.deliver_with_retry", slow_delivery)
    service = wake_service(tmp_path, fallback=False)
    try:
        outcome, _ = service.enqueue_task(_video_payload())
        assert outcome == "inserted"
        assert started.wait(timeout=5)
        assert delivered == []
    finally:
        release.set()
        wait_for_wakes()
    assert delivered == [TARGETS[0]["url"]]


@pytest.mark.parametrize("invalid", ["not-json-secret-x27", '{"secret": "secret-x27"}'])
def test_invalid_direct_config_falls_back(tmp_path, monkeypatch, webhook_calls, caplog, invalid):
    monkeypatch.setenv("WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON", invalid)
    calls, _ = webhook_calls
    with caplog.at_level(logging.WARNING):
        service = wake_service(tmp_path)
        service.enqueue_task(_video_payload())
        assert load_settings().worker_wake_targets == ()
    assert [call["url"] for call in calls] == [ENTRY_URL]
    assert "WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON" in caplog.text
    assert "secret-x27" not in caplog.text


def test_health_reports_only_valid_direct_target_count(tmp_path, monkeypatch, caplog):
    with bridge(tmp_path / "default") as (client, _, _):
        assert client.get("/healthz").json()["direct_worker_wake_targets"] == 0

    invalid = [
        None,
        "bad-entry",
        {"worker_id": "missing", "url": "https://invalid.example.test/secret-url"},
        {"worker_id": "", "url": "https://invalid.example.test", "secret": "invalid-secret"},
        {"worker_id": "w", "url": "ftp://invalid.example.test", "secret": "invalid-secret"},
        {"worker_id": "w", "url": "https://[invalid", "secret": "invalid-secret"},
        {"worker_id": "w", "url": "https://invalid.example.test", "secret": 123},
    ]
    with caplog.at_level(logging.WARNING):
        with bridge(
            tmp_path / "configured",
            WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON=json.dumps([TARGETS[0], *invalid, TARGETS[1]]),
        ) as (client, _, runtime):
            health = client.get("/healthz")
            assert health.status_code == 200
            assert health.json()["direct_worker_wake_targets"] == 2
            assert len(runtime.worker_queue.worker_wake_targets) == 2
    warnings = [
        record
        for record in caplog.records
        if "WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON" in record.getMessage()
    ]
    assert len(warnings) == len(invalid)
    monkeypatch.setenv("WECHAT_BRIDGE_WORKER_WAKE_TARGETS_JSON", json.dumps(TARGETS))
    combined = health.text + caplog.text + repr(load_settings())
    for target in TARGETS:
        assert target["url"] not in combined
        assert target["secret"] not in combined
    assert "invalid-secret" not in combined
    assert "secret-url" not in combined
