#!/usr/bin/env python3
"""Owner administration CLI for Zacks iOS multi-city/multi-sport venue demand board."""

from __future__ import annotations

import argparse
import json

from sqlalchemy import text

from wechat_airflow.host_core.database import transaction
from wechat_airflow.host_core.domain import utc_now
from wechat_airflow.ios_core.database import ensure_ios_schema
from wechat_airflow.ios_core.demand_service import (
    admin_approve_request,
    admin_merge_request,
    admin_update_request_status,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage Zacks iOS venue demand board requests.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser(
        "list", help="List venue requests (default: pending_review + approved)."
    )
    p_list.add_argument(
        "--moderation",
        default="all",
        choices=["all", "pending_review", "approved", "merged", "rejected"],
    )

    p_approve = sub.add_parser("approve", help="Approve and publish a pending venue request.")
    p_approve.add_argument("request_id")
    p_approve.add_argument("--title", default=None, help="Optional normalized public venue title.")
    p_approve.add_argument(
        "--status", default=None, choices=["collected", "evaluating", "developing", "launched"]
    )
    p_approve.add_argument("--update", default=None, help="Official broadcast text.")

    p_update = sub.add_parser(
        "update", help="Update request roadmap status and append official broadcast."
    )
    p_update.add_argument("request_id")
    p_update.add_argument(
        "--status",
        required=True,
        choices=["collected", "evaluating", "developing", "launched", "declined"],
    )
    p_update.add_argument("--update", required=True, help="Official broadcast text.")

    p_merge = sub.add_parser(
        "merge", help="Merge a duplicate request into a target approved request."
    )
    p_merge.add_argument("source_id")
    p_merge.add_argument("target_id")

    sub.add_parser("reports", help="List open content reports for Guideline 1.2 moderation.")

    args = parser.parse_args()
    ensure_ios_schema()
    now = utc_now()

    with transaction() as conn:
        if args.cmd == "list":
            where = "" if args.moderation == "all" else "WHERE moderation_status = :mod"
            rows = [
                dict(r)
                for r in conn.execute(
                    text(
                        f"""
                        SELECT id, city_name, sport_name, venue_name, status, moderation_status,
                               vote_count, private_booking_notes, latest_update, updated_at
                        FROM zacks_ios.venue_requests
                        {where}
                        ORDER BY
                            CASE WHEN moderation_status = 'pending_review' THEN 0 ELSE 1 END,
                            vote_count DESC, updated_at DESC
                        LIMIT 100
                        """
                    ),
                    {"mod": args.moderation} if args.moderation != "all" else {},
                ).mappings()
            ]
            print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
            return 0

        if args.cmd == "approve":
            res = admin_approve_request(
                conn,
                request_id=args.request_id,
                normalized_title=args.title,
                status=args.status,
                update_text=args.update,
                now=now,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "update":
            res = admin_update_request_status(
                conn,
                request_id=args.request_id,
                status=args.status,
                update_text=args.update,
                now=now,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "merge":
            res = admin_merge_request(
                conn,
                source_request_id=args.source_id,
                target_request_id=args.target_id,
                now=now,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "reports":
            rows = [
                dict(r)
                for r in conn.execute(
                    text(
                        """
                        SELECT id, target_type, target_id, reason, detail, status, created_at
                        FROM zacks_ios.content_reports
                        WHERE status = 'open'
                        ORDER BY created_at DESC
                        LIMIT 50
                        """
                    )
                ).mappings()
            ]
            print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
