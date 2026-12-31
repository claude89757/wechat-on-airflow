# WeChat bridge Astra worker queue

This note documents the independent worker queue for Zacks-on-Astra. The queue
lives in its own SQLite file. Runtime auto-enqueue is wired, but
`WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED` stays `false` until an operator enables
it. Merging this change does not start worker bots, does not deploy the
Raspberry Pi, and does not send WeChat messages.

## Flag

| Name | Default | Purpose |
| --- | --- | --- |
| `WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED` | `false` | Enables runtime auto-enqueue plus claim, heartbeat, and result APIs |
| `WECHAT_BRIDGE_WORKER_CLAIM_TTL_SECONDS` | `300` | Claim lease TTL; range `30..3600` |
| `WECHAT_BRIDGE_WORKER_QUEUE_PATH` | sibling of the ledger, `worker_queue.sqlite3` | Independent queue database |

`wechat_bridge/settings.py` loads these values. The helpers in
`wechat_bridge/worker_queue.py` still read the same environment variables so
older callers keep working.

Until the flag is on, existing webhook delivery, 售前客服 replies, task leases,
and video callbacks keep working. `/healthz` still reports
`worker_dispatch_enabled`, `worker_claim_ttl_seconds`, `worker_queue`, and the
new non-sensitive `worker_queue_counts`.

## What enters the queue

Only Astra processing tasks are accepted:

- video analysis tasks (`message_type=video` or `event_type=video_task_created`)
- video follow-ups (`event_type=video_follow_up`) that already carry a `task_id`

Private-chat plain text and group `@zacks` consultation without an active video
`task_id` stay on the local 售前客服 path and never enter the worker queue.

When the flag is on, `BridgeRuntime` enqueues those eligible events with the
existing `event_id`, `task_id`, `chat_name`, `sender`, `is_group`, Drive
metadata, callback URL/path, and task lease expiry. The same event is **not**
also posted to the legacy single-processor webhook. Duplicate `event_id`
enqueue returns the existing row.

When the flag is off, runtime auto-enqueue does not run and the webhook path is
unchanged. No `worker_queue_wake` event is sent.

## Wake webhook

Workers otherwise wait for the next poll, which can take minutes. After a
**new** task is inserted, and only when
`WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED=true` and `GROK_BOT_WEBHOOK_URL` is set,
the bridge POSTs one lightweight wake event to the same ingress webhook used by
legacy delivery. The ingress bot (`Astra-微信入口`) should wake
`Astra-视频处理1/2/3` so they call `POST /v1/wechat/worker/claim`. The ingress
bot must not process the video itself.

Runtime auto-enqueue and `POST /v1/wechat/worker/enqueue` share
`WorkerQueueService.enqueue_task`. A newly inserted `event_id` emits exactly
one wake. A duplicate `event_id` does not emit another wake. Private-chat plain
text and group `@zacks` consultation never enter the queue and never emit a
wake.

The wake reuses the existing Bearer/HMAC webhook client. Delivery is
best-effort: one attempt, timeout capped at 3 seconds. A webhook exception or
non-2xx response is logged as a warning. The queued task stays `queued` for
fallback polling and is not rolled back.

Wake `event_id` is `wake:{original_event_id}`. The webhook
`X-Idempotency-Key` uses that value, so the wake is distinct from the original
inbound event. `message_type` is `system_wake`, not `video`. The payload omits
Drive, callback, chat, sender, and text fields so a legacy inline video
processor cannot treat it as a video task.

```json
{
  "event_type": "worker_queue_wake",
  "event_id": "wake:<original_event_id>",
  "task_id": "<enqueued task_id>",
  "queued_count": 1,
  "worker_queue_counts": {
    "claimed": 0,
    "done": 0,
    "failed": 0,
    "processing": 0,
    "queued": 1
  },
  "dispatch_mode": "worker_queue",
  "action": "wake_workers",
  "do_not_process_inline": true,
  "source_event_type": "video_task_created",
  "message_type": "system_wake",
  "created_at": "2026-12-31T07:00:00Z",
  "emitted_at": "2026-12-31T07:00:00Z"
}
```

