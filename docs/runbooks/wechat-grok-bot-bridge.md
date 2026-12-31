# WeChat inbound bridge and Grok Bot replies

Architecture and data-flow diagrams: [wechat_bridge_architecture.md](../wechat_bridge_architecture.md).

This runbook installs the optional personal-WeChat bridge on the Raspberry Pi
that already hosts the Huawei Android phone and `wechat-sender.service`. It does
not change tennis-court availability alerts, `POST /v1/wechat/send`, or
`POST /internal/wechat-enqueue`. The live Sender checkout
`/opt/wechat-on-airflow` stays untouched.

## What the service does

1. Watches exact `WECHAT_BRIDGE_ALLOWLIST` chats and any group whose display
   name starts with a `WECHAT_BRIDGE_GROUP_PREFIXES` prefix, for example
   `Zacks网球交流`. Prefix, allowlist, and `@` mention matching ignore case, so
   `Zacks` also matches `zacks视频测试`. When WeChat 8.0.80 returns an empty
   accessibility tree, the reader OCRs the main chat list and keeps row titles
   that match those prefixes.
2. Ignores the bot's own outgoing messages named in `WECHAT_BRIDGE_SELF_NAMES`,
   including automated tennis-court alerts posted into `Zacks*` groups.
3. In private chats, relays every inbound text and video. In group chats, relays
   text only when it mentions the bot (`@Zacks` / `WECHAT_BRIDGE_MENTION_NAMES`).
   Group videos stay unpaired until the same sender sends a nearby `@Zacks`
   message, then export to Drive with the paired instruction.
4. Takes the shared phone lock only for a short sweep. If the Sender or another
   worker owns `/run/wechat-device/device-<serial>.lock`, the sweep is skipped.
5. Exports inbound videos over ADB from configurable Huawei WeChat media paths,
   uploads them to Google Drive, and POSTs each event to Grok Bot. When WeChat
   exposes an empty accessibility tree, the reader OCRs the chat viewport with
   `OMP_THREAD_LIMIT=1`, keeps left-side bubbles as separate events, and treats
   a message as video only from a duration badge, `[视频]`, or a left-side media
   thumbnail. Isolated incoming white text bubbles that full-viewport OCR misses
   are detected from pixels and re-read one bubble at a time, with at most four
   uncached fallback OCR calls per sweep and a small in-memory crop cache.
   Video tapping skips that fallback so the save path stays fast. Distinct
   visual bubbles stay separate even when their text is identical; notification
   and visual copies of the same message are still merged. The same on-screen
   inbound message is not re-emitted when OCR bounds switch between text and
   bubble geometry. Group sender nicknames above image or voice cards are labels,
   not standalone messages. Incoming voice bubbles are recorded as one
   `voice` event, including WeChat 8.0.80 speaker-icon OCR noise such as
   `*))2"@#x=` and a visual fallback from the unread red dot or `转文字` pill.
   Discovered-group open failures back off case-insensitively at 2/5/15/60
   minutes. Outgoing WeChat
   bubbles keep their light-green fill, so a wrapped line whose OCR box sits on
   the left half of the screen is still classified as the bot's own message.
   Fragments of a reply sent in the last 10 minutes are also dropped as
   self-echoes. Chat screenshots are read only after the top navigation header
   matches the requested chat name. Already pending video exports run at the
   start of the next phone sweep so chat OCR cannot exhaust the lock budget
   first. Failed video exports stay `pending_export` with a 30/60/120/300s
   backoff so a stuck save cannot retry every poll interval.
6. Accepts authenticated generic text replies and sends them through the
   existing Sender with caller-supplied idempotency keys.

## Isolated install on the Raspberry Pi

The Pi currently provides CPython 3.11. Keep the repository Python 3.12
contract unchanged. Install the bridge into a dedicated release tree and
virtualenv, the same way `wechat-sender` uses `/opt/wechat-sender-venv`.

Default locations:

