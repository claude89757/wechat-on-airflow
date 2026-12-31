# WeChat Bridge Architecture and Data Flow

本文记录个人微信桥 `wechat-bridge` 的组件边界、端到端数据流、命名与会话约定，以及树莓派运行约束。实现以仓库 `main` 上的 `wechat_bridge/` 代码为准；安装步骤见 [wechat-grok-bot-bridge.md](runbooks/wechat-grok-bot-bridge.md)，决策背景见 [ADR 0019](adr/0019-wechat-grok-bot-bridge.md)。

This note is the at-a-glance map for later agents. Tennis-court alerts stay on Host Core and `wechat-sender.service`. The bridge is a separate personal-chat path.

Inspected baseline: `main` `ca3d4443` plus the Task Lease implementation on this branch. Live Pi facts below were read on 2026-12-30 without printing secrets.

## 1. System architecture and component boundaries

The Android phone is a Huawei `SEA-AL10` (HarmonyOS 4.0 / Android 10) running WeChat `8.0.80`. The Raspberry Pi reaches it over ADB and Appium on `127.0.0.1:6002`. Two systemd services share `/run/wechat-device/device-<serial>.lock`. Court alerts keep phone priority: the bridge takes a non-blocking flock and skips the sweep when the Sender already owns the device.

| Component | Where it runs | Role |
| --- | --- | --- |
| Phone + WeChat 8.0.80 | Huawei SEA-AL10 | Chat UI, album, inbound video save |
| Appium | Pi `127.0.0.1:6002` | UI automation for reader, export, native video send |
| `wechat-sender.service` | Pi `:7001`, `/opt/wechat-on-airflow` | Production text sender. Bridge installer never touches this tree |
| `wechat-bridge.service` | Pi `127.0.0.1:7002`, `/opt/wechat-bridge/current` → `/opt/wechat-bridge-releases/<sha>` | Inbound OCR/export, SQLite ledger, Drive relay, webhook, reply/callback APIs |
| SQLite ledger | `/var/lib/wechat-bridge/ledger.sqlite3` | Inbound events, quota, video sessions, task leases, reply/callback idempotency |
| Python venv | `/opt/wechat-bridge-venv` | Standalone CPython 3.11 runtime |
| Google Drive | Personal inbox `Zacks-on-Astra/inbox` | Media relay. Consumer Drive uses OAuth refresh token, not a service account |
| Pi proxy | Live host `127.0.0.1:7892` | Drive, webhook, 售前客服 HTTP. Loopback Appium/Sender bypass the proxy |
| Grok Bot `Zacks-on-Astra` | External agent hub | Thin webhook entry, gatekeeper, dispatcher to GPT |
| ChatGPT 6.3 Astra Pro | External GPT Project | Video understanding. Future production option: `gpt-6.3-astra` API with `store: false` |
| 售前客服 LLM | DeepSeek-compatible API | Text-only pre-sales desk; default `deepseek-flash` |

```mermaid
flowchart TB
    subgraph Phone["Android phone"]
        WeChat["WeChat 8.0.80<br/>Huawei SEA-AL10 / Android 10"]
    end

    subgraph Pi["Raspberry Pi"]
        Appium["Appium :6002"]
        ADB["ADB"]
        Lock["/run/wechat-device/device-serial.lock"]
        Sender["wechat-sender.service :7001<br/>/opt/wechat-on-airflow"]
        Bridge["wechat-bridge.service :7002<br/>/opt/wechat-bridge/current"]
        Ledger[("ledger.sqlite3")]
        Media["/var/lib/wechat-bridge/media"]
        Proxy["HTTP proxy 127.0.0.1:7892"]
        Venv["Python 3.11 venv"]
    end

    subgraph Cloud["External services"]
        Drive["Google Drive<br/>Zacks-on-Astra/inbox<br/>personal OAuth"]
        Grok["Grok Bot Zacks-on-Astra<br/>webhook gatekeeper"]
        GPT["ChatGPT 6.3 Astra Pro<br/>Project Zacks-on-Astra"]
        DeskLLM["售前客服 LLM<br/>deepseek-flash"]
    end

    WeChat --> ADB
    WeChat --> Appium
    ADB --> Sender
    Appium --> Sender
    ADB --> Bridge
    Appium --> Bridge
    Sender --- Lock
    Bridge --- Lock
    Bridge --> Ledger
    Bridge --> Media
    Bridge --> Venv
    Bridge -->|"Drive upload/download, webhook, 售前客服"| Proxy
    Proxy --> Drive
    Proxy --> Grok
    Proxy --> DeskLLM
    Grok --> GPT
    GPT -->|"POST /v1/wechat/video-callback/{lease_token}"| Bridge
    Grok -->|"POST /v1/wechat/reply"| Bridge
    Bridge -->|"native album video + brief caption"| WeChat
    Sender -->|"tennis-court text alerts"| WeChat
```

