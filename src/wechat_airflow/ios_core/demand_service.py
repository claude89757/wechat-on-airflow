"""Multi-city/multi-sport catalog and pre-moderated venue demand & progress board."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection

from wechat_airflow.host_core.domain import SHANGHAI, VENUES, jsonable_datetime

from .auth_service import require_active_user

DEFAULT_CITY_CODE: Final = "shenzhen"
DEFAULT_SPORT_TYPE: Final = "tennis"

MAX_DAILY_REQUESTS_PER_USER: Final = 3
MAX_DAILY_NOTES_PER_USER: Final = 5
MAX_VENUE_NAME_LENGTH: Final = 60
MAX_PRIVATE_NOTE_LENGTH: Final = 400
MAX_REPORT_DETAIL_LENGTH: Final = 300


@dataclass(frozen=True)
class ActiveCatalogEntry:
    city_code: str
    city_name: str
    sport_type: str
    sport_name: str
    emoji: str
    subtitle: str

    def venue_ids(self) -> tuple[str, ...]:
        if self.city_code == DEFAULT_CITY_CODE and self.sport_type == DEFAULT_SPORT_TYPE:
            return tuple(sorted(VENUES.keys()))
        return ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "cityCode": self.city_code,
            "cityName": self.city_name,
            "sportType": self.sport_type,
            "sportName": self.sport_name,
            "emoji": self.emoji,
            "subtitle": self.subtitle,
            "venueCount": len(self.venue_ids()),
            "active": True,
        }


ACTIVE_CATALOG_ENTRIES: Final[tuple[ActiveCatalogEntry, ...]] = (
    ActiveCatalogEntry(
        city_code="shenzhen",
        city_name="深圳",
        sport_type="tennis",
        sport_name="网球",
        emoji="🎾",
        subtitle="实时空位巡检 · 支持风雨场过滤",
    ),
)

POPULAR_CITIES: Final[tuple[tuple[str, str], ...]] = (
    ("shenzhen", "深圳"),
    ("guangzhou", "广州"),
    ("shanghai", "上海"),
    ("beijing", "北京"),
    ("hangzhou", "杭州"),
    ("chengdu", "成都"),
    ("suzhou", "苏州"),
    ("nanjing", "南京"),
    ("wuhan", "武汉"),
    ("chongqing", "重庆"),
    ("zhuhai", "珠海"),
    ("dongguan", "东莞"),
    ("foshan", "佛山"),
    ("xiamen", "厦门"),
    ("hongkong", "香港"),
)
_CITY_NAME_TO_CODE: Final[dict[str, str]] = {name: code for code, name in POPULAR_CITIES}
_CITY_CODE_TO_NAME: Final[dict[str, str]] = dict(POPULAR_CITIES)

SUPPORTED_SPORTS: Final[tuple[tuple[str, str, str], ...]] = (
    ("tennis", "网球", "🎾"),
    ("badminton", "羽毛球", "🏸"),
    ("pickleball", "匹克球", "🏓"),
    ("other", "其他运动", "🏟️"),
)
_SPORT_BY_CODE: Final[dict[str, tuple[str, str]]] = {
    code: (name, emoji) for code, name, emoji in SUPPORTED_SPORTS
}

QUICK_REACTION_TAGS: Final[tuple[tuple[str, str, str], ...]] = (
    ("evening", "急需晚场提醒", "moon.stars.fill"),
    ("weekend", "周末常去", "sun.max.fill"),
    ("indoor", "希望支持室内/风雨场", "house.fill"),
    ("hard_to_book", "这家特别难抢", "bolt.fill"),
)
VALID_QUICK_TAG_CODES: Final[frozenset[str]] = frozenset(code for code, _, _ in QUICK_REACTION_TAGS)

VALID_REQUEST_STATUSES: Final[frozenset[str]] = frozenset(
    {"collected", "evaluating", "developing", "launched", "declined"}
)
VALID_MODERATION_STATUSES: Final[frozenset[str]] = frozenset(
    {"pending_review", "approved", "rejected", "merged"}
)
VALID_REPORT_REASONS: Final[frozenset[str]] = frozenset(
    {"spam_ad", "duplicate", "inappropriate", "incorrect_info", "other"}
)

_WHITESPACE_RE: Final = re.compile(r"\s+")
_SLUG_SAFE_RE: Final = re.compile(r"[^a-z0-9_]+")
_KEY_STRIP_RE: Final = re.compile(r"[\s\-_·.,，。()（）【】\[\]/]+")

INITIAL_SEED_REQUESTS: Final[tuple[dict[str, Any], ...]] = (
    {
        "id": "seed-gz-tianhe-tennis",
        "city_code": "guangzhou",
        "city_name": "广州",
        "sport_type": "tennis",
        "sport_name": "网球",
        "venue_name": "天河体育中心网球场",
        "status": "developing",
        "latest_update": "广州首批跨城网球试点，正在调研放号规律与晚间黄金时段巡检适配。",
        "timeline": [
            {"date": "12/12", "text": "纳入跨城首批试点调研，重点验证 18:00–22:00 放场规律。"},
            {"date": "12/08", "text": "官方发起收录并公开公示，欢迎广州球友 +1 投票。"},
        ],
    },
    {
        "id": "seed-sz-chunjiang-badminton",
        "city_code": "shenzhen",
        "city_name": "深圳",
        "sport_type": "badminton",
        "sport_name": "羽毛球",
        "venue_name": "深圳湾体育中心（春茧）羽毛球馆",
        "status": "evaluating",
        "latest_update": "深圳多运动扩展首批候选场馆，按球友投票热度决定接入排期。",
        "timeline": [
            {"date": "12/11", "text": "进入深圳热门羽毛球场馆接入优先级评估。"},
            {"date": "12/06", "text": "需求单收录公示，支持标签表态常用时段。"},
        ],
    },
    {
        "id": "seed-sh-qizhong-tennis",
        "city_code": "shanghai",
        "city_name": "上海",
        "sport_type": "tennis",
        "sport_name": "网球",
        "venue_name": "上海仙霞 / 旗忠网球中心",
        "status": "evaluating",
        "latest_update": "华东区域呼声较高的网球场馆，正在评估开放预约渠道与覆盖范围。",
        "timeline": [
            {"date": "12/10", "text": "开启上海地区第一批网球场调研评估。"},
            {"date": "12/05", "text": "需求单收录公示。"},
        ],
    },
    {
        "id": "seed-sz-xiangmi-pickleball",
        "city_code": "shenzhen",
        "city_name": "深圳",
        "sport_type": "pickleball",
        "sport_name": "匹克球",
        "venue_name": "深圳香蜜湖 / 后海匹克球场",
        "status": "collected",
        "latest_update": "已收录至多运动许愿池，欢迎球友 +1 投票推动立项。",
        "timeline": [
            {"date": "12/09", "text": "需求单收录公示。"},
        ],
    },
    {
        "id": "seed-sz-dashahe-tennis",
        "city_code": "shenzhen",
        "city_name": "深圳",
        "sport_type": "tennis",
        "sport_name": "网球",
        "venue_name": "大沙河国际网球中心（含风雨场）",
        "status": "launched",
        "latest_update": "已正式接入深圳网球实时巡检，支持室内风雨场过滤与放场秒推。",
        "timeline": [
            {"date": "12/01", "text": "正式上线「深圳 · 网球」，可在找场页直接订阅盯场。"},
            {"date": "11/25", "text": "完成室内风雨场与室外硬地区分适配。"},
        ],
    },
)


def resolve_active_catalog_entry(
    city_code: str | None = None,
    sport_type: str | None = None,
) -> ActiveCatalogEntry:
    normalized_city = (city_code or DEFAULT_CITY_CODE).strip().lower() or DEFAULT_CITY_CODE
    normalized_sport = (sport_type or DEFAULT_SPORT_TYPE).strip().lower() or DEFAULT_SPORT_TYPE
    for entry in ACTIVE_CATALOG_ENTRIES:
        if entry.city_code == normalized_city and entry.sport_type == normalized_sport:
            return entry
    raise HTTPException(
        status_code=400,
        detail="该城市或运动暂未开通实时巡检，请前往需求公示看板投票或提交需求单",
    )


def normalize_city(city_name: str, city_code: str | None = None) -> tuple[str, str]:
    clean_name = _WHITESPACE_RE.sub(" ", (city_name or "").strip())
    if clean_name.endswith("市") and len(clean_name) > 2:
        clean_name = clean_name[:-1]
    if not clean_name and city_code:
        mapped = _CITY_CODE_TO_NAME.get(city_code.strip().lower())
        if mapped:
            clean_name = mapped
    if len(clean_name) < 2 or len(clean_name) > 24:
        raise HTTPException(status_code=400, detail="请填写有效的城市名称（2–24 个字符）")
    if clean_name in _CITY_NAME_TO_CODE:
        return _CITY_NAME_TO_CODE[clean_name], clean_name
    if city_code:
        safe_code = _SLUG_SAFE_RE.sub("_", city_code.strip().lower()).strip("_")
        if safe_code:
            return safe_code[:32], clean_name
    # Deterministic slug for custom Chinese/Unicode city names.
    hex_slug = "city_" + clean_name.encode("utf-8").hex()[:24]
    return hex_slug, clean_name


def normalize_sport(sport_type: str) -> tuple[str, str]:
    code = (sport_type or "").strip().lower()
    matched = _SPORT_BY_CODE.get(code)
    if matched is None:
        raise HTTPException(status_code=400, detail="不支持的运动类型")
    return code, matched[0]


def normalize_venue_key(city_code: str, sport_type: str, venue_name: str) -> str:
    compact = _KEY_STRIP_RE.sub("", venue_name.strip().lower())
    return f"{city_code}:{sport_type}:{compact}"


def _clean_text(raw: str | None, *, max_len: int, field_label: str, required: bool) -> str | None:
    cleaned = _WHITESPACE_RE.sub(" ", (raw or "").strip())
    if not cleaned:
        if required:
            raise HTTPException(status_code=400, detail=f"请填写{field_label}")
        return None
    if len(cleaned) > max_len:
        raise HTTPException(status_code=400, detail=f"{field_label}最多 {max_len} 个字符")
    return cleaned


def seed_initial_venue_requests(connection: Connection, *, now: datetime) -> None:
    """Idempotently populate curated initial roadmap items so first-time users see how voting works."""
    for item in INITIAL_SEED_REQUESTS:
        norm_key = normalize_venue_key(
            str(item["city_code"]),
            str(item["sport_type"]),
            str(item["venue_name"]),
        )
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.venue_requests(
                    id, city_code, city_name, sport_type, sport_name,
                    venue_name, normalized_key, private_booking_notes,
                    status, moderation_status, latest_update, timeline_json,
                    vote_count, is_seed, created_at, updated_at
                )
                VALUES (
                    :id, :city_code, :city_name, :sport_type, :sport_name,
                    :venue_name, :normalized_key, NULL,
                    :status, 'approved', :latest_update, CAST(:timeline_json AS jsonb),
                    0, true, :now, :now
                )
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "id": item["id"],
                "city_code": item["city_code"],
                "city_name": item["city_name"],
                "sport_type": item["sport_type"],
                "sport_name": item["sport_name"],
                "venue_name": item["venue_name"],
                "normalized_key": norm_key,
                "status": item["status"],
                "latest_update": item["latest_update"],
                "timeline_json": json.dumps(item["timeline"], ensure_ascii=False),
                "now": now,
            },
        )


def _demand_summary(connection: Connection) -> dict[str, int]:
    rows = list(
        connection.execute(
            text(
                """
                SELECT status, count(*) AS cnt
                FROM zacks_ios.venue_requests
                WHERE moderation_status = 'approved'
                GROUP BY status
                """
            )
        ).mappings()
    )
    by_status = {str(r["status"]): int(r["cnt"]) for r in rows}
    total = sum(by_status.values())
    return {
        "totalApproved": total,
        "developingCount": by_status.get("developing", 0),
        "evaluatingCount": by_status.get("evaluating", 0),
        "collectedCount": by_status.get("collected", 0),
        "launchedCount": by_status.get("launched", 0),
    }


def build_catalog_payload(
    connection: Connection,
    *,
    comments_mode: str = "disabled",
) -> dict[str, Any]:
    upcoming_rows = list(
        connection.execute(
            text(
                """
                SELECT city_code, city_name, sport_type, sport_name,
                       count(*) AS request_count,
                       COALESCE(SUM(vote_count), 0) AS total_votes,
                       MAX(CASE status
                           WHEN 'developing' THEN 3
                           WHEN 'evaluating' THEN 2
                           WHEN 'collected' THEN 1
                           ELSE 0
                       END) AS max_stage
                FROM zacks_ios.venue_requests
                WHERE moderation_status = 'approved'
                  AND status IN ('collected', 'evaluating', 'developing')
                GROUP BY city_code, city_name, sport_type, sport_name
                ORDER BY total_votes DESC, max_stage DESC, city_name ASC
                LIMIT 12
                """
            )
        ).mappings()
    )
    stage_to_status = {3: "developing", 2: "evaluating", 1: "collected"}
    upcoming_entries: list[dict[str, Any]] = []
    for row in upcoming_rows:
        sport_code = str(row["sport_type"])
        sport_emoji = _SPORT_BY_CODE.get(sport_code, ("其他运动", "🏟️"))[1]
        upcoming_entries.append(
            {
                "cityCode": str(row["city_code"]),
                "cityName": str(row["city_name"]),
                "sportType": sport_code,
                "sportName": str(row["sport_name"]),
                "emoji": sport_emoji,
                "status": stage_to_status.get(int(row["max_stage"] or 1), "collected"),
                "requestCount": int(row["request_count"]),
                "totalVotes": int(row["total_votes"]),
            }
        )

    return {
        "defaultCityCode": DEFAULT_CITY_CODE,
        "defaultSportType": DEFAULT_SPORT_TYPE,
        "activeEntries": [entry.to_dict() for entry in ACTIVE_CATALOG_ENTRIES],
        "upcomingEntries": upcoming_entries,
        "demandSummary": _demand_summary(connection),
        "supportedSports": [
            {"code": code, "name": name, "emoji": emoji} for code, name, emoji in SUPPORTED_SPORTS
        ],
        "popularCities": [{"code": code, "name": name} for code, name in POPULAR_CITIES[:8]],
        "quickTags": [
            {"code": code, "label": label, "sfSymbol": symbol}
            for code, label, symbol in QUICK_REACTION_TAGS
        ],
        "featureFlags": {
            "commentsMode": comments_mode,
            "commentsEnabled": comments_mode != "disabled",
        },
    }


def _blocked_user_ids(connection: Connection, user_id: str | None) -> set[str]:
    if not user_id:
        return set()
    return {
        str(uid)
        for uid in connection.execute(
            text(
                """
                SELECT blocked_user_id
                FROM zacks_ios.user_blocks
                WHERE blocker_user_id = :user_id
                """
            ),
            {"user_id": user_id},
        ).scalars()
    }


def _load_tag_counts_and_mine(
    connection: Connection,
    request_ids: list[str],
    user_id: str | None,
) -> tuple[dict[str, dict[str, int]], dict[str, list[str]]]:
    if not request_ids:
        return {}, {}
    counts_by_req: dict[str, dict[str, int]] = {
        rid: {code: 0 for code, _, _ in QUICK_REACTION_TAGS} for rid in request_ids
    }
    rows = connection.execute(
        text(
            """
            SELECT request_id, tag_code, count(*) AS cnt
            FROM zacks_ios.venue_request_tags
            WHERE request_id = ANY(:ids)
            GROUP BY request_id, tag_code
            """
        ),
        {"ids": request_ids},
    ).mappings()
    for row in rows:
        rid = str(row["request_id"])
        code = str(row["tag_code"])
        if rid in counts_by_req and code in VALID_QUICK_TAG_CODES:
            counts_by_req[rid][code] = int(row["cnt"])

    mine_by_req: dict[str, list[str]] = {rid: [] for rid in request_ids}
    if user_id:
        my_rows = connection.execute(
            text(
                """
                SELECT request_id, tag_code
                FROM zacks_ios.venue_request_tags
                WHERE request_id = ANY(:ids) AND user_id = :user_id
                """
            ),
            {"ids": request_ids, "user_id": user_id},
        ).mappings()
        for row in my_rows:
            rid = str(row["request_id"])
            code = str(row["tag_code"])
            if rid in mine_by_req and code in VALID_QUICK_TAG_CODES:
                mine_by_req[rid].append(code)
    return counts_by_req, mine_by_req


def _load_my_voted_ids(
    connection: Connection,
    request_ids: list[str],
    user_id: str | None,
) -> set[str]:
    if not request_ids or not user_id:
        return set()
    return {
        str(rid)
        for rid in connection.execute(
            text(
                """
                SELECT request_id
                FROM zacks_ios.venue_request_votes
                WHERE request_id = ANY(:ids) AND user_id = :user_id
                """
            ),
            {"ids": request_ids, "user_id": user_id},
        ).scalars()
    }


def _parse_timeline(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            items = []
    else:
        items = []
    normalized: list[dict[str, str]] = []
    for entry in items:
        if isinstance(entry, dict):
            normalized.append(
                {
                    "date": str(entry.get("date") or ""),
                    "text": str(entry.get("text") or ""),
                }
            )
    return normalized


def _serialize_request(
    row: dict[str, Any],
    *,
    viewer_user_id: str | None,
    my_voted_ids: set[str],
    tag_counts: dict[str, int],
    my_tags: list[str],
    include_timeline: bool,
) -> dict[str, Any]:
    rid = str(row["id"])
    submitter = str(row["submitted_by_user_id"]) if row.get("submitted_by_user_id") else None
    is_mine = bool(viewer_user_id and submitter == viewer_user_id)
    sport_code = str(row["sport_type"])
    sport_emoji = _SPORT_BY_CODE.get(sport_code, ("其他运动", "🏟️"))[1]
    data: dict[str, Any] = {
        "id": rid,
        "cityCode": str(row["city_code"]),
        "cityName": str(row["city_name"]),
        "sportType": sport_code,
        "sportName": str(row["sport_name"]),
        "sportEmoji": sport_emoji,
        "venueName": str(row["venue_name"]),
        "status": str(row["status"]),
        "moderationStatus": str(row["moderation_status"]),
        "mergedIntoId": str(row["merged_into_id"]) if row.get("merged_into_id") else None,
        "latestUpdate": str(row.get("latest_update") or ""),
        "voteCount": int(row["vote_count"] or 0),
        "myVoted": rid in my_voted_ids,
        "isMine": is_mine,
        "isSeed": bool(row.get("is_seed")),
        "canBlockSubmitter": bool(submitter and not is_mine),
        "submitterRef": submitter if (submitter and not is_mine) else None,
        "tagCounts": tag_counts,
        "myTags": sorted(my_tags),
        "createdAt": jsonable_datetime(row.get("created_at")),
        "updatedAt": jsonable_datetime(row.get("updated_at")),
    }
    if include_timeline:
        data["timeline"] = _parse_timeline(row.get("timeline_json"))
        # Private notes are NEVER exposed to anyone except the original submitter.
        data["privateBookingNotes"] = (
            str(row["private_booking_notes"])
            if is_mine and row.get("private_booking_notes")
            else None
        )
    return data


def list_venue_requests(
    connection: Connection,
    *,
    user_id: str | None,
    status_filter: str | None = None,
    city_code: str | None = None,
    sport_type: str | None = None,
    mine_only: bool = False,
    query: str | None = None,
    comments_mode: str = "disabled",
) -> dict[str, Any]:
    if mine_only and not user_id:
        return {
            "items": [],
            "summary": _demand_summary(connection),
            "featureFlags": {
                "commentsMode": comments_mode,
                "commentsEnabled": comments_mode != "disabled",
            },
        }

    blocked = _blocked_user_ids(connection, user_id)
    clauses: list[str] = []
    params: dict[str, Any] = {}

    if mine_only:
        assert user_id is not None
        clauses.append(
            "(submitted_by_user_id = :uid OR EXISTS ("
            "SELECT 1 FROM zacks_ios.venue_request_votes v "
            "WHERE v.request_id = zacks_ios.venue_requests.id AND v.user_id = :uid))"
        )
        params["uid"] = user_id
    elif user_id:
        clauses.append("(moderation_status = 'approved' OR submitted_by_user_id = :uid)")
        params["uid"] = user_id
    else:
        clauses.append("moderation_status = 'approved'")

    if status_filter and status_filter.strip().lower() in VALID_REQUEST_STATUSES:
        clauses.append("status = :status_filter")
        params["status_filter"] = status_filter.strip().lower()

    if city_code and city_code.strip():
        clauses.append("(city_code = :city_code OR city_name = :city_raw)")
        params["city_code"] = city_code.strip().lower()
        params["city_raw"] = city_code.strip()

    if sport_type and sport_type.strip().lower() in _SPORT_BY_CODE:
        clauses.append("sport_type = :sport_type")
        params["sport_type"] = sport_type.strip().lower()

    if query and query.strip():
        clauses.append("(venue_name ILIKE :q OR city_name ILIKE :q OR sport_name ILIKE :q)")
        params["q"] = f"%{query.strip()}%"

    where_sql = " AND ".join(clauses) if clauses else "TRUE"
    rows = [
        dict(row)
        for row in connection.execute(
            text(
                f"""
                SELECT id, city_code, city_name, sport_type, sport_name, venue_name,
                       status, moderation_status, merged_into_id, submitted_by_user_id,
                       latest_update, timeline_json, vote_count, is_seed,
                       created_at, updated_at
                FROM zacks_ios.venue_requests
                WHERE {where_sql}
                ORDER BY
                    CASE WHEN moderation_status = 'pending_review' THEN 0 ELSE 1 END ASC,
                    CASE status
                        WHEN 'developing' THEN 0
                        WHEN 'evaluating' THEN 1
                        WHEN 'collected' THEN 2
                        WHEN 'launched' THEN 3
                        ELSE 4
                    END ASC,
                    vote_count DESC,
                    updated_at DESC
                LIMIT 100
                """
            ),
            params,
        ).mappings()
    ]
    visible_rows = [
        r
        for r in rows
        if not r.get("submitted_by_user_id") or str(r["submitted_by_user_id"]) not in blocked
    ]
    req_ids = [str(r["id"]) for r in visible_rows]
    tag_counts_map, my_tags_map = _load_tag_counts_and_mine(connection, req_ids, user_id)
    my_voted_ids = _load_my_voted_ids(connection, req_ids, user_id)

    items = [
        _serialize_request(
            row,
            viewer_user_id=user_id,
            my_voted_ids=my_voted_ids,
            tag_counts=tag_counts_map.get(str(row["id"]), {}),
            my_tags=my_tags_map.get(str(row["id"]), []),
            include_timeline=False,
        )
        for row in visible_rows
    ]
    return {
        "items": items,
        "summary": _demand_summary(connection),
        "featureFlags": {
            "commentsMode": comments_mode,
            "commentsEnabled": comments_mode != "disabled",
        },
    }


def find_similar_requests(
    connection: Connection,
    *,
    query: str,
    city_name_or_code: str | None = None,
    sport_type: str | None = None,
) -> list[dict[str, Any]]:
    cleaned = _WHITESPACE_RE.sub(" ", (query or "").strip())
    if len(cleaned) < 2:
        return []
    tokens = [tok for tok in re.split(r"[\s·/（）()]+", cleaned) if len(tok) >= 2]
    search_terms = [cleaned, *tokens[:2]]
    like_clauses = [f"venue_name ILIKE :term_{idx}" for idx in range(len(search_terms))]
    params: dict[str, Any] = {f"term_{idx}": f"%{term}%" for idx, term in enumerate(search_terms)}
    filters = ["moderation_status = 'approved'", f"({' OR '.join(like_clauses)})"]

    if city_name_or_code and city_name_or_code.strip():
        city_val = city_name_or_code.strip()
        city_slug = _CITY_NAME_TO_CODE.get(city_val, city_val.lower())
        filters.append("(city_code = :city_slug OR city_name = :city_raw)")
        params["city_slug"] = city_slug
        params["city_raw"] = city_val

    if sport_type and sport_type.strip().lower() in _SPORT_BY_CODE:
        filters.append("sport_type = :sport_type")
        params["sport_type"] = sport_type.strip().lower()

    rows = [
        dict(row)
        for row in connection.execute(
            text(
                f"""
                SELECT id, city_code, city_name, sport_type, sport_name, venue_name,
                       status, moderation_status, merged_into_id, submitted_by_user_id,
                       latest_update, vote_count, is_seed, created_at, updated_at
                FROM zacks_ios.venue_requests
                WHERE {" AND ".join(filters)}
                ORDER BY vote_count DESC, updated_at DESC
                LIMIT 5
                """
            ),
            params,
        ).mappings()
    ]
    return [
        {
            "id": str(row["id"]),
            "cityName": str(row["city_name"]),
            "sportName": str(row["sport_name"]),
            "sportEmoji": _SPORT_BY_CODE.get(str(row["sport_type"]), ("其他运动", "🏟️"))[1],
            "venueName": str(row["venue_name"]),
            "status": str(row["status"]),
            "voteCount": int(row["vote_count"] or 0),
        }
        for row in rows
    ]


def get_venue_request_detail(
    connection: Connection,
    *,
    request_id: str,
    user_id: str | None,
    comments_mode: str = "disabled",
) -> dict[str, Any]:
    row = (
        connection.execute(
            text(
                """
                SELECT id, city_code, city_name, sport_type, sport_name, venue_name,
                       private_booking_notes, status, moderation_status, merged_into_id,
                       submitted_by_user_id, latest_update, timeline_json, vote_count,
                       is_seed, created_at, updated_at
                FROM zacks_ios.venue_requests
                WHERE id = :request_id
                """
            ),
            {"request_id": request_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="未找到该需求单")
    row_dict = dict(row)
    submitter = (
        str(row_dict["submitted_by_user_id"]) if row_dict.get("submitted_by_user_id") else None
    )
    is_mine = bool(user_id and submitter == user_id)
    if row_dict["moderation_status"] != "approved" and not is_mine:
        raise HTTPException(status_code=404, detail="该需求单暂未公开公示")
    if submitter and submitter in _blocked_user_ids(connection, user_id):
        raise HTTPException(status_code=404, detail="已屏蔽该用户提交的内容")

    rid = str(row_dict["id"])
    tag_counts_map, my_tags_map = _load_tag_counts_and_mine(connection, [rid], user_id)
    my_voted_ids = _load_my_voted_ids(connection, [rid], user_id)
    item = _serialize_request(
        row_dict,
        viewer_user_id=user_id,
        my_voted_ids=my_voted_ids,
        tag_counts=tag_counts_map.get(rid, {}),
        my_tags=my_tags_map.get(rid, []),
        include_timeline=True,
    )
    return {
        "request": item,
        "featureFlags": {
            "commentsMode": comments_mode,
            "commentsEnabled": comments_mode != "disabled",
        },
    }


def create_venue_request(
    connection: Connection,
    *,
    user_id: str,
    payload: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    require_active_user(connection, user_id=user_id)
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_req_submit:{user_id}"},
    )
    day_ago = now - timedelta(hours=24)
    recent_count = int(
        connection.execute(
            text(
                """
                SELECT count(*)
                FROM zacks_ios.venue_requests
                WHERE submitted_by_user_id = :user_id
                  AND created_at >= :since
                """
            ),
            {"user_id": user_id, "since": day_ago},
        ).scalar_one()
    )
    if recent_count >= MAX_DAILY_REQUESTS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail=f"24 小时内最多提交 {MAX_DAILY_REQUESTS_PER_USER} 条新场馆需求单，你仍可为已有需求单投票",
        )

    city_code, city_name = normalize_city(
        str(payload.get("cityName") or ""),
        str(payload.get("cityCode") or "") or None,
    )
    sport_type, sport_name = normalize_sport(str(payload.get("sportType") or ""))
    venue_name = _clean_text(
        payload.get("venueName"),
        max_len=MAX_VENUE_NAME_LENGTH,
        field_label="场馆名称",
        required=True,
    )
    assert venue_name is not None
    if len(venue_name) < 2:
        raise HTTPException(status_code=400, detail="场馆名称至少 2 个字符")
    private_notes = _clean_text(
        payload.get("privateBookingNotes"),
        max_len=MAX_PRIVATE_NOTE_LENGTH,
        field_label="订场补充说明",
        required=False,
    )

    norm_key = normalize_venue_key(city_code, sport_type, venue_name)
    # If an approved request with the exact same normalized key already exists, tell the caller clearly.
    existing = (
        connection.execute(
            text(
                """
                SELECT id, venue_name, vote_count
                FROM zacks_ios.venue_requests
                WHERE normalized_key = :norm_key
                  AND moderation_status = 'approved'
                LIMIT 1
                """
            ),
            {"norm_key": norm_key},
        )
        .mappings()
        .first()
    )
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"公示榜中已有「{existing['venue_name']}」，请直接前往 +1 投票加速排期",
        )

    request_id = f"req-{uuid.uuid4().hex[:12]}"
    shanghai_date = now.astimezone(SHANGHAI).strftime("%m/%d")
    initial_update = (
        "已提交待审核：管理员核实并标准化场馆名后将进入全站公示榜，你可随时在此查看进展。"
    )
    timeline = [{"date": shanghai_date, "text": "你提交了该场馆接入需求，已进入待审队列。"}]

    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.venue_requests(
                id, city_code, city_name, sport_type, sport_name,
                venue_name, normalized_key, private_booking_notes,
                status, moderation_status, submitted_by_user_id,
                latest_update, timeline_json, vote_count, is_seed,
                created_at, updated_at
            )
            VALUES (
                :id, :city_code, :city_name, :sport_type, :sport_name,
                :venue_name, :normalized_key, :private_notes,
                'collected', 'pending_review', :user_id,
                :latest_update, CAST(:timeline_json AS jsonb), 1, false,
                :now, :now
            )
            """
        ),
        {
            "id": request_id,
            "city_code": city_code,
            "city_name": city_name,
            "sport_type": sport_type,
            "sport_name": sport_name,
            "venue_name": venue_name,
            "normalized_key": norm_key,
            "private_notes": private_notes,
            "user_id": user_id,
            "latest_update": initial_update,
            "timeline_json": json.dumps(timeline, ensure_ascii=False),
            "now": now,
        },
    )
    # Auto-vote by the submitter so their support is immediately counted.
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.venue_request_votes(request_id, user_id, created_at)
            VALUES (:request_id, :user_id, :now)
            ON CONFLICT (request_id, user_id) DO NOTHING
            """
        ),
        {"request_id": request_id, "user_id": user_id, "now": now},
    )
    detail = get_venue_request_detail(connection, request_id=request_id, user_id=user_id)
    return {
        "request": detail["request"],
        "message": "需求单已提交！审核通过后将公开公示，你可随时在「我参与的」查看进展。",
    }


def _require_accessible_request(
    connection: Connection,
    *,
    request_id: str,
    user_id: str,
) -> dict[str, Any]:
    row = (
        connection.execute(
            text(
                """
                SELECT id, moderation_status, submitted_by_user_id, vote_count
                FROM zacks_ios.venue_requests
                WHERE id = :request_id
                """
            ),
            {"request_id": request_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="未找到该需求单")
    if row["moderation_status"] == "merged":
        raise HTTPException(status_code=409, detail="该需求单已合并至主需求单，请前往主需求单投票")
    is_mine = str(row["submitted_by_user_id"] or "") == user_id
    if row["moderation_status"] != "approved" and not is_mine:
        raise HTTPException(status_code=404, detail="该需求单暂未公开公示")
    return dict(row)


def toggle_request_vote(
    connection: Connection,
    *,
    request_id: str,
    user_id: str,
    now: datetime,
) -> dict[str, Any]:
    require_active_user(connection, user_id=user_id)
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_req_vote:{request_id}"},
    )
    _require_accessible_request(connection, request_id=request_id, user_id=user_id)

    deleted = connection.execute(
        text(
            """
            DELETE FROM zacks_ios.venue_request_votes
            WHERE request_id = :request_id AND user_id = :user_id
            """
        ),
        {"request_id": request_id, "user_id": user_id},
    ).rowcount
    if deleted and deleted > 0:
        my_voted = False
    else:
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.venue_request_votes(request_id, user_id, created_at)
                VALUES (:request_id, :user_id, :now)
                ON CONFLICT (request_id, user_id) DO NOTHING
                """
            ),
            {"request_id": request_id, "user_id": user_id, "now": now},
        )
        my_voted = True

    exact_count = int(
        connection.execute(
            text("SELECT count(*) FROM zacks_ios.venue_request_votes WHERE request_id = :rid"),
            {"rid": request_id},
        ).scalar_one()
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.venue_requests
            SET vote_count = :cnt, updated_at = :now
            WHERE id = :rid
            """
        ),
        {"cnt": exact_count, "now": now, "rid": request_id},
    )
    return {"requestId": request_id, "myVoted": my_voted, "voteCount": exact_count}


def toggle_request_tag(
    connection: Connection,
    *,
    request_id: str,
    user_id: str,
    tag_code: str,
    now: datetime,
) -> dict[str, Any]:
    require_active_user(connection, user_id=user_id)
    normalized_tag = (tag_code or "").strip().lower()
    if normalized_tag not in VALID_QUICK_TAG_CODES:
        raise HTTPException(status_code=400, detail="不支持的表态标签")
    _require_accessible_request(connection, request_id=request_id, user_id=user_id)

    deleted = connection.execute(
        text(
            """
            DELETE FROM zacks_ios.venue_request_tags
            WHERE request_id = :rid AND user_id = :uid AND tag_code = :tag
            """
        ),
        {"rid": request_id, "uid": user_id, "tag": normalized_tag},
    ).rowcount
    active = False
    if not deleted:
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.venue_request_tags(request_id, user_id, tag_code, created_at)
                VALUES (:rid, :uid, :tag, :now)
                ON CONFLICT (request_id, user_id, tag_code) DO NOTHING
                """
            ),
            {"rid": request_id, "uid": user_id, "tag": normalized_tag, "now": now},
        )
        active = True

    counts_map, my_tags_map = _load_tag_counts_and_mine(connection, [request_id], user_id)
    return {
        "requestId": request_id,
        "tagCode": normalized_tag,
        "active": active,
        "tagCounts": counts_map.get(request_id, {}),
        "myTags": sorted(my_tags_map.get(request_id, [])),
    }