| Path | Purpose |
| --- | --- |
| `/opt/wechat-bridge-releases/<commit>` | Exact extracted commit |
| `/opt/wechat-bridge/current` | Symlink to the active release |
| `/opt/wechat-bridge-venv` | Standalone Python 3.11+ virtualenv |
| `/opt/wechat-bridge-src` | Isolated Git cache used only by the installer |
| `/opt/wechat-on-airflow` | Live Sender checkout; never used by this installer |

If the Pi reaches GitHub only through the local proxy, export it in the
installer shell first:

```bash
export HTTP_PROXY=http://127.0.0.1:7890
export HTTPS_PROXY=http://127.0.0.1:7890
export NO_PROXY=127.0.0.1,localhost,::1
```

Dry-run is read-only and does not require `/etc/wechat-bridge/bridge.env`:

```bash
sudo scripts/install_wechat_bridge.sh --target-commit <full-sha>
```

Stage without starting the service:

```bash
sudo scripts/install_wechat_bridge.sh --apply --no-start --target-commit <full-sha>
```

Install and start:

```bash
sudo scripts/install_wechat_bridge.sh --apply --target-commit <full-sha>
```

`--install-dir`, `--releases-dir`, `--source-dir`, `--venv-dir`, and `--env-file`
override the defaults. `--source-dir` is a read-only Git archive source. The
installer refuses any path inside `/opt/wechat-on-airflow`. After switching
`/opt/wechat-bridge/current`, it keeps the active release and the most recent
previous release, then deletes older `/opt/wechat-bridge-releases/<commit>`
directories.

`wechat-bridge.service` runs with `MemoryMax=384M`, `CPUQuota=60%`, `Nice=10`
and `TasksMax=64` so OCR sweeps cannot starve `wechat-sender` or exhaust Pi
RAM.

The unit listens on `127.0.0.1:7002`. Check:

```bash
curl -sS --noproxy '*' http://127.0.0.1:7002/healthz
```

`/healthz` reports configuration presence only. It never opens WeChat or sends
a message.

## Environment file

`bridge.env` is read by systemd as root, so it can stay `root:root 0600`. Do not
commit it.

```bash
install -d -o root -g root -m 700 /etc/wechat-bridge
install -o root -g root -m 600 /dev/null /etc/wechat-bridge/bridge.env
```

Required and optional names:

