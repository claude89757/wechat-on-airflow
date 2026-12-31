# WeChat bridge Astra worker queue

This note documents the independent worker queue for Zacks-on-Astra. It does
not replace the current single-processor webhook path. The queue lives in its
own SQLite file and HTTP API so it can land without changing the inbound
ledger, reader, or runtime while the scan-speedup change is still open.

## Flag

| Name | Default | Purpose |
| --- | --- | --- |
| `WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED` | `false` | Enables enqueue, claim, heartbeat, and result APIs |
| `WECHAT_BRIDGE_WORKER_CLAIM_TTL_SECONDS` | `300` | Claim lease TTL; range `30..3600` |
| `WECHAT_BRIDGE_WORKER_QUEUE_PATH` | sibling of the ledger, `worker_queue.sqlite3` | Independent queue database |

Until the flag is on, existing webhook delivery, 售前客服 replies, task leases,
and video callbacks keep working. Merging this change does not start worker
bots and does not stop the current single-processor flow.

## What enters the queue

Only Astra processing tasks are accepted:

- video analysis tasks (`message_type=video` or `event_type=video_task_created`)
- video follow-ups (`event_type=video_follow_up`) that already carry a `task_id`

Private-chat plain text and group `@zacks` consultation without an active video
`task_id` stay on the local 售前客服 path and are rejected with
`not_astra_task`.

The same `event_id` is stored at most once. A duplicate enqueue returns the
existing row with `duplicate: true`.

## Status lifecycle

`queued` → `claimed` → `processing` → `done` / `failed`

- Claim records `worker_id` and `claim_expires_at`.
- Heartbeat extends the lease and moves `claimed` to `processing`.
- An unfinished claim whose lease expired returns to `queued`.
- Result submission requires the owning worker and the matching `task_id`.

Stickiness prefers the same user staying on the same free worker so ChatGPT
context does not mix. If that worker is busy, other workers still take other
users' queued tasks. A `task_id` with an unexpired claim is not given to a
second worker; later follow-ups for that task wait until the claim finishes or
expires.

## Auth

Worker APIs reuse the existing bridge Bearer style:

```text
Authorization: Bearer $WECHAT_REPLY_API_TOKEN
```

These endpoints stay localhost-only, the same as `/v1/wechat/reply`.

## API

### `POST /v1/wechat/worker/enqueue`

Called by the ingress bot after it receives a webhook. Required JSON:
`event_id`, `task_id`, `chat_name`. Optional: `sender`, `is_group`,
`message_type`, `event_type`, `text`, `paired_text`, Drive fields, callback
routing fields, `task_lease_expires_at`.

Success: HTTP 200 with `task` and `duplicate`. Flag off: 503. Ineligible text:
400.

### `POST /v1/wechat/worker/claim`

Required JSON: `worker_id`. Optional: `task_id`.

- Without `task_id`, claims the next queued task, preferring the worker's last
  user when that worker is free.
- With `task_id`, claims that task only if a row is still `queued`.
- A second worker claiming the same task at the same time gets HTTP 409.

Empty queue: HTTP 200 with `claimed: false`.

### `POST /v1/wechat/worker/heartbeat`

Required JSON: `worker_id`, `task_id`. Extends the claim lease. Wrong owner:
403. Expired claim: 410, task returns to `queued`.

### `POST /v1/wechat/worker/result`

Required JSON: `worker_id`, `task_id`. Provide `messages` and/or `file_id`.
Optional: `event_id`, `receiver`, `caption`, `filename`, `idempotency_key`,
`failed`, `error`.

The bridge binds delivery to the stored original `chat_name` for that
`task_id`. A mismatched `receiver`, a worker that does not own the claim, or a
mismatched `task_id` is rejected. Text results go through the existing
`ReplyService` / Sender path. Video results go through the existing video
callback path. This API does not change `wechat-sender` itself.

## Later hook-up

The current bridge runtime still POSTs Astra webhooks to the ingress bot and
does not enqueue automatically. After the scan-speedup change lands, a follow-up
can:

1. Read `WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED` from bridge settings.
2. When the flag is on, enqueue eligible video and follow-up events from the
   existing webhook delivery path, still keyed by the current `task_id` /
   `event_id`.
3. Leave the flag off by default so production stays on the single-processor
   flow until workers are enabled.

Do not deploy this queue or enable the flag as part of opening the pull
request.