`source_event_type` is the original queued task type, typically
`video_task_created` or `video_follow_up`. `queued_count` is the current number
of `queued` rows after the insert.

## Status lifecycle

`queued` → `claimed` → `processing` → `done` / `failed`

- Claim records `worker_id` and `claim_expires_at`, and promotes that
  `task_id`'s lease to `processing`.
- Heartbeat extends the lease and moves `claimed` to `processing`.
- An unfinished claim whose lease expired returns to `queued`.
- Result submission requires the owning worker and the matching `task_id`.
- Text results go through `ReplyService` / Sender and leave the task lease
  active so later follow-ups stay bound.
- Video results go through the existing callback path, which consumes only that
  `task_id`'s lease and closes only that video session.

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

Optional manual enqueue. Runtime auto-enqueue uses the same store when the flag
is on. Required JSON: `event_id`, `task_id`, `chat_name`. Optional: `sender`,
`is_group`, `message_type`, `event_type`, `text`, `paired_text`, Drive fields,
callback routing fields, `task_lease_expires_at`.

Success: HTTP 200 with `task` and `duplicate`. Flag off: 503. Ineligible text:
400. A newly inserted row emits the same `worker_queue_wake` webhook as runtime
auto-enqueue when the webhook URL is configured. Duplicate `event_id` does not
emit a second wake.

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
`task_id`. A mismatched `receiver`, a worker that does not own the claim, a
mismatched `task_id`, or a late submission after expiry/reclaim is rejected.
Duplicate submissions from the owning worker replay the stored result and do
not send a second WeChat message. This API does not change `wechat-sender`.

## Pre-cutover checklist

Do not enable the flag until every item is true:

1. Exact-SHA `CI / verify` on `main` is green for the commit that will run on
   the Pi.
2. The protected bridge deploy is ready; this checklist is not itself a deploy.
3. `/healthz` is reachable on localhost and still includes the existing fields
   (`ok`, `ledger`, `webhook_configured`, `companion`, task lease fields).
4. `/healthz` shows `worker_dispatch_enabled: false` and
   `worker_queue_counts` with zeros or only historical finished rows.
5. Current webhook delivery, 售前客服 replies, task leases, and video callbacks
   still work with the flag off.
6. Two or three Astra workers are installed, can reach
   `POST /v1/wechat/worker/claim|heartbeat|result` with the reply token, and
   will poll only after the flag is on.
7. No production WeChat test message will be sent as part of cutover.
8. Instant rollback owner is identified: set the flag back to `false` and
   restart `wechat-bridge.service`.

## Staged rollout

1. Deploy the wired commit with `WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED=false`.
2. Recheck `/healthz`: existing fields unchanged, flag false, queue ready,
   counts visible.
3. Confirm a natural private-chat text still gets a local 售前客服 reply and a
   video event still goes to the legacy webhook.
4. Set `WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED=true` in
   `/etc/wechat-bridge/bridge.env` and restart `wechat-bridge.service`.
5. Recheck `/healthz`: `worker_dispatch_enabled: true`.
6. Start 2–3 worker poll loops. After a new video task is queued, confirm the
   ingress webhook received `event_type=worker_queue_wake` and that workers
   claimed promptly. Watch `worker_queue_counts.queued` drain into
   `claimed` / `processing` / `done`.
7. Confirm a video result returns to the original `chat_name` and that a second
   worker cannot submit the same `task_id`.

## Instant rollback

1. Set `WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED=false`.
2. Restart `wechat-bridge.service`.
3. Stop worker poll loops.
4. Recheck `/healthz`: flag false, existing webhook path restored.
5. Leave `worker_queue.sqlite3` in place for inspection. Do not replay
   uncertain WeChat sends.

Do not deploy this queue or enable the flag as part of opening the pull
request.