| Name | Purpose |
| --- | --- |
| `WECHAT_ALLOWED_DEVICE_NAME` | Exact `adb devices` serial |
| `WECHAT_APPIUM_URL` | Loopback Appium URL, usually `http://127.0.0.1:6002` |
| `WECHAT_BRIDGE_ALLOWLIST` | Comma-separated exact chat display names, usually private chats such as `Tt`; matching ignores case |
| `WECHAT_BRIDGE_GROUP_PREFIXES` | Comma-separated group-name prefixes; `Zacks` matches `Zacks网球...`, `Zacks_...`, and `zacks视频测试` |
| `WECHAT_BRIDGE_SELF_NAMES` | Display names treated as the bot's own messages |
| `WECHAT_BRIDGE_MENTION_NAMES` | Names that count as an `@` mention in groups; default is `WECHAT_BRIDGE_SELF_NAMES` plus `Zacks` |
| `WECHAT_BRIDGE_GROUP_VIDEO_PAIR_WINDOW_SECONDS` | Seconds to pair a group video with the same sender's `@Zacks` text; default `180` |
| `WECHAT_REPLY_API_TOKEN` | Bearer token for `POST /v1/wechat/reply` and quota admin |
| `WECHAT_VIDEO_CALLBACK_TOKEN` | Bearer token for `POST /v1/wechat/video-callback`; falls back to `WECHAT_REPLY_API_TOKEN` |
| `WECHAT_BRIDGE_COMPANION_ENABLED` | Enable text-only 售前客服 replies; default `true` |
| `WECHAT_BRIDGE_COMPANION_API_KEY` | Optional OpenAI-compatible API key; empty uses the brief fallback |
| `WECHAT_BRIDGE_COMPANION_BASE_URL` | Default `https://api.deepseek.com/v1` |
| `WECHAT_BRIDGE_COMPANION_MODEL` | Default `deepseek-flash`. Requests send `thinking: {"type": "disabled"}` |
| `WECHAT_BRIDGE_COMPANION_TIMEOUT_SECONDS` | 售前客服 HTTP timeout; default `8` |
| `WECHAT_BRIDGE_FREE_VIDEO_LIMIT` | Free video analyses per user; default `1` |
| `WECHAT_BRIDGE_GPT_PROJECT_NAME` | ChatGPT Project / session group; default `Zacks-on-Astra` |
| `WECHAT_BRIDGE_CALLBACK_MAX_MB` | Max Drive callback download size; default `80` |
| `WECHAT_BRIDGE_VIDEO_CALLBACK_MAX_ATTEMPTS` | Native video callback retry cap; default `5`, range `1..20` |
| `WECHAT_BRIDGE_PUBLIC_BASE_URL` | Optional public origin used to build `callback_url`; live intended value `https://bridge.claude89757.cc` |
| `WECHAT_BRIDGE_TASK_LEASE_TTL_SECONDS` | One-time callback lease TTL; default `1800` |
| `WECHAT_BRIDGE_TASK_MAX_TURNS` | Follow-up text turns allowed while a video task is active; default `2` |
| `WECHAT_BRIDGE_VIDEO_EXPORT_MAX_ATTEMPTS` | Video export retry cap; default `3`. Exhausted or ambiguous exports become `export_failed` |
| `WECHAT_BRIDGE_WORKER_DISPATCH_ENABLED` | Astra worker queue auto-enqueue; default `false`. Keep off until workers poll |
| `WECHAT_BRIDGE_WORKER_CLAIM_TTL_SECONDS` | Worker claim lease TTL; default `300`, range `30..3600` |
| `WECHAT_BRIDGE_WORKER_QUEUE_PATH` | Independent queue SQLite path; default sibling of the ledger |
| `GROK_BOT_WEBHOOK_URL` | Grok Bot inbound webhook |
| `GROK_BOT_WEBHOOK_SECRET` | Optional Bearer and HMAC secret |
| `GOOGLE_DRIVE_AUTH_MODE` | `auto` (default), `oauth`, or `service_account` |
| `GOOGLE_DRIVE_CREDENTIALS_PATH` | Drive credential JSON path |
| `GOOGLE_DRIVE_FOLDER_ID` | Destination Drive folder |
| `WECHAT_VIDEO_MEDIA_PATHS` | Optional comma-separated Android media directories |
| `WECHAT_DEVICE_LOCK_DIR` | Shared lock directory, `/run/wechat-device` |
| `WECHAT_BRIDGE_MAX_LOCK_SECONDS` | Sweep budget; default 20 seconds |
| `WECHAT_BRIDGE_POLL_SECONDS` | Idle sweep interval; default 15 seconds. `WECHAT_BRIDGE_POLL_INTERVAL_SECONDS` is accepted as an alias |
| `WECHAT_BRIDGE_FULL_SCAN_INTERVAL_SECONDS` | Periodic full chat open fallback; default `300`. `0` opens every target chat on every sweep |
| `WECHAT_BRIDGE_MEDIA_TTL_HOURS` | Delete cached media older than this many hours; default `12`. Active `pending_upload` files are kept |
| `WECHAT_BRIDGE_MEDIA_MAX_MB` | Media cache size cap; default `256`. Oldest unprotected files are evicted first |
| `WECHAT_BRIDGE_CLEANUP_LOCAL_AFTER_DELIVERY` | Delete local video after webhook success |
| `HTTP_PROXY` / `HTTPS_PROXY` | Local Pi proxy. Live host currently uses `http://127.0.0.1:7892`; installer examples may still show `7890` |
| `NO_PROXY` | Must include `127.0.0.1,localhost,::1` |

The Pi cannot reach GitHub or Google directly. Put the proxy values in
`bridge.env`. Drive uploads and Grok Bot webhook POSTs honor those variables.
Loopback Appium (`127.0.0.1:6002`) and Sender (`127.0.0.1:7001`) calls bypass
the proxy. The process also adds the loopback hosts to `NO_PROXY` at startup so
the imported Appium client stays on the local device.