Ownership rules:

- PostgreSQL Host Core remains the tennis-court business store. The bridge never writes venue outboxes and never calls `POST /internal/wechat-enqueue`.
- Generic text replies go through `POST /v1/wechat/reply` and then the existing Sender. Native result videos go through the Bearer `POST /v1/wechat/video-callback` admin path or the one-time `POST /v1/wechat/video-callback/{lease_token}` capability URL, then Appium album send. Drive URLs are never sent to the WeChat user.
- The Pi may publish only `/v1/wechat/video-callback/*` through Cloudflare Tunnel (`https://bridge.claude89757.cc`). `/v1/wechat/reply`, `/v1/wechat/quota`, and `/v1/wechat/task-lease` stay localhost-only.
- `/opt/wechat-on-airflow` stays the live Sender checkout. Bridge releases live only under `/opt/wechat-bridge-releases/<sha>`.

## 2. End-to-end data flow

Each bridge tick dispatches due replies and video callbacks first, then sweeps the phone with the shared lock acquired and released **per chat**, then group-video pairing, Drive upload, webhook or 售前客服 reply, and media cleanup. Default poll interval is 15 seconds. Lock hold budget is 20 seconds per chat, with a brief yield between chats so Sender and callbacks can take the phone.

### 2.1 Inbound recognition

1. Fast path: ADB `dumpsys notification`.
2. UI path always runs when a chat surface is available. Notifications never skip the scan of other chats, but chats named by a fresh notification are opened first. Appium first returns to the Chats tab, OCRs the list, and extracts `ChatListRow` entries (title, tap bounds, unread red badge, preview digest). Per-chat `preview_digest` and `last_scanned_at` are stored in the SQLite ledger so a new Appium surface on the next sweep can skip a visible chat when it has no unread badge, an unchanged preview, no pending video, and was scanned within `WECHAT_BRIDGE_FULL_SCAN_INTERVAL_SECONDS` (default 300; `0` disables gating). If the chat list cannot be read, target chats are opened instead of skipped. Visible chats are opened by tapping a freshly scanned row center; header mismatch falls back to Search. After a chat opens, one screenshot is reused for header verification and bubble OCR. Header verification still accepts exact titles, member-count suffixes, and the existing long-prefix truncation rule; it also accepts a generic middle-ellipsized OCR title when both a distinctive prefix and suffix match the requested name, so WeChat's `start...end(N)` header cannot open the wrong chat. Chat-list discovery and open-chat reading skip slow WeChat 8.0.80 `page_source` dumps and use screenshot OCR with `OMP_THREAD_LIMIT=1`, grayscale crops, and Tesseract `--oem 1`. Target chats are de-duplicated case-insensitively after stripping member-count suffixes. Backed-off prefix groups are skipped before navigation. Each chat logs `chat_read_ms` with `open_ms`, `ocr_ms`, `total_ms`, and `via=direct_tap|search`.
3. Isolated incoming **white bubbles** that full-viewport OCR misses are cropped and re-read, at most four uncached fallback OCR calls per sweep.
4. Outgoing **green bubbles** stay classified as the bot's own messages even when a wrapped OCR box sits on the left half of the screen.
5. Self-echo suppression uses message direction first. Incoming left-side user text is never dropped just because it is a substring of a recent bot reply.
6. Visual inbound messages are aligned against the previous screen snapshot and a rolling 40-message history by `(message_type, normalized_text)` counts and vertical order. Text-bounds versus whole-bubble bounds, or a flickering sender label, do not create a new event. A genuine second copy of the same text is recorded when the on-screen count increases.
7. Allowlist: exact private names such as `Tt`, plus groups whose display name starts with `Zacks`. Prefix, allowlist, and `@` mention matching ignore case. When the chat-list accessibility tree is empty, OCR discovers prefix groups from the main list. Group text is kept only when it mentions `@Zacks` / `WECHAT_BRIDGE_MENTION_NAMES`. A group video stays `pending_pair` until the same sender's `@Zacks` text appears inside 180 seconds; unpaired group videos are ignored and never uploaded.

