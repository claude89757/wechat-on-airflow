"""Read-only business acceptance with explicit, complete, privacy-safe evidence."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import text

from wechat_airflow.venue_catalog import VENUE_CATALOG

from .control import runtime_state
from .database import transaction
from .domain import RETIRED_VENUES, VENUES, active_venue_status, utc_now
from .settings import load_tencent_email_settings
from .wechat_worker import SENDER_PROTOCOL_VERSION, sender_readiness

# Installed wheels resolve under site-packages, not the checked-out source tree.
# Production ships the immutable manifest alongside the application image.
ROOT = Path(
    os.environ.get("ZACKS_PROJECT_ROOT")
    or (
        "/opt/airflow/project"
        if Path("/opt/airflow/project/config/active-components.yaml").is_file()
        else str(Path(__file__).resolve().parents[3])
    )
)
COMPONENT_MAX_AGE = {"zacks-notification-worker": 120, "zacks-wechat-worker": 300}
DEFAULT_OBSERVATION_MAX_AGE = timedelta(minutes=10)
OBSERVATION_FRESHNESS_BUFFER = timedelta(minutes=2)
RETIRED_OBSERVATION_SCOPE = "szw:check_and_notify_day_3"
# Baoan's combined scope from the withdrawn integration. The restored producer
# reads one product per run and publishes baoti:outdoor/indoor/covered instead.
RETIRED_BAOTI_SCOPE = "baoti:check_tennis_courts"


def _venue_observation_max_ages(
    schedule_policy: dict[str, Any] | None = None,
) -> dict[str, timedelta]:
    """Derive per-venue observation freshness limits from venue-schedule-policy.yaml.

    Standard 1-6 minute venues keep the strict 10-minute cutoff; slower approved
    cadences (such as 15-minute Futian YDMap inspections with in-slot jitter)
    scale to ``2 * interval + 2 minutes`` so healthy runs never false-fail.
    """
    policy = schedule_policy
    if policy is None:
        policy_path = ROOT / "config/venue-schedule-policy.yaml"
        policy = yaml.safe_load(policy_path.read_text()) if policy_path.is_file() else {}
    exceptions = policy.get("exceptions") if isinstance(policy, dict) else None
    if not isinstance(exceptions, dict):
        return {}
    dag_to_venue = {entry["dagId"]: entry["id"] for entry in VENUE_CATALOG}
    limits: dict[str, timedelta] = {}
    for dag_id, entry in exceptions.items():
        venue_id = dag_to_venue.get(str(dag_id))
        if not venue_id or not isinstance(entry, dict):
            continue
        interval = entry.get("interval_seconds")
        if type(interval) is int and interval > 0:
            computed = timedelta(seconds=interval * 2) + OBSERVATION_FRESHNESS_BUFFER
            limits[venue_id] = max(DEFAULT_OBSERVATION_MAX_AGE, computed)
    return limits


def _observation_max_age(venue_id: str, limits: dict[str, timedelta]) -> timedelta:
    return limits.get(venue_id, DEFAULT_OBSERVATION_MAX_AGE)


def _venue_retirement_policy(
    manifest: dict[str, Any], contract: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Retirements must match the code exactly; a retired venue has no active DAG."""
    retirements = contract.get("retired_venues") or {}
    active_dags = {entry["dag_id"] for entry in manifest["active_dags"]}
    if not isinstance(retirements, dict) or set(retirements) != set(RETIRED_VENUES):
        raise ValueError("Venue retirement does not match the approved venue policy")
    for venue_id, retirement in retirements.items():
        if (
            not isinstance(retirement, dict)
            or venue_id in VENUES
            or retirement.get("venue_name") != RETIRED_VENUES[venue_id]
            or not retirement.get("dag_id")
            or retirement["dag_id"] in active_dags
            or not retirement.get("approved_on")
        ):
            raise ValueError("Venue retirement does not match the approved venue policy")
    return retirements


