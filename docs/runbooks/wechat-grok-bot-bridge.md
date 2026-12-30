# WeChat inbound bridge and Grok Bot replies

This runbook installs the optional personal-WeChat bridge on the Raspberry Pi
that already hosts the Huawei Android phone and `wechat-sender.service`. It does
not change tennis-court availability alerts, `POST /v1/wechat/send`, or
`POST /internal/wechat-enqueue`.

## What the service does

1. Watches `WECHAT_BRIDGE_ALLOWLIST` chats for inbound text and video.
2. Ignores the bot's own outgoing messages named in `WECHAT_BRIDGE_SELF_NAMES`.
3. Takes the shared phone lock only for a short sweep. If the Sender or another
   worker owns `/run/wechat-device/device-<serial>.lock`, the sweep is skipped.
4. Exports inbound videos over ADB from configurable Huawei WeChat media paths,
   uploads them to Google Drive, and POSTs each event to Grok Bot.
5. Accepts authenticated generic text replies and sends them through the
   existing Sender with caller-supplied idempotency keys.

## Environment file

Create a root-owned file. Do not commit it.

```bash
install -d -o root -g root -m 700 /etc/wechat-bridge
install -o root -g root -m 600 /dev/null /etc/wechat-bridge/bridge.env
```

Required and optional names:

| Name | Purpose |
| --- | --- |
| `WECHAT_ALLOWED_DEVICE_NAME` | Exact `adb devices` serial |
| `WECHAT_APPIUM_URL` | Loopback Appium URL, usually `http://127.0.0.1:6002` |
| `WECHAT_BRIDGE_ALLOWLIST` | Comma-separated chat display names |
| `WECHAT_BRIDGE_SELF_NAMES` | Display names treated as the bot's own messages |
| `WECHAT_REPLY_API_TOKEN` | Bearer token for `POST /v1/wechat/reply` |
| `GROK_BOT_WEBHOOK_URL` | Grok Bot inbound webhook |
| `GROK_BOT_WEBHOOK_SECRET` | Optional Bearer and HMAC secret |
| `GOOGLE_DRIVE_CREDENTIALS_PATH` | Service-account JSON path |
| `GOOGLE_DRIVE_FOLDER_ID` | Destination Drive folder |
| `WECHAT_VIDEO_MEDIA_PATHS` | Optional comma-separated Android media directories |
| `WECHAT_DEVICE_LOCK_DIR` | Shared lock directory, `/run/wechat-device` |
| `WECHAT_BRIDGE_MAX_LOCK_SECONDS` | Sweep budget; default 20 seconds |
| `WECHAT_BRIDGE_CLEANUP_LOCAL_AFTER_DELIVERY` | Delete local video after webhook success |

Default Huawei video search paths include `Movies/WeiXin`, `Pictures/WeiXin`,
`DCIM/WeiXin`, and `Android/data/com.tencent.mm/MicroMsg`.

## Google Drive credentials

1. Create a Google Cloud service account with Drive API enabled.
2. Download the JSON key to a root-owned path such as
   `/etc/wechat-bridge/google-drive.json` with mode `0600`.
3. Share the destination folder with the service-account email as Content
   manager or equivalent writer.
4. Set `GOOGLE_DRIVE_CREDENTIALS_PATH` and `GOOGLE_DRIVE_FOLDER_ID`.

The bridge signs a service-account JWT and uploads with a resumable Drive
session. Transient Drive errors retry with exponential backoff.

## Raspberry Pi service setup

The Sender must already own `/run/wechat-device`. Install the bridge only after
that runtime directory exists. The service user is `wechat-sender`.

```bash
sudo scripts/install_wechat_bridge.sh --target-commit <full-sha>
sudo scripts/install_wechat_bridge.sh --apply --target-commit <full-sha>
```

The unit listens on `127.0.0.1:7002`. Check:

```bash
curl -sS http://127.0.0.1:7002/healthz
```

`/healthz` reports configuration presence only. It never opens WeChat or sends
a message.

## Connect the webhook to Grok Bot

1. Create or open the Grok Bot agent that should receive personal WeChat
   messages.
2. Copy that agent's inbound webhook URL into `GROK_BOT_WEBHOOK_URL`.
3. If the agent requires a shared secret, set `GROK_BOT_WEBHOOK_SECRET`. The
   bridge then sends `Authorization: Bearer <secret>` and
   `X-Wechat-Bridge-Signature: sha256=<hmac>` over
   `<timestamp>.<raw JSON body>`.
4. Restart `wechat-bridge.service`.
5. Send a text message in an allowlisted chat and confirm one webhook delivery.
   Do not use the tennis-court send path or a synthetic court alert for this
   check.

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
  "delivery_status": "delivered"
}
```

Video events fill the Drive fields after a successful upload.

## Generic reply API

Grok Bot replies with:

```bash
curl -sS http://127.0.0.1:7002/v1/wechat/reply \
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
unchanged.