### 2.2 Branch A: text only, no active video session

When 售前客服 replies are enabled (default) and there is no active task lease, a text event does **not** go to Grok Bot. The Pi 售前客服 answers locally. Existing env names stay `WECHAT_BRIDGE_COMPANION_*` so deployment does not break.

- If `WECHAT_BRIDGE_COMPANION_API_KEY` is set, it calls an OpenAI-compatible `/chat/completions` endpoint. Defaults: `https://api.deepseek.com/v1`, model `deepseek-flash`, `thinking: {"type": "disabled"}`, 8s timeout.
- If the key is empty or the call fails, it uses a brief Chinese fallback.
- Replies default to one short Chinese sentence and are clipped to at most two sentences / 80 characters, with URLs and lists stripped.
- The desk keeps the last 6 turns per context. Rate-limit and history are keyed by `private:<chat>` for a private user and `group:<group name>:<sender>` for a group member, with an extra per-group rate limit. Private users never share state, group members never share state with each other, and a group never shares state with a private chat.
- Per-context cooldown is 20 seconds and the hourly cap is 8. Rate-limited text is marked `rate_limited` with `next_attempt_at` instead of sitting forever as `pending_webhook`.
- Pending texts for the same `(chat_name, sender)` are coalesced into one chronological turn before 售前客服 or webhook delivery. Identical lines are kept once, and every coalesced row is marked `delivered` after that single turn.
- Live Pi on 2026-12-30: 售前客服 enabled, API key unset, so fallback copy is what users currently receive.

If a task lease is active (`awaiting_option` or `processing`, unexpired, turns remaining), 售前客服 is skipped and the text is posted to the Grok Bot webhook so GPT can continue the analysis thread. After `completed` or `expired`, later text returns to 售前客服 / quota. A legacy `video_sessions` row without a task lease still keeps the previous webhook routing.

When a video is admitted, unconsumed texts from the same user within 180 seconds before the video are attached as `paired_text` and marked `consumed` before the task lease is issued. A private video that already has that instruction starts the lease in `processing`; a video-only private message stays `awaiting_option`. Older pending texts are marked `superseded` and never forwarded. Group `@Zacks` pairing text is also marked `consumed` so it cannot be processed again as 售前客服 or follow-up.

### 2.3 Branch B: video message

Private videos enter `pending_export` immediately. Group videos enter `pending_export` only after pairing.

1. Quota key is `private:<chat>` or `group:<chat>:<sender>`. Unknown group senders use an ephemeral per-event bucket and never share quota. Default free limit is 1 (`WECHAT_BRIDGE_FREE_VIDEO_LIMIT`).
2. Consume is idempotent on `event_id`. Replay of the same event does not spend a second credit.
3. If remaining free + paid credits is 0, the event becomes `quota_blocked` and the user gets one brief notice: `你的免费视频分析已经用过啦，付费开通很快就来，先发文字问我也行。`
4. `PaidUnlockProvider` is currently `StubPaidUnlockProvider` (`available() == False`). Admin `POST /v1/wechat/quota` with `action=grant` can still add `paid_credits`.
5. On first successful consume the bridge opens a video session (TTL default 7200s), issues a one-time Task Lease (TTL default 1800s), and sends `收到视频了，我先看一下。`
6. The phone saves the **target** inbound video bubble for that event (sender, bounds, duration). Ambiguous matches refuse export instead of saving another user's video. Failed exports stay `pending_export` with 30/60/120/300s backoff and become `export_failed` after `WECHAT_BRIDGE_VIDEO_EXPORT_MAX_ATTEMPTS` (default 3). After Save, the Pi picks the newest MP4 by `mtime`.
7. Drive upload uses canonical names such as `私聊-Tt_<event16>.mp4` or `群聊-<发送者>_<event16>.mp4`.
8. After webhook success, the local Pi copy is deleted only when `WECHAT_BRIDGE_CLEANUP_LOCAL_AFTER_DELIVERY` is true. Otherwise TTL/size cleanup applies (12h / 256MB by default). Callback temp files are always deleted immediately.
9. Webhook JSON includes `gpt_project_name`, `session_title`, `drive_filename`, Drive file id and view link, plus `task_id`, `task_lease_token`, `task_lease_expires_at`, `callback_path`, and `callback_url`.

