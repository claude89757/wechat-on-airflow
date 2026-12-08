# Troubleshooting

## Airflow UI Returns 502 While Host Core Is Healthy

`airflow.claude89757.cc` routes `/zacks-api/*` to `127.0.0.1:8090` and every other
path to `127.0.0.1:8080`. A public 502 on `/` and `/api/v2/monitor/health`,
together with HTTP 200 from `/zacks-api/api/healthz`, means the tunnel is up and
the Airflow API container is not accepting connections.

The API server runs one uvicorn worker unless configured otherwise. On
2026-11-04 the single worker stopped accepting connections after its 02:56
CST startup log and remained process-alive: Docker reported `running` and
`unhealthy`, with restart count 0 and no OOM. `restart: unless-stopped` does
not replace that process. The triggerer can wedge the same way after PostgreSQL
closes its connection. The healthcheck now records consecutive failures and,
on the fifth, terminates PID 1 so the existing restart policy replaces the
container. The failure counter under `/tmp` is cleared at that kill so the
replacement process still gets a full five-failure window (Docker keeps the
same writable layer, including `/tmp`, across `unless-stopped` restarts).
That behavior is in the image and Compose file, so it starts with
the next Airflow deploy. Until then, recover a wedged process with protected
`service_recover`.

Confirm the deployed commit from the host-core health payload. Run protected
`service_recover` with the current main SHA. That operation records container
state, starts or recreates only the stopped application services from the image
already running beside them, and does not change the host checkout, database,
or Redis. It refuses to mutate when PostgreSQL, Redis, or the host-core API
container is down, and it does not restart an API container that is already
crash-looping or OOM-killed. After the origin returns 200, run `health` with
the deployed SHA.

## Public API Returns 530

HTTP 530 with Cloudflare error 1033 means the edge Worker is up and
`airflow.claude89757.cc` is configured as a Tunnel, but `cloudflared.service`
has no live connector. The browser shows `请求失败 (530)` because that response
has no application `error` field. A 502 on the Airflow UI while
`/zacks-api/api/healthz` is 200 is a different failure: the connector is up
and the API process is not accepting connections.

`service_recover` restarts `cloudflared.service` once when the unit is loaded
but inactive, or when it is active and the public health URLs return 530 or
cannot be reached. It leaves the unit alone when those URLs return an origin
status such as 502. It does not rewrite `/etc/cloudflared`, change the tunnel
identity, or change the host checkout. After public
`/api/v2/monitor/health` and `/zacks-api/api/healthz` both return 200, run
`health` with the deployed SHA.

## DAG Import Error

Run `make test-dags`, then inspect the exact file and traceback. Reusable modules
must remain outside `dags/`; do not fix imports by mutating `sys.path`.

## CRLand Inspection Failure

Start with the owner-only issue 39 commands using the exact deployed full SHA:

```text
/ops airflow-health <full-sha>
/ops crland-inspection-diagnose <full-sha>
```

The health command retains the complete production gate. The diagnosis reads
only the three most recent completed scheduled runs of each CRLand DAG and
returns safe task/attempt evidence, including account slots, numeric upstream
codes, and allowlisted error categories. It makes no venue requests and sends
no notifications. Check `commit_matches`, `evidence_complete`, and
`all_recent_runs_successful` separately: a successful collection can contain
failed runs. `inspection_skipped_count` marks intentional idle observations;
use `api_success_count` and `rotation_selections` for evidence of actual daytime
polling and account rotation. See `production-deployment.md` for the acceptance
procedure.

If the Shenzhen Bay DAG runs quickly or appears successful while Web reports the
venue as unhealthy, inspect all `day_0` through `day_2` task logs. The fourth-day
task was retired by explicit user request on 2026-10-20; its historical failed
runs remain visible and must not be relabeled as successful. An
`UNSAFE_LEGACY_RENEGOTIATION_DISABLED` error means the upstream booking host
still requires legacy TLS server renegotiation. The CRLand client mounts
a compatibility SSL context only for `wlhmobile.crland.com.cn`; certificate
verification remains enabled and the setting must not be applied globally.

