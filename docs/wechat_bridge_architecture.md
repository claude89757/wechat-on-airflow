# WeChat Bridge Architecture and Data Flow

本文记录个人微信桥 `wechat-bridge` 的组件边界、端到端数据流、命名与会话约定，以及树莓派运行约束。实现以仓库 `main` 上的 `wechat_bridge/` 代码为准；安装步骤见 [wechat-grok-bot-bridge.md](runbooks/wechat-grok-bot-bridge.md)，决策背景见 [ADR 0019](adr/0019-wechat-grok-bot-bridge.md)。

This note is the at-a-glance map for later agents. Tennis-court alerts stay on Host Core and `wechat-sender.service`. The bridge is a separate personal-chat path.

Inspected baseline: `main` `db682f6f` (PR #404). Live Pi facts below were read on 2026-12-30 without printing secrets.

## 1. System architecture and component boundaries

The Android phone is a Huawei `SEA-AL10` (HarmonyOS 4.0 / Android 10) running WeChat `8.0.80`. The Raspberry Pi reaches it over ADB and Appium on `127.0.0.1:6002`. Two systemd services share `/run/wechat-device/device-<serial>.lock`. Court alerts keep phone priority: the bridge takes a non-blocking flock and skips the sweep when the Sender already owns the device.

| Component | Where it runs | Role |
| --- | --- | --- |
| Phone + WeChat 8.0.80 | Huawei SEA-AL10 | Chat UI, album, inbound video save |
| Appium | Pi `127.0.0.1:6002` | UI automation for reader, export, native video send |
| `wechat-sender.service` | Pi `:7001`, `/opt/wechat-on-airflow` | Production text sender. Bridge installer never touches this tree |
| `wechat-bridge.service` | Pi `127.0.0.1:7002`, `/opt/wechat-bridge/current` → `/opt/wechat-bridge-releases/<sha>` | Inbound OCR/export, SQLite ledger, Drive relay, webhook, reply/callback APIs |
| SQLite ledger | `/var/lib/wechat-bridge/ledger.sqlite3` | Inbound events, quota, video sessions, reply/callback idempotency |
| Python venv | `/opt/wechat-bridge-venv` | Standalone CPython 3.11 runtime |
| Google Drive | Personal inbox `Zacks-on-Astra/inbox` | Media relay. Consumer Drive uses OAuth refresh token, not a service account |
| Pi proxy | Live host `127.0.0.1:7892` | Drive, webhook, companion HTTP. Loopback Appium/Sender bypass the proxy |
| Grok Bot `Zacks-on-Astra` | External agent hub | Thin webhook entry, gatekeeper, dispatcher to GPT |
| ChatGPT 6.3 Astra Pro | External GPT Project | Video understanding. Future production option: `gpt-6.3-astra` API with `store: false` |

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
        CompanionLLM["Companion LLM<br/>DeepSeek / OpenAI-compatible"]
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
    Bridge -->|"Drive upload/download, webhook, companion"| Proxy
    Proxy --> Drive
    Proxy --> Grok
    Proxy --> CompanionLLM
    Grok --> GPT
    GPT -->|"POST /v1/wechat/video-callback"| Bridge
    Grok -->|"POST /v1/wechat/reply"| Bridge
    Bridge -->|"native album video + brief caption"| WeChat
    Sender -->|"tennis-court text alerts"| WeChat
```

Ownership rules:

- PostgreSQL Host Core remains the tennis-court business store. The bridge never writes venue outboxes and never calls `POST /internal/wechat-enqueue`.
- Generic text replies go through `POST /v1/wechat/reply` and then the existing Sender. Native result videos go through `POST /v1/wechat/video-callback` and Appium album send. Drive URLs are never sent to the WeChat user.
- `/opt/wechat-on-airflow` stays the live Sender checkout. Bridge releases live only under `/opt/wechat-bridge-releases/<sha>`.

## 2. End-to-end data flow

Each bridge tick is: short phone sweep under the shared lock, group-video pairing, Drive upload, webhook or companion reply, text-reply dispatch, video-callback dispatch, then media cleanup. Default poll interval is 15 seconds. Lock hold budget is 20 seconds.

### 2.1 Inbound recognition

1. Fast path: ADB `dumpsys notification`.
2. UI path when notifications are empty or a private video needs export: Appium opens the allowlisted chat and OCRs the viewport with `OMP_THREAD_LIMIT=1`.
3. Isolated incoming **white bubbles** that full-viewport OCR misses are cropped and re-read, at most four uncached fallback OCR calls per sweep.
4. Outgoing **green bubbles** stay classified as the bot's own messages even when a wrapped OCR box sits on the left half of the screen.
5. Fragments of a reply sent in the last 10 minutes are dropped as self-echoes.
6. After a reply scroll, visual text bubbles that match the previous snapshot by text and horizontal bounds (`x` tolerance 36) are treated as **scroll-shift duplicates** and are not recorded again.
7. Allowlist: exact private names such as `Tt`, plus groups whose display name starts with `Zacks`. Group text is kept only when it mentions `@Zacks` / `WECHAT_BRIDGE_MENTION_NAMES`. A group video stays `pending_pair` until the same sender's `@Zacks` text appears inside 180 seconds; unpaired group videos are ignored and never uploaded.

### 2.2 Branch A: text only, no active video session

When companion replies are enabled (default) and the `(chat_name, sender)` pair has no unexpired `video_sessions` row, a text event does **not** go to Grok Bot. The Pi companion agent answers locally:

- If `WECHAT_BRIDGE_COMPANION_API_KEY` is set, it calls an OpenAI-compatible `/chat/completions` endpoint. Defaults: `https://api.deepseek.com/v1`, model `deepseek-chat`, 8s timeout.
- If the key is empty or the call fails, it uses a brief Chinese fallback that invites the user to send a playing video.
- Replies are clipped to two sentences / 80 characters, with URLs stripped.
- Per-chat cooldown is 20 seconds and the hourly cap is 8. Rate-limited text is marked delivered without a webhook.
- Live Pi on 2026-12-30: companion enabled, API key unset, so fallback copy is what users currently receive.

If a video session is active, companion is skipped and the text is posted to the Grok Bot webhook so GPT can continue the analysis thread.

### 2.3 Branch B: video message

Private videos enter `pending_export` immediately. Group videos enter `pending_export` only after pairing.

1. Quota key is `private:<chat>` or `group:<sender>`. Default free limit is 1 (`WECHAT_BRIDGE_FREE_VIDEO_LIMIT`).
2. Consume is idempotent on `event_id`. Replay of the same event does not spend a second credit.
3. If remaining free + paid credits is 0, the event becomes `quota_blocked` and the user gets one brief notice: `你的免费视频分析已经用过啦，付费开通很快就来，先发文字问我也行。`
4. `PaidUnlockProvider` is currently `StubPaidUnlockProvider` (`available() == False`). Admin `POST /v1/wechat/quota` with `action=grant` can still add `paid_credits`.
5. On first successful consume the bridge opens a video session (TTL default 7200s) and sends `收到视频了，我先看一下。`
6. The phone saves the video; the Pi copies it into the media cache. Failed exports stay `pending_export` with 30/60/120/300s backoff.
7. Drive upload uses canonical names such as `私聊-Tt_<event8>.mp4` or `群聊-<发送者>_<event8>.mp4`.
8. After webhook success, the local Pi copy is deleted only when `WECHAT_BRIDGE_CLEANUP_LOCAL_AFTER_DELIVERY` is true. Otherwise TTL/size cleanup applies (12h / 256MB by default). Callback temp files are always deleted immediately.
9. Webhook JSON includes `gpt_project_name`, `session_title`, `drive_filename`, Drive file id and view link.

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
        Bridge->>Bridge: companion LLM or fallback copy
        Bridge->>Sender: POST /v1/wechat/send brief Chinese reply
        Sender->>Phone: invite user to upload a video
    else Video allowed by quota
        Bridge->>Ledger: consume 1 credit idempotently, open video session
        Bridge->>Sender: ack 收到视频了，我先看一下。
        Bridge->>Phone: save/export video over Appium + ADB
        Bridge->>Drive: upload 私聊-用户 or 群聊-用户 filename
        Bridge->>Grok: webhook with drive_filename, session_title, gpt_project_name
        Grok->>GPT: dispatch video task into Project Zacks-on-Astra
        GPT->>Drive: upload finished MP4
        GPT->>Bridge: POST /v1/wechat/video-callback Bearer + idempotency key
        Bridge->>Drive: download original MP4
        Bridge->>Phone: adb push + media scan + native album send
        Bridge->>Sender: optional brief caption
        Bridge->>Bridge: delete Pi temp file and phone temp file
        Bridge->>Ledger: close video sessions for that chat
    else Video quota exhausted
        Bridge->>Ledger: mark quota_blocked
        Bridge->>Sender: one brief friendly block reply
    end
```

Callback contract:

- Auth: `Authorization: Bearer <WECHAT_VIDEO_CALLBACK_TOKEN>`, falling back to `WECHAT_REPLY_API_TOKEN`.
- Required JSON: `receiver`, `file_id`. Optional: `caption`, `filename`, `idempotency_key`.
- Missing idempotency key hashes `receiver + file_id`.
- Success: HTTP 200 and `native_video: true`. Busy phone: 202. Confirmed replay: 200 with `replayed: true`. Unknown UI submission: 409, never blindly resent.
- The result is sent as a **native WeChat album video**, never as a Drive link.

## 3. Naming, session lifecycle, and planned hardening

Canonical names are produced by `wechat_bridge/naming.py` and copied into Drive filenames, webhook payloads, and GPT session titles.

| Surface | Private chat | Group chat |
| --- | --- | --- |
| Prefix | `私聊-<用户名>` | `群聊-<发送者>` |
| Drive file | `私聊-Tt_<event8>.mp4` | `群聊-<发送者>_<event8>.mp4` |
| Session title | `私聊-Tt 视频分析` | `群聊-<发送者> 视频分析` |
| Project | `WECHAT_BRIDGE_GPT_PROJECT_NAME` default `Zacks-on-Astra` | same, plus `group_name` metadata |

Current video-session state on the Pi is small: `open` on admitted video, `active` until TTL or a successful callback closes every active session for that `chat_name`. Companion uses that flag only to decide whether later text should skip the local bot and go to Grok Bot.

Current callback auth is a **fixed Bearer token**. That token can keep calling `/v1/wechat/video-callback` after a task is done.

Planned hardening, not implemented in `db682f6f`:

- Issue a **one-time / short-TTL Task Lease** (`max_uses=1`, `TTL=30m`) per video task.
- Drive a task state machine: `awaiting_option -> processing -> completed/expired`.
- After `completed` or `expired`, later callbacks and follow-up WeChat sends for that lease are rejected, so a GPT session cannot keep messaging the user.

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
| `GET` | `/v1/wechat/quota` | reply token | Inspect one user's free/paid remainder |
| `POST` | `/v1/wechat/quota` | reply token | `reset` or admin `grant` |

Key environment variables (`/etc/wechat-bridge/bridge.env`, never commit values):

| Name | Purpose |
| --- | --- |
| `WECHAT_ALLOWED_DEVICE_NAME` | Exact `adb devices` serial |
| `WECHAT_APPIUM_URL` | Usually `http://127.0.0.1:6002` |
| `WECHAT_BRIDGE_ALLOWLIST` | Exact private chat names, live value `Tt` |
| `WECHAT_BRIDGE_GROUP_PREFIXES` | Live value `Zacks` |
| `WECHAT_BRIDGE_SELF_NAMES` | Bot display names treated as outgoing |
| `WECHAT_BRIDGE_MENTION_NAMES` | Group `@` names; default includes `Zacks` |
| `WECHAT_REPLY_API_TOKEN` | Bearer for reply and quota |
| `WECHAT_VIDEO_CALLBACK_TOKEN` | Bearer for video callback |
| `WECHAT_BRIDGE_COMPANION_API_KEY` | Optional companion key; empty uses fallback |
| `WECHAT_BRIDGE_COMPANION_BASE_URL` | Default DeepSeek-compatible `/v1` |
| `WECHAT_BRIDGE_COMPANION_MODEL` | Default `deepseek-chat` |
| `WECHAT_BRIDGE_FREE_VIDEO_LIMIT` | Default `1` |
| `WECHAT_BRIDGE_GPT_PROJECT_NAME` | Default `Zacks-on-Astra` |
| `WECHAT_BRIDGE_CALLBACK_MAX_MB` | Default `80` |
| `GROK_BOT_WEBHOOK_URL` / `GROK_BOT_WEBHOOK_SECRET` | Inbound webhook and optional HMAC |
| `GOOGLE_DRIVE_AUTH_MODE` | Live value `oauth` |
| `GOOGLE_DRIVE_CREDENTIALS_PATH` / `GOOGLE_DRIVE_FOLDER_ID` | Drive inbox |
| `HTTP_PROXY` / `HTTPS_PROXY` | Live Pi `http://127.0.0.1:7892`. Runbook examples still show `7890` |
| `NO_PROXY` | Must include `127.0.0.1,localhost,::1` |
| `WECHAT_BRIDGE_CLEANUP_LOCAL_AFTER_DELIVERY` | Delete inbound local video after webhook success |

Install, Drive OAuth, rollback, and curl examples stay in the [runbook](runbooks/wechat-grok-bot-bridge.md). Device-lock priority stays in [wechat-sender-device-ownership.md](runbooks/wechat-sender-device-ownership.md).

## 5. What this document does not claim

- `/healthz` and systemd `active` do not prove a natural WeChat delivery.
- Tests and smoke checks must never send a real WeChat message or email.
- Grok Bot and ChatGPT behavior live outside this repository; the Pi only guarantees webhook metadata, Drive file identity, quota, and native callback send.