### 2.4 Outbound direct callback (no Drive polling)

GPT uploads the finished MP4 to Drive, then calls the Pi. The bridge does not poll Drive for results.

```mermaid
sequenceDiagram
    autonumber
    actor User as WeChat user
    participant Phone as Phone WeChat 8.0.80
    participant Bridge as wechat-bridge :7002
    participant Ledger as ledger.sqlite3
    participant Drive as Google Drive inbox
    participant Grok as Grok Bot webhook
    participant GPT as ChatGPT 6.3 Astra Pro
    participant Sender as wechat-sender :7001

    User->>Phone: text or video
    Phone->>Bridge: notification and/or OCR sweep
    Bridge->>Bridge: white-bubble fallback, green self-echo filter, scroll-shift dedup, allowlist
    Bridge->>Ledger: record inbound event

    alt Text only and no active video session
        Bridge->>Bridge: 售前客服 LLM or fallback copy
        Bridge->>Sender: POST /v1/wechat/send brief Chinese reply
        Sender->>Phone: invite user to upload a video
    else Video allowed by quota
        Bridge->>Ledger: consume 1 credit, open session, issue hashed Task Lease
        Bridge->>Sender: ack 收到视频了，我先看一下。
        Bridge->>Phone: save/export video over Appium + ADB
        Bridge->>Drive: upload 私聊-用户 or 群聊-用户 filename
        Bridge->>Grok: webhook with Drive ids and one-time callback_url
        Grok->>GPT: dispatch video task into Project Zacks-on-Astra
        GPT->>Drive: upload finished MP4
        GPT->>Bridge: POST /v1/wechat/video-callback/{lease_token}
        Bridge->>Drive: download original MP4
        Bridge->>Phone: adb push + MediaStore scan + verified native album send
        Bridge->>Bridge: ignore the right-aligned outgoing video bubble so it cannot echo as inbound
        Bridge->>Sender: optional brief caption
        Bridge->>Bridge: delete Pi temp file and phone temp file
        Bridge->>Ledger: burn lease, mark task completed, close video sessions
    else Video quota exhausted
        Bridge->>Ledger: mark quota_blocked
        Bridge->>Sender: one brief friendly block reply
    end
```

Admin callback contract (`POST /v1/wechat/video-callback`):

- Auth: `Authorization: Bearer <WECHAT_VIDEO_CALLBACK_TOKEN>`, falling back to `WECHAT_REPLY_API_TOKEN`.
- Required JSON: `receiver`, `file_id`. Optional: `caption`, `filename`, `idempotency_key`.
- Missing idempotency key hashes `receiver + file_id`.
- Success: HTTP 200 and `native_video: true`. Busy phone: 202. Confirmed replay: 200 with `replayed: true`. Unknown UI submission: 409, never blindly resent.
- The result is sent as a **native WeChat album video**, never as a Drive link.

### 2.5 One-time Task Lease callback

When a video is admitted, the bridge creates a `task_leases` row:

- `task_id`, bound `chat_name` / `sender` / `event_id`
- `token_hash` = SHA-256 hex of a URL-safe random token. The raw token is kept only in process memory until the lease is burned or the process restarts; SQLite never stores the plaintext token.
- `max_uses=1`, `uses_count=0`, `expires_at = now + WECHAT_BRIDGE_TASK_LEASE_TTL_SECONDS` (default 1800)
- `state`: `awaiting_option` for a private video with no instruction, or `processing` when paired text already contains an instruction. Private pre-video text such as `帮忙剪成竖屏` is attached before the lease is issued, so that lease starts in `processing` the same way a paired group video does.
- `turn_count=0`, `max_turns` from `WECHAT_BRIDGE_TASK_MAX_TURNS` (default 2)

The video webhook includes the raw token once. GPT POSTs `{file_id, caption?, filename?, idempotency_key?}` to `callback_url` with **no** Bearer header. `receiver` is bound server-side to the lease `chat_name`. A mismatched `receiver` returns HTTP 403. Unknown tokens return 404. Expired or already consumed leases return 410. A busy phone returns 202 and does **not** burn the lease. HTTP 200 increments `uses_count`, marks the task `completed`, and closes the chat's video session.

Follow-up text while the lease is active increments `turn_count` and moves `awaiting_option` to `processing`. The same inbound `event_id` is counted once if webhook delivery retries. When `turn_count >= max_turns` or the lease TTL has passed, the task becomes `expired`, the session closes, and later text uses 售前客服 / quota.

If the process restarts before the video webhook is delivered, the bridge rotates the token hash and puts the new token on that webhook. Follow-up webhooks include the in-memory token when it is still available; otherwise they omit the raw token and GPT must reuse the `callback_url` from the video event. Operators can mint a replacement lease with localhost `POST /v1/wechat/task-lease`.

## 3. Naming, session lifecycle, and Task Lease

Canonical names are produced by `wechat_bridge/naming.py` and copied into Drive filenames, webhook payloads, and GPT session titles.

| Surface | Private chat | Group chat |
| --- | --- | --- |
| Prefix | `私聊-<用户名>` | `群聊-<发送者>` |
| Drive file | `私聊-Tt_<event8>.mp4` | `群聊-<发送者>_<event8>.mp4` |
| Session title | `私聊-Tt 视频分析` | `群聊-<发送者> 视频分析` |
| Project | `WECHAT_BRIDGE_GPT_PROJECT_NAME` default `Zacks-on-Astra` | same, plus `group_name` metadata |

Task lifecycle is `awaiting_option -> processing -> completed/expired`. Companion uses the active lease, not a long-lived Bearer token, to decide whether later text should skip the local bot. After `completed` or `expired`, later lease callbacks return 410 and follow-up WeChat text no longer feeds the old GPT session.

The localhost Bearer callback remains available for admin use and still closes sessions and active leases for that chat after a successful send.

Privacy notes for operators:

- ChatGPT Temporary Chat does not support Video Understanding, so the current path uses a named Project session.
- Project-only memory still allows intra-project cross-chat references. Do not put unrelated users' videos into one shared long-lived chat if isolation matters.
- For untrusted external users, the recommended production path is the future `gpt-6.3-astra` API with `store: false`, plus the one-time task lease above.

## 4. Pi operations, resource guardrails, and config

`wechat-bridge.service` limits:

| Limit | Value |
| --- | --- |
| `MemoryMax` | `384M` |
| `CPUQuota` | `60%` |
| `Nice` | `10` |
| `TasksMax` | `64` |
| Poll | `WECHAT_BRIDGE_POLL_SECONDS` default 15 |
| Media TTL / cap | 12 hours / 256 MB; `pending_upload` and `pending_export` files are kept |
| Media cleanup interval | 600 seconds |
| Release prune | keep active + one previous (`KEEP_RELEASES = 2`) |
| OCR threads | `OMP_THREAD_LIMIT=1` |