The Shenzhen Bay observation merges the outdoor and covered booking areas. A
failure in either request must fail the task and publish one unhealthy `szw`
observation; do not publish a partial result as healthy. The Greater Bay Area
venue uses the same client and authorization but publishes its own `gba`
observation from a separate DAG.

Greater Bay Area business code `2000` with a three-day booking-window message
means the requested date is outside the upstream horizon. The DAG must remain
wired to `day_0` through `day_2`; do not convert this response into healthy
empty availability.

If TLS succeeds but the API returns code `403` with a missing WeChat token
message, the sensitive `SZW_API_AUTHORIZATION` Variable is no longer accepted.
Refresh it through the approved configuration procedure and validate it with a
read-only query. Never print or commit the Variable value.

An upstream booking request failure must publish an unhealthy Web observation
and then fail the Airflow task. A successful task with an unhealthy observation
is a false-success regression. Validate the adapter with the unit tests and a
read-only upstream query; do not trigger email or WeChat delivery during the
check.

The client retries HTTP 403, 429, 5xx, malformed JSON, and transport failures
with a short bounded delay because the upstream intermittently rejects bursts.
Other application business codes fail immediately. Repeated 403 responses after
the bounded attempts still mark the observation unhealthy and fail the task.

## Email Delay or Failure

Check the Airflow Web observation result, Worker logs, D1 notification outbox,
and Tencent SES result category. Do not print addresses or secret values.
Airflow has no fixed email recipient lists and must not send email directly.
An observation or email failure must not fail the venue DAG.

If email verification returns `验证码发送失败，请稍后重试`, inspect Worker logs
and query only grouped D1 outbox status/error counts. `FrequencyLimit` means
too many messages targeted one address; `ExceedSendLimit` means venue mail
consumed the provider's daily account quota. Do not reveal addresses while
diagnosing. Confirm that current code sends recipient digests, that the
Shanghai-day venue delivery count is below `NOTIFICATION_DAILY_SEND_LIMIT`,
and that failed historical rows are not replayed. Provider daily limits may
still require waiting for the provider reset after the source defect is fixed.

## NSWTT Free-Court Inspection Failure

The Dashah River free-court DAG must query the calendar before slice data. A
date is queryable only when calendar sale fields are all `200`; it supports
subscriber notification only when the free slice response also contains at
least one place. An empty place list is expected on dates with no free-court
release and must remain a healthy empty observation. Authentication expiry
fails the task and requires rotating the protected GitHub Environment secret,
then running `nswtt_config_sync` before the next deployment health check.

## Dashah International YDMap Inspection Failure

The paid Dashah International DAG SSHes to the Raspberry Pi scrape host and
curls the loopback inspect endpoint. A captcha, empty JSON, or SSH failure is
an unhealthy observation, not an email event. Confirm `dsh-ydmap-scraper`
is active on the Pi, port `8788` remains loopback-only, and Airflow Variable
`PI_DEVICE_SSH` exists. Rotate the GitHub `PI_DEVICE_SSH_*` secrets, then run
`pi_device_ssh_sync` before the next deployment health check. Do not expose the
scrape port or copy the workstation `.env` onto the Airflow host.

### Pi SSH `Error reading SSH protocol banner`

The DAG run stays `success` because the watcher publishes `healthy=False`, so
count this error in the task logs instead. Airflow and the Pi workflows reach
sshd through an FRP forward, and internet brute force uses the same forward. sshd
therefore sees every client as `127.0.0.1`. When too many unauthenticated
connections are open, sshd randomly drops new ones with `Exceeded MaxStartups`.
paramiko reports that drop as this banner error.

Use the Pi operations MCP for these read-only checks:

- The listener process title (`ps -eo args= | grep listener`) shows
  `N of <start>-<full> startups`. Drops begin above the start value.
- A few local banner probes to `127.0.0.1:22` answer `Exceeded MaxStartups`
  while drops are happening.
- The ssh journal is volatile. A flood rotates it in a few hours, and individual
  drops are logged only at VERBOSE, so a missing log line proves nothing.

Per-source limits (`PerSourceMaxStartups`, `PerSourcePenalties`) and a Pi-side
fail2ban would punish the shared loopback source, which locks out Airflow too.
Since 2026-11-26 the Pi carries an owner-approved drop-in,
`/etc/ssh/sshd_config.d/40-zacks-startups.conf`, containing
`MaxStartups 100:30:256`. To roll back, delete the file, run `sshd -t`, then
`systemctl reload ssh`. Any further sshd or exposure change requires owner
approval: key-only login, restricting the FRP port, or retiring it. Issue #39
records the options.