def submit_private_note(
    connection: Connection,
    *,
    request_id: str,
    user_id: str,
    note_text: str,
    now: datetime,
) -> dict[str, Any]:
    require_active_user(connection, user_id=user_id)
    _require_accessible_request(connection, request_id=request_id, user_id=user_id)
    cleaned = _clean_text(
        note_text,
        max_len=MAX_PRIVATE_NOTE_LENGTH,
        field_label="补充信息",
        required=True,
    )
    assert cleaned is not None
    if len(cleaned) < 2:
        raise HTTPException(status_code=400, detail="请至少输入 2 个字符的补充信息")

    recent = int(
        connection.execute(
            text(
                """
                SELECT count(*)
                FROM zacks_ios.venue_request_notes
                WHERE user_id = :uid AND created_at >= :since
                """
            ),
            {"uid": user_id, "since": now - timedelta(hours=24)},
        ).scalar_one()
    )
    if recent >= MAX_DAILY_NOTES_PER_USER:
        raise HTTPException(status_code=429, detail="24 小时内最多提交 5 条私密补充线索")

    note_id = f"note-{uuid.uuid4().hex[:12]}"
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.venue_request_notes(id, request_id, user_id, note_text, created_at)
            VALUES (:id, :rid, :uid, :note_text, :now)
            """
        ),
        {"id": note_id, "rid": request_id, "uid": user_id, "note_text": cleaned, "now": now},
    )
    return {
        "id": note_id,
        "requestId": request_id,
        "saved": True,
        "message": "感谢补充！该线索仅开发者可见，不会公开展示。",
    }


def report_content(
    connection: Connection,
    *,
    target_type: str,
    target_id: str,
    reporter_user_id: str,
    reason: str,
    detail: str | None,
    now: datetime,
) -> dict[str, Any]:
    require_active_user(connection, user_id=reporter_user_id)
    norm_type = (target_type or "").strip().lower()
    if norm_type not in {"venue_request", "comment"}:
        raise HTTPException(status_code=400, detail="举报目标类型无效")
    norm_reason = (reason or "").strip().lower()
    if norm_reason not in VALID_REPORT_REASONS:
        raise HTTPException(status_code=400, detail="请选择有效的举报原因")
    clean_detail = _clean_text(
        detail,
        max_len=MAX_REPORT_DETAIL_LENGTH,
        field_label="举报说明",
        required=False,
    )
    report_id = f"rep-{uuid.uuid4().hex[:12]}"
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.content_reports(
                id, target_type, target_id, reporter_user_id, reason, detail, status, created_at
            )
            VALUES (:id, :tt, :tid, :uid, :reason, :detail, 'open', :now)
            """
        ),
        {
            "id": report_id,
            "tt": norm_type,
            "tid": target_id.strip(),
            "uid": reporter_user_id,
            "reason": norm_reason,
            "detail": clean_detail,
            "now": now,
        },
    )
    return {
        "id": report_id,
        "reported": True,
        "message": "举报已收到，我们将在 24 小时内核查处理。",
    }


