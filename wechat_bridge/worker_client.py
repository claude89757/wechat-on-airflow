"""Local CLI for the authenticated Astra worker queue API."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from wechat_bridge.http import hostname_of, session_for_url

TOKEN_ENV = "WECHAT_REPLY_API_TOKEN"
DEFAULT_ENV_FILE = "/etc/wechat-bridge/bridge.env"
RESULT_FIELDS = frozenset(
    {
        "worker_id",
        "task_id",
        "event_id",
        "receiver",
        "messages",
        "file_id",
        "caption",
        "filename",
        "idempotency_key",
        "error",
        "failed",
        "status",
        "summary",
    }
)


class ClientError(ValueError):
    pass


def _redact(text: str, secrets: list[str]) -> str:
    for secret in sorted({item for item in secrets if item}, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return text


def _redact_json(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        return _redact(value, secrets)
    if isinstance(value, list):
        return [_redact_json(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            _redact(str(key), secrets): _redact_json(item, secrets) for key, item in value.items()
        }
    return value


def _parse_value(value: str) -> str:
    value = value.strip("\r\n").strip(" \t").strip("\r\n")
    if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
        return value[1:-1]
    if value[:1] in ("'", '"'):
        quote = value[0]
        end = value.rfind(quote)
        if end > 0:
            rest = value[end + 1 :].strip(" \t")
            if rest.startswith("#"):
                return value[1:end]
        return value
    comment = re.search(r"[ \t]+#", value)
    if comment:
        value = value[: comment.start()].rstrip(" \t")
    return value


def read_token_from_env_file(path: str | Path) -> str:
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            content = handle.read()
    except (OSError, UnicodeError) as exc:
        raise ClientError(f"cannot read env file ({type(exc).__name__})") from None
    token = ""
    for raw_line in content.split("\n"):
        line = raw_line.strip("\r").lstrip(" \t")
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].lstrip(" \t")
        key, separator, value = line.partition("=")
        if separator and key.strip(" \t") == TOKEN_ENV:
            token = _parse_value(value)
    return token


def load_token(env_file: str | Path) -> str:
    token = os.environ.get(TOKEN_ENV, "").strip("\r\n")
    if not token:
        token = read_token_from_env_file(env_file)
    if not token:
        raise ClientError(f"{TOKEN_ENV} is missing")
    if any(ord(char) < 32 or ord(char) == 127 for char in token):
        raise ClientError(f"{TOKEN_ENV} contains invalid control characters")
    return token


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        token = os.environ.get(TOKEN_ENV, "").strip("\r\n")
        if not token:
            env_file = DEFAULT_ENV_FILE
            for index, arg in enumerate(self._argv):
                if arg == "--env-file" and index + 1 < len(self._argv):
                    env_file = self._argv[index + 1]
                elif arg.startswith("--env-file="):
                    env_file = arg.split("=", 1)[1]
            try:
                token = read_token_from_env_file(env_file)
            except ClientError:
                token = ""
        secrets = [token]
        for index, arg in enumerate(self._argv):
            if arg == "--lease-token" and index + 1 < len(self._argv):
                secrets.append(self._argv[index + 1])
            elif arg.startswith("--lease-token="):
                secrets.append(arg.split("=", 1)[1])
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {_redact(message, secrets)}\n")

    _argv: list[str] = []


def _timeout(value: str) -> float:
    try:
        timeout = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a positive number") from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive number")
    return timeout


def build_parser() -> _Parser:
    parser = _Parser(prog="python3 -m wechat_bridge.worker_client", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("claim", "heartbeat", "result"):
        sub = subparsers.add_parser(name)
        sub.add_argument("--worker-id", required=True)
        sub.add_argument("--task-id", required=name != "claim")
        sub.add_argument("--base-url", default="http://127.0.0.1:7002")
        sub.add_argument("--env-file", default=DEFAULT_ENV_FILE)
        sub.add_argument("--timeout", type=_timeout, default=15.0 if name == "result" else 10.0)
        if name == "heartbeat":
            sub.add_argument(
                "--lease-token",
                help="Accepted for compatibility; heartbeat ownership is determined by worker and task",
            )
        if name == "result":
            sub.add_argument("--status", required=True, choices=("done", "failed"))
            sub.add_argument("--summary")
            sub.add_argument("--error")
            sub.add_argument("--result-json", help="JSON object containing worker result fields")
    return parser


def build_payload(args: argparse.Namespace) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if args.command == "result" and args.result_json is not None:
        try:
            extra = json.loads(args.result_json)
        except ValueError:
            raise ClientError("--result-json must be a JSON object") from None
        if not isinstance(extra, dict):
            raise ClientError("--result-json must be a JSON object")
        if set(extra) - RESULT_FIELDS:
            raise ClientError("--result-json contains unsupported fields")
        for key in ("worker_id", "task_id"):
            if key in extra and extra.pop(key) != getattr(args, key):
                raise ClientError(f"--result-json {key} does not match the command line")
        failed = args.status == "failed"
        if "failed" in extra and extra.pop("failed") is not failed:
            raise ClientError("--result-json failed does not match --status")
        if "status" in extra and extra.pop("status") != args.status:
            raise ClientError("--result-json status does not match --status")
        payload.update(extra)
        if "summary" in payload:
            summary = payload.pop("summary")
            if not isinstance(summary, str):
                raise ClientError("--result-json summary must be a string")
            if args.summary is None:
                args.summary = summary

    payload["worker_id"] = args.worker_id
    if args.task_id is not None:
        payload["task_id"] = args.task_id
    if args.command == "result":
        payload["failed"] = args.status == "failed"
        if args.error is not None:
            payload["error"] = args.error
        if args.summary is not None:
            if payload["failed"]:
                if not payload.get("error"):
                    payload["error"] = args.summary
            elif "messages" in payload:
                messages = payload["messages"]
                if not isinstance(messages, list):
                    raise ClientError("--result-json messages must be a list")
                if not messages or messages[0] != args.summary:
                    payload["messages"] = [args.summary, *messages]
            else:
                payload["messages"] = [args.summary]
    return payload


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    # Subparsers are separate instances, so share the arguments used for error redaction.
    _Parser._argv = arguments
    args = parser.parse_args(arguments)
    secrets: list[str] = []
    try:
        payload = build_payload(args)
        token = load_token(args.env_file)
        secrets.append(token)
        lease_token = getattr(args, "lease_token", None)
        if lease_token:
            secrets.append(lease_token)
        try:
            parsed = urlsplit(args.base_url)
            valid_url = parsed.scheme in {"http", "https"} and bool(hostname_of(args.base_url))
        except ValueError:
            valid_url = False
        if not valid_url:
            raise ClientError("--base-url must be an http or https URL")
        url = f"{args.base_url.rstrip('/')}/v1/wechat/worker/{args.command}"
        with session_for_url(url) as session:
            response = session.post(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                timeout=args.timeout,
                allow_redirects=False,
            )
            status = response.status_code
            content = response.content
        decoded = True
        try:
            body = json.loads(content)
        except (ValueError, UnicodeError):
            decoded = False
            body = None
        if decoded:
            print(json.dumps(_redact_json(body, secrets), ensure_ascii=False))
        if not 200 <= status < 300:
            detail = ""
            if isinstance(body, dict):
                parts = [body.get("error"), body.get("message")]
                message = " - ".join(
                    _redact(part, secrets) for part in parts if isinstance(part, str) and part
                )
                message = " ".join(message.split())[:300]
                if message:
                    detail = f": {message}"
            print(f"worker client: HTTP {status}{detail}", file=sys.stderr)
            return 1
        if not decoded:
            print("worker client: server returned a non-JSON response", file=sys.stderr)
            return 1
        return 0
    except ClientError as exc:
        print(f"worker client: {_redact(str(exc), secrets)}", file=sys.stderr)
        return 2
    except (requests.RequestException, OSError) as exc:
        print(f"worker client: transport error ({type(exc).__name__})", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"worker client: request failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