def venue_observation_health(
    venues: list[dict[str, Any]],
    *,
    manifest: dict[str, Any],
    contract: dict[str, Any],
    now: datetime,
    since: datetime,
    schedule_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check the exact active catalog while preserving withdrawn venue evidence."""
    retirements = _venue_retirement_policy(manifest, contract)
    max_ages = _venue_observation_max_ages(schedule_policy)
    retired = [row for row in venues if row["venue_id"] in RETIRED_VENUES]
    active = [row for row in venues if row["venue_id"] not in RETIRED_VENUES]
    try:
        active_venue_status(venues)
        catalog_matches = True
    except ValueError:
        catalog_matches = False
    return {
        "ok": catalog_matches
        and all(
            row["healthy"]
            and row["last_inspection_at"]
            and row["last_inspection_at"] >= since
            and row["last_inspection_at"]
            > now - _observation_max_age(str(row["venue_id"]), max_ages)
            for row in active
        ),
        "catalogMatches": catalog_matches,
        "storedVenueCount": len(venues),
        "checkedVenueCount": len(active),
        "retiredVenueCount": len(retired),
        "retiredVenues": [{**row, "retirement": retirements[row["venue_id"]]} for row in retired],
        "unknownVenueIds": sorted(
            {row["venue_id"] for row in active if row["venue_id"] not in VENUES}
        ),
    }


def observation_scope_health(
    scopes: list[dict[str, Any]],
    *,
    manifest: dict[str, Any],
    contract: dict[str, Any],
    now: datetime,
    schedule_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep retired history visible without treating it as an active producer."""
    retirements = contract.get("retired_observation_scopes", {})
    retirement = retirements.get(RETIRED_OBSERVATION_SCOPE, {})
    baoti_retirement = retirements.get(RETIRED_BAOTI_SCOPE, {})
    _venue_retirement_policy(manifest, contract)
    max_ages = _venue_observation_max_ages(schedule_policy)
    component = next(
        (entry for entry in manifest["active_dags"] if entry["dag_id"] == "深圳湾网球场巡检"),
        None,
    )
    # These are exact approved lifecycle transitions, not a configurable ignore
    # list. Reactivation requires revising the corresponding retirement policy.
    if (
        set(retirements) != {RETIRED_OBSERVATION_SCOPE, RETIRED_BAOTI_SCOPE}
        or retirement.get("dag_id") != "深圳湾网球场巡检"
        or retirement.get("task_id") != "check_and_notify_day_3"
        or retirement.get("approved_on") != "2026-10-20"
        or component is None
        or "check_and_notify_day_3" in component["tasks"]
        or baoti_retirement.get("dag_id") != "宝安网球中心巡检"
        or baoti_retirement.get("task_id") != "check_tennis_courts"
        or baoti_retirement.get("approved_on") != "2026-11-01"
    ):
        raise ValueError("Observation scope retirement does not match the approved task policy")
    retired = [row for row in scopes if row["observation_key"] in retirements]
    active = [row for row in scopes if row["observation_key"] not in retirements]
    return {
        "ok": bool(active)
        and all(
            row["healthy"]
            and row["last_seen_at"]
            > now - _observation_max_age(str(row["observation_key"]).split(":", 1)[0], max_ages)
            for row in active
        ),
        "storedScopeCount": len(scopes),
        "checkedScopeCount": len(active),
        "retiredScopeCount": len(retired),
        "retiredScopes": [
            {**row, "retirement": retirements[row["observation_key"]]} for row in retired
        ],
    }


def worker_health(component: str) -> bool:
    with transaction() as connection:
        row = (
            connection.execute(
                text(
                    "SELECT deployment_commit, healthy, updated_at FROM zacks.runtime_heartbeats WHERE component=:component"
                ),
                {"component": component},
            )
            .mappings()
            .first()
        )
    return bool(
        row
        and row["healthy"]
        and row["deployment_commit"] == os.environ.get("DEPLOYMENT_COMMIT")
        and row["updated_at"] > utc_now() - timedelta(seconds=COMPONENT_MAX_AGE[component])
    )


def business_report(expected_commit: str, *, require_delivery: bool = False) -> dict[str, Any]:
    state = runtime_state()
    since = state["acceptance_started_at"] or state["deployment_started_at"]
    now = utc_now()
    manifest = yaml.safe_load((ROOT / "config/active-components.yaml").read_text())
    contract = yaml.safe_load((ROOT / "config/host-core-contract.yaml").read_text())
    venue_components = [
        entry
        for entry in manifest["active_dags"]
        if "webapp_observation" in entry.get("notifications", [])
    ]
    auxiliary = [entry for entry in manifest["active_dags"] if entry not in venue_components]
    checks: dict[str, bool] = {
        "exactHostCommit": expected_commit == os.environ.get("DEPLOYMENT_COMMIT"),
        "exactControlCommit": state["deployment_commit"] == expected_commit,
        "acceptanceWindowStarted": state["acceptance_started_at"] is not None,
        "singleHostDeliveryOwner": state["delivery_enabled"] is True,
        "wechatDeliveryEnabled": state["wechat_enabled"] is True,
    }
    api_evidence = state.get("api_acceptance") or {}
    checks["subscriptionApiTransaction"] = (
        api_evidence.get("ok") is True
        and api_evidence.get("complete") is True
        and api_evidence.get("deploymentCommit") == expected_commit
        and api_evidence.get("mode") == "production_transaction_rollback"
        and api_evidence.get("externalTestSends") == 0
    )
    try:
        load_tencent_email_settings()
        checks["emailConfiguration"] = True
    except RuntimeError:
        checks["emailConfiguration"] = False
    with transaction() as connection:
        migration = (
            connection.execute(
                text(
                    "SELECT source_revision, imported_at, details FROM zacks.migration_state WHERE source='cloudflare-d1'"
                )
            )
            .mappings()
            .first()
        )
        proof = migration["details"].get("reconciliation", {}) if migration else {}
        table_proof = {key: value for key, value in proof.items() if isinstance(value, dict)}
        checks["migrationReconciled"] = (
            len(table_proof) == 15
            and proof.get("providerIdentityPreserved") is True
            and all(v.get("sourceCount") == v.get("matchedCount") for v in table_proof.values())
        )
        heartbeats = [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT component, deployment_commit, healthy, updated_at FROM zacks.runtime_heartbeats "
                    "WHERE component IN ('zacks-notification-worker','zacks-wechat-worker')"
                )
            ).mappings()
        ]
        for component, age in COMPONENT_MAX_AGE.items():
            rows = [r for r in heartbeats if r["component"] == component]
            checks[component] = bool(
                rows
                and rows[0]["healthy"]
                and rows[0]["deployment_commit"] == expected_commit
                and rows[0]["updated_at"] > now - timedelta(seconds=age)
            )
        venues = [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT venue_id, venue_name, healthy, last_inspection_at FROM zacks.venue_status ORDER BY venue_id"
                )
            ).mappings()
        ]
        venue_health = venue_observation_health(
            venues, manifest=manifest, contract=contract, now=now, since=since
        )
        checks["allVenueObservations"] = venue_health["ok"]
        scopes = [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT observation_key, healthy, last_seen_at FROM zacks.observation_state ORDER BY observation_key"
                )
            ).mappings()
        ]
        scope_health = observation_scope_health(
            scopes, manifest=manifest, contract=contract, now=now
        )
        checks["allObservationScopesHealthy"] = scope_health["ok"]
        dag_results = []
        for entry in venue_components + auxiliary:
            rows = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT state, start_date, end_date FROM dag_run WHERE dag_id=:dag AND run_type='scheduled' "
                        "AND state IN ('success','failed') ORDER BY end_date DESC NULLS LAST LIMIT 3"
                    ),
                    {"dag": entry["dag_id"]},
                ).mappings()
            ]
            is_venue = entry in venue_components
            required = 3 if is_venue else 1
            relevant = rows[:required]
            complete = len(relevant) == required and all(r["state"] == "success" for r in relevant)
            if is_venue:
                complete = complete and all(
                    r["start_date"] and r["start_date"] >= since for r in relevant
                )
            elif relevant:
                max_age = (
                    timedelta(days=3)
                    if entry["dag_id"] == "zacks_phone_daily_reboot"
                    else timedelta(minutes=20)
                )
                complete = complete and relevant[0]["end_date"] > now - max_age
            dag_results.append(
                {
                    "dagId": entry["dag_id"],
                    "requiredCycles": required,
                    "passed": bool(complete),
                    "recentRuns": relevant,
                }
            )
        checks["allNaturalDagCycles"] = len(venue_components) == len(VENUES) and all(
            r["passed"] for r in dag_results
        )
        paused = connection.execute(
            text("SELECT count(*) FROM dag WHERE dag_id=ANY(:ids) AND is_paused"),
            {"ids": [d["dag_id"] for d in manifest["active_dags"]]},
        ).scalar_one()
        checks["allRequiredDagsUnpaused"] = paused == 0
        queues = {}
        for table in ("notification_outbox", "system_email_outbox", "wechat_outbox"):
            groups = [
                dict(row)
                for row in connection.execute(
                    text(f"""
                SELECT status, count(*) AS count,
                    min(created_at) FILTER (WHERE status IN ('pending','retry','processing','dispatching')) AS oldest
                FROM zacks.{table} GROUP BY status ORDER BY status
            """)
                ).mappings()
            ]
            recent = [
                dict(row)
                for row in connection.execute(
                    text(f"""
                SELECT status, count(*) AS count FROM zacks.{table}
                WHERE created_at >= :since GROUP BY status ORDER BY status
            """),
                    {"since": since},
                ).mappings()
            ]
            queues[table] = {"allHistory": groups, "createdThisRelease": recent}
            unknown = sum(row["count"] for row in recent if row["status"] == "submission_unknown")
            checks[f"{table}:noNewUnknownSubmission"] = unknown == 0
            failed = sum(row["count"] for row in recent if row["status"] == "failed")
            checks[f"{table}:noNewTerminalFailure"] = failed == 0
            overdue = connection.execute(
                text(f"""SELECT count(*) FROM zacks.{table}
                WHERE status IN ('pending','retry','processing','dispatching')
                AND created_at < now() - interval '15 minutes'""")
            ).scalar_one()
            checks[f"{table}:noStalledBacklog"] = overdue == 0
        enqueue_incidents = connection.execute(
            text("""
            SELECT count(*) FROM zacks.wechat_delivery_incidents
            WHERE source LIKE 'enqueue:%' AND resolved_at IS NULL AND last_failed_at >= :since
        """),
            {"since": since},
        ).scalar_one()
        checks["wechatEnqueueIncidentsResolved"] = enqueue_incidents == 0
        natural = dict(
            connection.execute(
                text("""SELECT
            (SELECT count(DISTINCT message_id) FROM zacks.notification_outbox WHERE submitted_at>=:since) AS email_submitted,
            (SELECT count(DISTINCT message_id) FROM zacks.notification_outbox WHERE submitted_at>=:since AND status='delivered') AS email_delivered,
            (SELECT count(*) FROM zacks.wechat_outbox WHERE sent_at>=:since) AS wechat_sent,
            (SELECT count(*) FROM zacks.subscriptions WHERE created_at>=:since) AS subscriptions_created
        """),
                {"since": since},
            )
            .mappings()
            .one()
        )
    sender = sender_readiness()
    checks["senderReady"] = sender.get("ok") is True
    checks["senderProtocolCompatible"] = sender.get("protocolVersion") == SENDER_PROTOCOL_VERSION
    checks["senderDurableIdempotency"] = sender.get("durableIdempotency") is True
    checks["senderTransportNotCloudflareProxied"] = sender.get("cloudflareProxyObserved") is False
    if require_delivery:
        checks["naturalEmailProviderDelivered"] = natural["email_delivered"] > 0
        checks["naturalWeChatDelivered"] = natural["wechat_sent"] > 0
    return {
        "complete": True,
        "schemaVersion": 1,
        "generatedAt": now,
        "since": since,
        "deploymentCommit": expected_commit,
        "ok": all(checks.values()),
        "checks": checks,
        "failedChecks": [key for key, value in checks.items() if not value],
        "migration": {
            "sourceRevision": migration["source_revision"] if migration else None,
            "tables": proof,
        },
        "subscriptionApi": api_evidence,
        "workerHeartbeats": heartbeats,
        "venues": venues,
        "venueObservationHealth": venue_health,
        "observationScopes": scopes,
        "observationScopeHealth": scope_health,
        "dags": dag_results,
        "queues": queues,
        "unresolvedEnqueueIncidents": enqueue_incidents,
        "naturalDelivery": natural,
        "sender": sender,
        "notificationsGeneratedForAcceptance": 0,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=list(COMPONENT_MAX_AGE))
    parser.add_argument("--expected-commit")
    parser.add_argument("--require-delivery", action="store_true")
    args = parser.parse_args()
    if args.worker:
        raise SystemExit(0 if worker_health(args.worker) else 1)
    if not args.expected_commit:
        parser.error("--expected-commit is required")
    report = business_report(args.expected_commit, require_delivery=args.require_delivery)
    print(
        json.dumps(
            report,
            default=lambda value: value.isoformat() if isinstance(value, datetime) else str(value),
            ensure_ascii=False,
        )
    )
    raise SystemExit(0 if report["ok"] else 1)


if __name__ == "__main__":
    main()
