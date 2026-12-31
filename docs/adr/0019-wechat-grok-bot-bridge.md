# 0019: Personal WeChat bridge for an external agent hub

Date: 2026-12-30. Status: accepted design; production activation requires a
separate operator install on the Android device host.

## Decision

Keep Shenzhen tennis-court WeChat alerts on the existing Host Core outbox and
the unauthenticated `POST /v1/wechat/send` Sender contract. Add a separate
Raspberry Pi / Android-host service, `wechat-bridge`, that:

- reads exact-allowlist private chats and `Zacks*` group chats; group text is
  relayed only on an `@Zacks` mention, and group videos pair with that mention
  from the same sender inside a short window;
- shares `/run/wechat-device/device-<serial>.lock` with the Sender and yields
  immediately when the phone is busy, so court alerts keep priority;
- persists inbound events in a local SQLite ledger, uploads exported videos to
  Google Drive, and POSTs JSON to `GROK_BOT_WEBHOOK_URL`;
- exposes `POST /v1/wechat/reply` behind `WECHAT_REPLY_API_TOKEN` and a durable
  reply ledger that calls the existing Sender.

Generic replies do not enter `POST /internal/wechat-enqueue`. That queue remains
the five-minute, venue-gated tennis-court path. Unknown Sender UI outcomes stay
quarantined and are not blindly replayed.

The bridge binds to loopback by default. Publishing it is an operator decision
and does not change the public Sender contract.

Production install is isolated from the live Sender checkout. Each commit is
extracted to `/opt/wechat-bridge-releases/<commit>` and activated through
`/opt/wechat-bridge/current`, with a dedicated Python 3.11+ virtualenv. Personal
Google Drive inboxes use an OAuth user refresh token; service-account upload
remains available for Shared Drives. Drive JSON is exposed to the
`wechat-sender` service user through systemd `LoadCredential`. Outbound Google
and Grok Bot HTTP uses the Pi proxy; loopback Appium and Sender stay direct.

GPT video results return through authenticated `POST /v1/wechat/video-callback`
for localhost admin use, or through a one-time short-TTL
`POST /v1/wechat/video-callback/{lease_token}` capability URL for the public
tunnel. The bridge downloads the Drive file, sends it as a native WeChat album
video, and deletes local and phone temp files. Each admitted video gets a hashed
Task Lease (`max_uses=1`, default TTL 30 minutes) and a follow-up turn cap.
Per-user quota defaults to one free analysis; extra videos get a brief Chinese
notice. Text-only chats without an active video task can be answered by the
optional 售前客服. Pending texts for one chat and sender are coalesced into a
single turn. Unconsumed texts within 180 seconds before a video are attached as
`paired_text` and marked `consumed`; older pending texts are superseded so they
cannot fire late replies. Session titles, Drive filenames, and webhook metadata
use `私聊-<用户名>` / `群聊-<用户名>` and `WECHAT_BRIDGE_GPT_PROJECT_NAME`.

See [wechat_bridge_architecture.md](../wechat_bridge_architecture.md) for the
component diagram, inbound/callback sequence, naming scheme, and Pi resource
limits.