## WeChat Failure

Check sender `/healthz`, `device_busy` responses, Appium availability, device
state, and `WECHAT_SEND_FALLBACK_OUTBOX`. A `device_busy` response means the
sender waited for the in-process device lock and still timed out; Airflow waits
and retries that error before recording the outbox. Email must continue
independently. Confirm that Web observation publication completed before the
WeChat attempt. Do not send a live test without approval.

On the Android host, confirm `wechat-sender.service` is both enabled and active.
If Appium is ready but port `7001` has no listener, deploy the exact pushed
commit with `scripts/install_wechat_sender.sh`; a restart alone is not a durable
repair. Preserve the incident outbox and verify new failures stop accumulating.

Use `make sender-diagnose` when `/readyz` fails. The protected operation reports
service, Appium, ADB state counts, and whether a USB ADB interface is present;
it suppresses device serials. For a stale ADB or Appium process, run
`make sender-recover`. Recovery rebuilds the ADB server, settles USB devices,
restarts Appium and the sender, and waits up to one minute for readiness. It
does not reboot the phone or send a message. If the result is
`adb_usb_interface_absent`, stop: software recovery cannot replace a missing
USB connection, disabled USB debugging, or a powered-off device.

If venue DAGs continuously contend for the one-device sender, stop new work and
clear the current Celery workload with:

```text
make wechat-quiesce TARGET_COMMIT=<currently-deployed-full-sha>
```

If an interrupted deployment leaves all declared DAGs paused after external
prerequisites are healthy, restore scheduling without triggering historical
runs:

```bash
make airflow-resume TARGET_COMMIT=<pushed-full-sha>
```

If an exact-commit deployment cannot drain current task instances after the
DAGs are paused, use the bounded recovery deployment. It terminates only active
work for manifest-declared DAGs, flushes the dedicated Celery broker, preserves
incident outboxes and history, and then performs the normal deployment:

```bash
make deploy-recovery DEPLOY_ARGS="--target-commit <pushed-full-sha>"
```

The protected operation pauses all seven WeChat-producing venue DAGs, freezes the
scheduler, worker, and triggerer, marks the current active task instances and
DAG runs as failed, flushes the dedicated Celery Redis broker, and restarts
Airflow.
It leaves proxy and phone-maintenance DAGs eligible for their next schedules.
It does not delete run history or replay/delete `WECHAT_SEND_FALLBACK_OUTBOX`.
Unpause the venue DAGs only after sender navigation is repaired and verified.

## Duplicate Notification

Stop manual retries. For subscriber email, inspect the D1
`(subscription_id, event_key)` identity and notification outbox. For WeChat,
verify that the Airflow venue cache was written before delivery and compare the
message identity with its fallback outbox. Check for overlapping DAG runs and
preserve evidence before changing either cache. A repeated booking mini-program
card in the same chat within two hours is a cooldown-cache miss, not a new
slot; Shenzhen Bay and Greater Bay Area share the 未来荟 program. Dashah
International uses 威逊文体, Fuzhongfu uses 泛思博特, and PICKLE POP Bao'an
uses PICKLEPOP宝安摩天轮馆.

## Phone Reboot Failure

Run `make phone-diagnose` first. It reports the latest failed task and filtered,
redacted error signatures through the protected GitHub production Environment;
it never emits Variable values and its current-state probe runs only the
read-only `adb devices` command. It does not reboot the device. Then validate
the `APPIUM_SERVER_LIST` shape by field names only and inspect the identified
SSH or ADB boundary. The DAG must never fall back to an unrelated device when
multiple devices are online.

Every resolved incident should add a regression test or update this runbook,
the component manifest, or an ADR.

## Metadata Cleanup

Do not run `airflow db clean` inside a DAG task. Airflow 3 task subprocesses are
isolated from direct metadata database access. Use `make db-cleanup-check` for
the read-only deployment-manager probe. Apply mode requires explicit approval
for a concrete cutoff and must not be used to make health checks green.