Example proxy block:

```bash
HTTP_PROXY=http://127.0.0.1:7890
HTTPS_PROXY=http://127.0.0.1:7890
NO_PROXY=127.0.0.1,localhost,::1
```

Default Huawei video search paths include `Movies/WeiXin`, `Pictures/WeiXin`,
`DCIM/WeiXin`, and `Android/data/com.tencent.mm/MicroMsg`.

## Google Drive credentials

Personal Drive folders such as `Zacks-on-Astra/inbox` in `claudexzt@gmail.com`
cannot be owned by a service account: consumer Google accounts give service
accounts no storage quota. Use an OAuth user refresh token for that inbox.
Keep service-account mode for Shared Drives or Workspace folders that can grant
the service account writer access.

### Personal Google account (OAuth refresh token)

1. In Google Cloud, enable the Drive API and create a Desktop OAuth client.
2. Download the client secrets JSON on a workstation. Do not copy it into Git.
3. Generate the authorized-user file without printing secrets:

```bash
python -m wechat_bridge.drive_oauth authorize \
  --client-secrets ./client_secret.json \
  --output ./google-drive-oauth.json
```

   The helper prints an authorization URL, waits on `http://127.0.0.1:8765/`,
   and writes `authorized_user` JSON with mode `0600`. On a headless host, add
   `--paste` and paste the redirected URL or code. Use the Google account that
   owns the destination folder.

4. Validate the file. The command refreshes an access token and prints only
   non-secret status fields:

```bash
python -m wechat_bridge.drive_oauth validate \
  --credentials ./google-drive-oauth.json \
  --folder-id <drive-folder-id>
```

5. Copy the JSON to `/etc/wechat-bridge/google-drive.json`.
6. Set `GOOGLE_DRIVE_AUTH_MODE=oauth`, `GOOGLE_DRIVE_CREDENTIALS_PATH`, and
   `GOOGLE_DRIVE_FOLDER_ID`.

The runtime exchanges `refresh_token` at
`https://oauth2.googleapis.com/token` and then uses the existing resumable
Drive upload with retry.

### Service account

1. Create a Google Cloud service account with Drive API enabled.
2. Download the JSON key to `/etc/wechat-bridge/google-drive.json`.
3. Share a Shared Drive or Workspace folder with the service-account email as
   Content manager or equivalent writer.
4. Set `GOOGLE_DRIVE_AUTH_MODE=service_account` or leave the default `auto`.

`auto` selects service-account JSON when `client_email` and `private_key` are
present, and OAuth JSON when `client_id`, `client_secret`, and `refresh_token`
are present.

## Credential permissions

`wechat-bridge.service` runs as `wechat-sender`. A `root:root 0600` Drive JSON
is unreadable to that user. The unit loads the file with systemd
`LoadCredential=google-drive.json:/etc/wechat-bridge/google-drive.json`. The
process then reads `$CREDENTIALS_DIRECTORY/google-drive.json` when that
directory is set.

Keep this layout:

```bash
install -o root -g root -m 600 ./google-drive-oauth.json \
  /etc/wechat-bridge/google-drive.json
```

`LoadCredential` requires the source file to exist before the unit starts. If
Drive is not configured yet, the installer writes a root-owned `{}` placeholder
with mode `0600`. Replace that placeholder with the real OAuth or
service-account JSON before enabling video upload.

If a host cannot use `LoadCredential`, use the documented fallback
`root:wechat-sender` with directory mode `0750` and file mode `0640`, and point
`GOOGLE_DRIVE_CREDENTIALS_PATH` at that file.

## Connect the webhook to Grok Bot

1. Create or open the Grok Bot agent that should receive personal WeChat
   messages.