HTTP endpoints on `127.0.0.1:7002`:

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `GET` | `/healthz` | none | Config presence only. Does not open WeChat |
| `POST` | `/v1/wechat/reply` | `WECHAT_REPLY_API_TOKEN` | Idempotent text reply through Sender |
| `POST` | `/v1/wechat/video-callback` | `WECHAT_VIDEO_CALLBACK_TOKEN` or reply token | Download Drive MP4 and send native WeChat video |
| `POST` | `/v1/wechat/video-callback/{lease_token}` | one-time lease token in the path | Public GPT callback; receiver is bound to the lease |
| `POST` | `/v1/wechat/task-lease` | reply token | Local admin mint of a replacement one-time lease |
| `GET` | `/v1/wechat/quota` | reply token | Inspect one user's free/paid remainder |
| `POST` | `/v1/wechat/quota` | reply token | `reset` or admin `grant` |

`/healthz` also reports `public_base_url_configured`, `task_lease_ttl_seconds`, and `task_max_turns`.

Key environment variables (`/etc/wechat-bridge/bridge.env`, never commit values):

| Name | Purpose |
| --- | --- |
| `WECHAT_ALLOWED_DEVICE_NAME` | Exact `adb devices` serial |
| `WECHAT_APPIUM_URL` | Usually `http://127.0.0.1:6002` |
| `WECHAT_BRIDGE_ALLOWLIST` | Exact private chat names, live value `Tt`; matching ignores case |
| `WECHAT_BRIDGE_GROUP_PREFIXES` | Live value `Zacks`; matching ignores case |
| `WECHAT_BRIDGE_SELF_NAMES` | Bot display names treated as outgoing |
| `WECHAT_BRIDGE_MENTION_NAMES` | Group `@` names; default includes `Zacks` |
| `WECHAT_REPLY_API_TOKEN` | Bearer for reply and quota |
| `WECHAT_VIDEO_CALLBACK_TOKEN` | Bearer for video callback |
| `WECHAT_BRIDGE_COMPANION_API_KEY` | Optional 售前客服 key; empty uses fallback |
| `WECHAT_BRIDGE_COMPANION_BASE_URL` | Default DeepSeek-compatible `/v1` |
| `WECHAT_BRIDGE_COMPANION_MODEL` | Default `deepseek-flash` |
| `WECHAT_BRIDGE_FREE_VIDEO_LIMIT` | Default `1` |
| `WECHAT_BRIDGE_GPT_PROJECT_NAME` | Default `Zacks-on-Astra` |
| `WECHAT_BRIDGE_CALLBACK_MAX_MB` | Default `80` |
| `WECHAT_BRIDGE_PUBLIC_BASE_URL` | Optional public origin, for example `https://bridge.claude89757.cc` |
| `WECHAT_BRIDGE_TASK_LEASE_TTL_SECONDS` | Default `1800` |
| `WECHAT_BRIDGE_TASK_MAX_TURNS` | Default `2` |
| `GROK_BOT_WEBHOOK_URL` / `GROK_BOT_WEBHOOK_SECRET` | Inbound webhook and optional HMAC |
| `GOOGLE_DRIVE_AUTH_MODE` | Live value `oauth` |
| `GOOGLE_DRIVE_CREDENTIALS_PATH` / `GOOGLE_DRIVE_FOLDER_ID` | Drive inbox |
| `HTTP_PROXY` / `HTTPS_PROXY` | Live Pi `http://127.0.0.1:7892`. Runbook examples still show `7890` |
| `NO_PROXY` | Must include `127.0.0.1,localhost,::1` |
| `WECHAT_BRIDGE_CLEANUP_LOCAL_AFTER_DELIVERY` | Delete inbound local video after webhook success |
| `WECHAT_BRIDGE_PHONE_VIDEO_DIR` | Phone directory for the unique callback MP4; default `/sdcard/DCIM/WeChatBridge`. Only that pushed filename is deleted after send |

Install, Drive OAuth, rollback, and curl examples stay in the [runbook](runbooks/wechat-grok-bot-bridge.md). Device-lock priority stays in [wechat-sender-device-ownership.md](runbooks/wechat-sender-device-ownership.md).

## 5. What this document does not claim

- `/healthz` and systemd `active` do not prove a natural WeChat delivery.
- Tests and smoke checks must never send a real WeChat message or email.
- Grok Bot and ChatGPT behavior live outside this repository; the Pi only guarantees webhook metadata, Drive file identity, quota, and native callback send.