def block_user(
    connection: Connection,
    *,
    blocker_user_id: str,
    blocked_user_id: str,
    now: datetime,
) -> dict[str, Any]:
    require_active_user(connection, user_id=blocker_user_id)
    target = (blocked_user_id or "").strip()
    if not target or target == blocker_user_id:
        raise HTTPException(status_code=400, detail="无法屏蔽该账号")
    exists = connection.execute(
        text("SELECT 1 FROM zacks_ios.users WHERE id = :uid"),
        {"uid": target},
    ).scalar_one_or_none()
    if exists is None:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.user_blocks(blocker_user_id, blocked_user_id, created_at)
            VALUES (:blocker, :blocked, :now)
            ON CONFLICT (blocker_user_id, blocked_user_id) DO NOTHING
            """
        ),
        {"blocker": blocker_user_id, "blocked": target, "now": now},
    )
    return {"blocked": True, "message": "已屏蔽该用户，其提交的内容已立即隐藏。"}


def admin_approve_request(
    connection: Connection,
    *,
    request_id: str,
    normalized_title: str | None = None,
    status: str | None = None,
    update_text: str | None = None,
    now: datetime,
) -> dict[str, Any]:
    row = (
        connection.execute(
            text(
                """
                SELECT id, city_code, sport_type, venue_name, status, timeline_json
                FROM zacks_ios.venue_requests
                WHERE id = :rid
                """
            ),
            {"rid": request_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ValueError(f"request not found: {request_id}")
    new_title = (normalized_title or str(row["venue_name"])).strip()
    new_status = (status or str(row["status"])).strip().lower()
    if new_status not in VALID_REQUEST_STATUSES:
        raise ValueError(f"invalid status: {new_status}")
    timeline = _parse_timeline(row["timeline_json"])
    date_label = now.astimezone(SHANGHAI).strftime("%m/%d")
    msg = (update_text or "已审核通过并进入全站公示榜，欢迎球友 +1 投票排期。").strip()
    timeline.insert(0, {"date": date_label, "text": msg})
    norm_key = normalize_venue_key(str(row["city_code"]), str(row["sport_type"]), new_title)
    connection.execute(
        text(
            """
            UPDATE zacks_ios.venue_requests
            SET venue_name = :title,
                normalized_key = :norm_key,
                status = :status,
                moderation_status = 'approved',
                latest_update = :msg,
                timeline_json = CAST(:timeline AS jsonb),
                updated_at = :now
            WHERE id = :rid
            """
        ),
        {
            "title": new_title,
            "norm_key": norm_key,
            "status": new_status,
            "msg": msg,
            "timeline": json.dumps(timeline[:20], ensure_ascii=False),
            "now": now,
            "rid": request_id,
        },
    )
    return {
        "id": request_id,
        "venueName": new_title,
        "status": new_status,
        "moderationStatus": "approved",
    }


def admin_update_request_status(
    connection: Connection,
    *,
    request_id: str,
    status: str,
    update_text: str,
    now: datetime,
) -> dict[str, Any]:
    new_status = status.strip().lower()
    if new_status not in VALID_REQUEST_STATUSES:
        raise ValueError(f"invalid status: {new_status}")
    row = (
        connection.execute(
            text("SELECT timeline_json FROM zacks_ios.venue_requests WHERE id = :rid"),
            {"rid": request_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ValueError(f"request not found: {request_id}")
    timeline = _parse_timeline(row["timeline_json"])
    date_label = now.astimezone(SHANGHAI).strftime("%m/%d")
    msg = update_text.strip()
    timeline.insert(0, {"date": date_label, "text": msg})
    connection.execute(
        text(
            """
            UPDATE zacks_ios.venue_requests
            SET status = :status,
                latest_update = :msg,
                timeline_json = CAST(:timeline AS jsonb),
                updated_at = :now
            WHERE id = :rid
            """
        ),
        {
            "status": new_status,
            "msg": msg,
            "timeline": json.dumps(timeline[:20], ensure_ascii=False),
            "now": now,
            "rid": request_id,
        },
    )
    return {"id": request_id, "status": new_status, "latestUpdate": msg}


def admin_merge_request(
    connection: Connection,
    *,
    source_request_id: str,
    target_request_id: str,
    now: datetime,
) -> dict[str, Any]:
    if source_request_id == target_request_id:
        raise ValueError("source and target must differ")
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.venue_request_votes(request_id, user_id, created_at)
            SELECT :target, user_id, created_at
            FROM zacks_ios.venue_request_votes
            WHERE request_id = :source
            ON CONFLICT (request_id, user_id) DO NOTHING
            """
        ),
        {"target": target_request_id, "source": source_request_id},
    )
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.venue_request_tags(request_id, user_id, tag_code, created_at)
            SELECT :target, user_id, tag_code, created_at
            FROM zacks_ios.venue_request_tags
            WHERE request_id = :source
            ON CONFLICT (request_id, user_id, tag_code) DO NOTHING
            """
        ),
        {"target": target_request_id, "source": source_request_id},
    )
    new_count = int(
        connection.execute(
            text("SELECT count(*) FROM zacks_ios.venue_request_votes WHERE request_id = :target"),
            {"target": target_request_id},
        ).scalar_one()
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.venue_requests
            SET vote_count = :cnt, updated_at = :now
            WHERE id = :target
            """
        ),
        {"cnt": new_count, "now": now, "target": target_request_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.venue_requests
            SET moderation_status = 'merged',
                merged_into_id = :target,
                latest_update = '已合并至同场馆主需求单，票数已自动累计。',
                updated_at = :now
            WHERE id = :source
            """
        ),
        {"target": target_request_id, "source": source_request_id, "now": now},
    )
    return {
        "sourceId": source_request_id,
        "targetId": target_request_id,
        "targetVoteCount": new_count,
    }