2. Copy that agent's inbound webhook URL into `GROK_BOT_WEBHOOK_URL`.
3. If the agent requires a shared secret, set `GROK_BOT_WEBHOOK_SECRET`. The
   bridge then sends `Authorization: Bearer <secret>` and
   `X-Wechat-Bridge-Signature: sha256=<hmac>` over
   `<timestamp>.<raw JSON body>`.
4. Restart `wechat-bridge.service`.
5. Send a text message in an allowlisted private chat, or `@Zacks` in a
   `Zacks*` group, and confirm one webhook delivery. Do not use the
   tennis-court send path or a synthetic court alert for this check.

## Group chats

Private chats keep the original behavior: every inbound text and video from
that contact is relayed.

Group chats are matched by prefix so new `Zacks*` rooms do not need a manual
allowlist entry. Prefix and allowlist matching ignore case, so a group named
`zacks视频测试` matches `WECHAT_BRIDGE_GROUP_PREFIXES=Zacks`. Ordinary group
chatter is ignored. A group text is relayed only when it mentions the bot.
WeChat writes mentions as `@Zacks` or full-width `＠Zacks`, followed by a
normal space or the four-per-em space `\u2005`; matching is case-insensitive.

WeChat videos cannot carry `@` mentions. A group video is held for
`WECHAT_BRIDGE_GROUP_VIDEO_PAIR_WINDOW_SECONDS` and paired only with an
`@Zacks` message from the same `(chat_name, sender)`:

- video first, then `@Zacks ...` inside the window: export the video and
  deliver it with `paired_text` set to the mention;
- `@Zacks ...` first, then a video inside the window: same pairing;
- a group video that never pairs is ignored: it is not uploaded to Drive and
  not posted to the webhook.

Grok Bot should isolate conversations per `(chat_name, sender)` so one group
member never inherits another member's context.

Webhook JSON fields:

```json
{
  "event_id": "sha256",
  "chat_name": "display name",
  "sender": "display name",
  "message_type": "text",
  "text": "message body",
  "received_at": "timestamp",
  "local_file_path": null,
  "google_drive_file_id": null,
  "google_drive_web_view_link": null,
  "delivery_status": "delivered",
  "is_group": false,
  "mentioned_bot": false,
  "paired_text": null,
  "naming_prefix": "私聊-Tt",
  "session_title": "私聊-Tt 视频分析",
  "task_label": "私聊-Tt-视频分析",
  "drive_filename": "私聊-Tt_abcd1234.mp4",
  "group_name": null,
  "gpt_session_group": "Zacks-on-Astra",
  "gpt_project_name": "Zacks-on-Astra",
  "task_id": "sha256",
  "task_state": "awaiting_option",
  "task_turn_count": 0,
  "task_max_turns": 2,
  "task_lease_token": "url-safe-one-time-token",
  "task_lease_expires_at": "2026-12-30T06:30:00Z",
  "callback_path": "/v1/wechat/video-callback/url-safe-one-time-token",
  "callback_url": "https://bridge.claude89757.cc/v1/wechat/video-callback/url-safe-one-time-token"
}
```

Video events fill the lease fields after admission. `callback_url` is `null` when `WECHAT_BRIDGE_PUBLIC_BASE_URL` is unset. Follow-up text webhooks keep the same `task_id`. They include `task_lease_token` only while the process still holds the raw token in memory; otherwise GPT reuses the `callback_url` from the original video event. Do not log raw lease tokens.

Private chats use `私聊-<用户名>`. Group chats use `群聊-<发送者>` and keep
`group_name` as metadata. Drive uploads into `Zacks-on-Astra/inbox` use
`drive_filename`. GPT should open or reuse a session titled `session_title`
inside the project named by `gpt_project_name` / `gpt_session_group`.

Video events fill the Drive fields after a successful upload. A paired group
video keeps `message_type` `video`, sets `mentioned_bot` to `true`, and puts
the `@Zacks` instruction in `paired_text`. Existing fields stay unchanged.
`POST /v1/wechat/reply` is unchanged.

## Generic reply API

Grok Bot replies with:

```bash
curl -sS --noproxy '*' http://127.0.0.1:7002/v1/wechat/reply \
  -H "Authorization: Bearer $WECHAT_REPLY_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "receiver": "Zacks",
    "messages": ["收到"],
    "device_name": "optional-serial",
    "idempotency_key": "stable-caller-key"
  }'
```

The same `idempotency_key` replays a confirmed success and never resends an
unknown Sender outcome. Busy or not-ready phone results stay queued.

If Grok Bot cannot reach loopback, publish `127.0.0.1:7002` through an
operator-managed tunnel. Keep the Bearer token required. Do not reuse the
public unauthenticated Sender port for replies.

## GPT video callback

After GPT finishes a video task, it should POST the Drive `file_id` back to the
bridge. The bridge downloads the original file and sends it as a native WeChat
video. Do not send a Drive URL to the user.

Public GPT callbacks use the one-time lease URL from the webhook. No Bearer
header is required. The lease is bound to the original chat, expires after
`WECHAT_BRIDGE_TASK_LEASE_TTL_SECONDS`, and can succeed only once:

```bash
curl -sS --noproxy '*' \
  https://bridge.claude89757.cc/v1/wechat/video-callback/$TASK_LEASE_TOKEN \
  -H "Content-Type: application/json" \
  -d '{
    "file_id": "drive-file-id",
    "caption": "看好了",
    "filename": "私聊-Tt_result.mp4",
    "idempotency_key": "stable-callback-key"
  }'
```

A mismatched optional `receiver` returns 403. Unknown tokens return 404.
Expired or already used leases return 410. A busy phone returns 202 and leaves
the lease retryable until delivery succeeds or the TTL expires.

Local admin callbacks keep the Bearer contract:

```bash
curl -sS --noproxy '*' http://127.0.0.1:7002/v1/wechat/video-callback \
  -H "Authorization: Bearer $WECHAT_VIDEO_CALLBACK_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "receiver": "Tt",
    "file_id": "drive-file-id",
    "caption": "看好了",
    "filename": "私聊-Tt_result.mp4",
    "idempotency_key": "stable-callback-key"
  }'
```

Auth is `Authorization: Bearer <token>`. `WECHAT_VIDEO_CALLBACK_TOKEN` is
preferred; if it is empty the bridge accepts `WECHAT_REPLY_API_TOKEN`. Required
JSON fields are `receiver` and `file_id`. Optional fields are `caption`,
`filename`, and `idempotency_key`. When `idempotency_key` is omitted, the
ledger keys the send by `receiver + file_id`. Success returns HTTP 200 with
`native_video: true`. A busy phone returns 202 and retries later. Replays of a
confirmed send return 200 with `replayed: true` and never double-send.

Operators can mint a replacement lease on localhost:

```bash
curl -sS --noproxy '*' http://127.0.0.1:7002/v1/wechat/task-lease \
  -H "Authorization: Bearer $WECHAT_REPLY_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"chat_name":"Tt","sender":"Tt"}'
```

The owner can inspect or reset quota during testing:

```bash
curl -sS --noproxy '*' \
  -H "Authorization: Bearer $WECHAT_REPLY_API_TOKEN" \
  "http://127.0.0.1:7002/v1/wechat/quota?user=Tt"

curl -sS --noproxy '*' http://127.0.0.1:7002/v1/wechat/quota \
  -H "Authorization: Bearer $WECHAT_REPLY_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"user":"Tt","action":"reset"}'
```

## Device ownership and tennis-court priority

Read [wechat-sender-device-ownership.md](wechat-sender-device-ownership.md).
The reader uses a non-blocking flock and a bounded hold. Court alerts continue
to wait on the Sender's existing 150-second device queue. Never delete a held
lock file.

## Rollback

```bash
sudo systemctl disable --now wechat-bridge.service
```

Stopping the bridge leaves `wechat-sender.service` and tennis-court delivery
unchanged. Point `/opt/wechat-bridge/current` at a previous
`/opt/wechat-bridge-releases/<commit>` directory to roll the bridge back
without checking out the Sender tree. The installer retains that previous
release automatically.
