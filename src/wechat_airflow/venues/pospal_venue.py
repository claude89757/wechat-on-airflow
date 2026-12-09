"""Shared PosPal / 银豹 tennis appointment adapter."""

from __future__ import annotations

import datetime
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict, cast

import requests
import urllib3
from airflow.sdk import Variable

from wechat_airflow.notifications.webapp import (
    flatten_court_slots,
    publish_venue_observation,
)
from wechat_airflow.notifications.wechat import send_wechat_text_to_chatrooms_best_effort
from wechat_airflow.venues.pospal_slots import directly_bookable_slots

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

POSPAL_API_URL = (
    "https://wxservice-stg48.pospal.cn/wxapi/AppointmentVenue/LoadValidClassRoomApptSettingV2"
)
PROXY_LIST_URL = (
    "https://raw.githubusercontent.com/claude89757/free_https_proxies/main/https_proxies.txt"
)
FSB_CHAIN_PROJECT_UID = "1768357901249380361"
FFT_QIANHAI_PROJECT_UID = "1756717886546691955"
SWJJ_PROJECT_UID = "1793192927642251816"
FSB_PROXY_CACHE_KEY = "FSB_PROXY_CACHE"
FFT_PROXY_CACHE_KEY = "FFT_PROXY_CACHE"
SWJJ_PROXY_CACHE_KEY = "SWJJ_PROXY_CACHE"
FFT_NOTIFICATION_BASELINE_KEY = "FFT_QIANHAI_NOTIFICATION_BASELINE"
SWJJ_NOTIFICATION_BASELINE_KEY = "SWJJ_NOTIFICATION_BASELINE"
LOOKAHEAD_DAYS = 3
MAX_CACHED_PROXIES = 10
MAX_PROXY_ATTEMPTS = 12
# Worst-case direct+proxy timeouts must finish under the 10-minute dagrun_timeout
# and leave margin for the 10-minute venue freshness SLO. Request timeout is 8s.
PROXY_REQUEST_TIMEOUT_SECONDS = 8
FRESHNESS_BUDGET_SECONDS = 480
INTER_DAY_SLEEP_SECONDS = 0.3
MAX_CACHED_MESSAGES = 100
EXCLUDED_COURT_TOKENS = ("小场", "匹克", "练习", "非标", "发球机")
COURT_NUMBER_PATTERN = re.compile(r"^\s*(\d+)\s*号")


def proxy_attempt_limit(lookahead_days: int) -> int:
    """Bound proxy tries so a full timeout sweep stays inside the freshness budget.

    Per day cost is one direct attempt plus N proxy attempts at
    ``PROXY_REQUEST_TIMEOUT_SECONDS`` each. For ``lookahead_days`` D:
    ``D * (8 + 8*N) <= FRESHNESS_BUDGET_SECONDS``.
    """
    if lookahead_days <= 0:
        return MAX_PROXY_ATTEMPTS
    max_for_budget = max(
        1,
        int(FRESHNESS_BUDGET_SECONDS / (PROXY_REQUEST_TIMEOUT_SECONDS * lookahead_days) - 1),
    )
    return min(MAX_PROXY_ATTEMPTS, max_for_budget)


class NotificationCourt(TypedDict):
    date: str
    court_name: str
    free_slot_list: list[list[str]]


CourtAvailability = dict[str, list[list[str]]]


class PosPalEmptyInventoryError(Exception):
    """Raised when an in-window query returns no classrooms at all.

    PosPal answers an unknown ``projectUid`` or a mismatched ``STOREID`` header
    with ``successed: true`` and an empty ``validClassRooms`` list. Treating
    that as a healthy empty result would hide a stale venue configuration
    forever, so venues that opt in fail the observation instead.
    """


@dataclass(frozen=True)
class PosPalVenue:
    venue_id: str
    venue_name: str
    store_id: str
    project_uid: str
    cache_key: str
    dag_id: str
    proxy_cache_key: str = FSB_PROXY_CACHE_KEY
    excluded_court_tokens: tuple[str, ...] = EXCLUDED_COURT_TOKENS
    allowed_court_numbers: frozenset[int] | None = None
    try_direct_first: bool = True
    verify_tls: bool = False
    include_user_id: bool = False
    extra_headers: tuple[tuple[str, str], ...] = ()
    notification_baseline_key: str | None = None
    lookahead_days: int = LOOKAHEAD_DAYS
    require_rooms_when_in_window: bool = False
    # The dedupe cache must be large enough to hold every message that one
    # lookahead sweep can produce. Evicting a still-free slot re-alerts it.
    max_cached_messages: int = MAX_CACHED_MESSAGES


FSB_SHENYUN = PosPalVenue(
    venue_id="fsb_shenyun",
    venue_name="泛思博特深云",
    store_id="6019572",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特深云网球场",
    dag_id="泛思博特深云网球场巡检",
)
FSB_SHEKOU = PosPalVenue(
    venue_id="fsb_shekou",
    venue_name="泛思博特蛇口",
    store_id="6019561",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特蛇口网球场",
    dag_id="泛思博特蛇口网球场巡检",
)
FSB_XINAN = PosPalVenue(
    venue_id="fsb_xinan",
    venue_name="泛思博特新安",
    store_id="6019579",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特新安网球场",
    dag_id="泛思博特新安网球场巡检",
)
FSB_ZHENGZHONG = PosPalVenue(
    venue_id="fsb_zhengzhong",
    venue_name="泛思博特正中",
    store_id="6019533",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特正中网球场",
    dag_id="泛思博特正中网球场巡检",
)
FSB_ATUOSHAN = PosPalVenue(
    venue_id="fsb_atuoshan",
    venue_name="泛思博特安托山",
    store_id="6019581",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特安托山网球场",
    dag_id="泛思博特安托山网球场巡检",
)
FSB_ZONGLVQUAN = PosPalVenue(
    venue_id="fsb_zonglvquan",
    venue_name="泛思博特棕榈泉",
    store_id="6003756",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特棕榈泉网球场",
    dag_id="泛思博特棕榈泉网球场巡检",
)
FSB_GUANHU = PosPalVenue(
    venue_id="fsb_guanhu",
    venue_name="泛思博特观湖",
    store_id="6019554",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特观湖网球场",
    dag_id="泛思博特观湖网球场巡检",
)
FSB_BANTIAN = PosPalVenue(
    venue_id="fsb_bantian",
    venue_name="泛思博特坂田",
    store_id="6019542",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特坂田网球场",
    dag_id="泛思博特坂田网球场巡检",
)
FSB_SHAHE = PosPalVenue(
    venue_id="fsb_shahe",
    venue_name="泛思博特沙河",
    store_id="6003754",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特沙河网球场",
    dag_id="泛思博特沙河网球场巡检",
)
FSB_BAOSHUI = PosPalVenue(
    venue_id="fsb_baoshui",
    venue_name="泛思博特保税",
    store_id="6019577",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特保税网球场",
    dag_id="泛思博特保税网球场巡检",
)
FSB_NANYOU = PosPalVenue(
    venue_id="fsb_nanyou",
    venue_name="泛思博特南油",
    store_id="6019557",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特南油网球场",
    dag_id="泛思博特南油网球场巡检",
)
FSB_XINQIAO = PosPalVenue(
    venue_id="fsb_xinqiao",
    venue_name="泛思博特新桥",
    store_id="6019571",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特新桥网球场",
    dag_id="泛思博特新桥网球场巡检",
)
FSB_YIFANGCHENG = PosPalVenue(
    venue_id="fsb_yifangcheng",
    venue_name="泛思博特壹方城",
    store_id="6019568",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特壹方城网球场",
    dag_id="泛思博特壹方城网球场巡检",
)
FSB_QILIN = PosPalVenue(
    venue_id="fsb_qilin",
    venue_name="泛思博特麒麟",
    store_id="6019569",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特麒麟网球场",
    dag_id="泛思博特麒麟网球场巡检",
)
FSB_MAOZHOUHE = PosPalVenue(
    venue_id="fsb_maozhouhe",
    venue_name="泛思博特茅洲河",
    store_id="6019555",
    project_uid=FSB_CHAIN_PROJECT_UID,
    cache_key="泛思博特茅洲河网球场",
    dag_id="泛思博特茅洲河网球场巡检",
)

FFT_QIANHAI = PosPalVenue(
    venue_id="fft_qianhai",
    venue_name="FFTENNIS前海国际网球中心",
    store_id="5934657",
    project_uid=FFT_QIANHAI_PROJECT_UID,
    cache_key="FFTENNIS前海国际网球中心",
    dag_id="FFTENNIS前海国际网球中心巡检",
    proxy_cache_key=FFT_PROXY_CACHE_KEY,
    excluded_court_tokens=EXCLUDED_COURT_TOKENS,
    allowed_court_numbers=frozenset(range(1, 7)),
    try_direct_first=True,
    verify_tls=True,
    include_user_id=True,
    extra_headers=(
        ("PSPLVISITORAUTO", "API"),
        ("APPTYPE", "1"),
        ("VERSIONINFO", "NC|2026.07.25"),
    ),
    notification_baseline_key=FFT_NOTIFICATION_BASELINE_KEY,
)

# 深湾竞界网匹中心 (Store 6149033). Court names carry the number as a suffix
# (e.g. "网球标准场1号"), so ``allowed_court_numbers`` cannot be used here;
# the singles court is dropped by the ``单打`` token instead. The store's
# booking window is today plus seven days, so it looks one week ahead.
SWJJ = PosPalVenue(
    venue_id="swjj",
    venue_name="深湾竞界",
    store_id="6149033",
    project_uid=SWJJ_PROJECT_UID,
    cache_key="深湾竞界网球场",
    dag_id="深湾竞界网球场巡检",
    proxy_cache_key=SWJJ_PROXY_CACHE_KEY,
    excluded_court_tokens=(*EXCLUDED_COURT_TOKENS, "单打"),
    try_direct_first=True,
    verify_tls=True,
    include_user_id=True,
    extra_headers=(
        ("PSPLVISITORAUTO", "API"),
        ("APPTYPE", "1"),
        ("VERSIONINFO", "NC|2026.10.28"),
    ),
    notification_baseline_key=SWJJ_NOTIFICATION_BASELINE_KEY,
    lookahead_days=7,
    require_rooms_when_in_window=True,
    # Seven days x seven courts x up to six evening cells per day exceeds the
    # shared 100-entry default; keep the whole sweep so nothing re-alerts.
    max_cached_messages=400,
)

CHAIN_VENUES: dict[str, PosPalVenue] = {
    venue.venue_id: venue
    for venue in (
        FSB_SHENYUN,
        FSB_SHEKOU,
        FSB_XINAN,
        FSB_ZHENGZHONG,
        FSB_ATUOSHAN,
        FSB_ZONGLVQUAN,
        FSB_GUANHU,
        FSB_BANTIAN,
        FSB_SHAHE,
        FSB_BAOSHUI,
        FSB_NANYOU,
        FSB_XINQIAO,
        FSB_YIFANGCHENG,
        FSB_QILIN,
        FSB_MAOZHOUHE,
    )
}


def print_with_timestamp(*args: object) -> None:
    timestamp = time.strftime("[%Y-%m-%d %H:%M:%S]", time.localtime())
    print(timestamp, *args)


def _as_mapping(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


def _as_str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]


def is_standard_tennis_court(
    court_name: str,
    excluded_court_tokens: tuple[str, ...] = EXCLUDED_COURT_TOKENS,
    allowed_court_numbers: frozenset[int] | None = None,
) -> bool:
    normalized = court_name.strip()
    if not normalized or any(token in normalized for token in excluded_court_tokens):
        return False
    if allowed_court_numbers is None:
        return True
    match = COURT_NUMBER_PATTERN.match(normalized)
    return match is not None and int(match.group(1)) in allowed_court_numbers


def normalize_time(time_str: str) -> str:
    if not time_str:
        return time_str
    parts = time_str.split(":")
    if len(parts) == 2:
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    return time_str


def merge_time_ranges(data: list[list[str]]) -> list[list[str]]:
    if not data:
        return data

    def time_to_minutes(time_str: str) -> int:
        return int(time_str[:2]) * 60 + int(time_str[3:])

    data_in_minutes = sorted((time_to_minutes(start), time_to_minutes(end)) for start, end in data)
    merged: list[tuple[int, int]] = []
    start, end = data_in_minutes[0]
    for next_start, next_end in data_in_minutes[1:]:
        if next_start <= end:
            end = max(end, next_end)
        else:
            merged.append((start, end))
            start, end = next_start, next_end
    merged.append((start, end))
    return [
        [f"{item[0] // 60:02d}:{item[0] % 60:02d}", f"{item[1] // 60:02d}:{item[1] % 60:02d}"]
        for item in merged
    ]


def parse_slot_time(begin_datetime: str, end_datetime: str) -> list[str]:
    begin_dt = datetime.datetime.strptime(begin_datetime, "%Y-%m-%d %H:%M:%S")
    end_dt = datetime.datetime.strptime(end_datetime, "%Y-%m-%d %H:%M:%S") + datetime.timedelta(
        minutes=1
    )
    start_time = begin_dt.strftime("%H:%M")
    end_time = "24:00" if end_dt.date() > begin_dt.date() else end_dt.strftime("%H:%M")
    return [normalize_time(start_time), normalize_time(end_time)]


def parse_availability(
    json_data: object,
    excluded_court_tokens: tuple[str, ...] = EXCLUDED_COURT_TOKENS,
    allowed_court_numbers: frozenset[int] | None = None,
) -> CourtAvailability:
    court_availability: dict[str, list[list[str]]] = {}

    for slot in directly_bookable_slots(json_data):
        # PosPal pads some classroom names with trailing tabs; the tab must not
        # become part of the court key or the WeChat message.
        court_name = str(slot.get("classRoomName") or "未知场地").strip()
        if not is_standard_tennis_court(court_name, excluded_court_tokens, allowed_court_numbers):
            print(f"skip non-standard court: {court_name}")
            continue
        begin_datetime = slot.get("beginDatetime")
        end_datetime = slot.get("endDatetime")
        if not isinstance(begin_datetime, str) or not isinstance(end_datetime, str):
            continue
        try:
            slot_time = parse_slot_time(begin_datetime, end_datetime)
        except Exception as error:
            print(f"解析时段失败: {court_name} {begin_datetime}-{end_datetime}, 错误: {error}")
            continue
        court_availability.setdefault(court_name, []).append(slot_time)

    return {
        court_name: merge_time_ranges(ranges) for court_name, ranges in court_availability.items()
    }


def parse_end_time_for_duration(end_time: str) -> datetime.datetime:
    if end_time == "24:00":
        return datetime.datetime.strptime("23:59", "%H:%M") + datetime.timedelta(minutes=1)
    return datetime.datetime.strptime(end_time, "%H:%M")


def parse_end_time_for_overlap(end_time: str) -> datetime.datetime:
    if end_time == "24:00":
        return datetime.datetime.strptime("22:00", "%H:%M")
    return datetime.datetime.strptime(end_time, "%H:%M")


def filter_court_data_for_notification(
    venue: PosPalVenue, input_date: str, court_data: CourtAvailability
) -> list[NotificationCourt]:
    up_for_send_data_list: list[NotificationCourt] = []
    inform_date = datetime.datetime.strptime(input_date, "%Y-%m-%d").strftime("%m-%d")
    check_date = datetime.datetime.strptime(input_date, "%Y-%m-%d")
    is_weekend = check_date.weekday() >= 5
    if is_weekend:
        target_start = datetime.datetime.strptime("16:00", "%H:%M")
        target_end = datetime.datetime.strptime("22:00", "%H:%M")
    else:
        target_start = datetime.datetime.strptime("18:00", "%H:%M")
        target_end = datetime.datetime.strptime("22:00", "%H:%M")

    for court_name, free_slots in court_data.items():
        if not free_slots or not is_standard_tennis_court(
            court_name,
            venue.excluded_court_tokens,
            venue.allowed_court_numbers,
        ):
            continue
        filtered_slots: list[list[str]] = []
        for slot in free_slots:
            start_time = datetime.datetime.strptime(slot[0], "%H:%M")
            duration_minutes = (
                parse_end_time_for_duration(slot[1]) - start_time
            ).total_seconds() / 60
            if duration_minutes < 60:
                print(f"slot: {slot}, duration_minutes: {duration_minutes}, skip")
                continue
            end_time_for_overlap = parse_end_time_for_overlap(slot[1])
            if max(start_time, target_start) < min(end_time_for_overlap, target_end):
                filtered_slots.append(slot)
        if filtered_slots:
            up_for_send_data_list.append(
                {
                    "date": inform_date,
                    "court_name": f"{venue.venue_name}{court_name}",
                    "free_slot_list": filtered_slots,
                }
            )
    return up_for_send_data_list


def build_new_notifications(
    up_for_send_data_list: list[NotificationCourt],
    sended_msg_list: list[str],
    current_year: int | None = None,
) -> list[str]:
    if current_year is None:
        current_year = datetime.datetime.now().year
    up_for_send_msg_list: list[str] = []
    for data in up_for_send_data_list:
        date_obj = datetime.datetime.strptime(f"{current_year}-{data['date']}", "%Y-%m-%d")
        weekday_str = ["一", "二", "三", "四", "五", "六", "日"][date_obj.weekday()]
        for free_slot in data["free_slot_list"]:
            notification = (
                f"【{data['court_name']}】星期{weekday_str}({data['date']})空场: "
                f"{free_slot[0]}-{free_slot[1]}"
            )
            if notification not in sended_msg_list:
                up_for_send_msg_list.append(notification)
    return up_for_send_msg_list


def update_proxy_cache(proxy_cache_key: str, proxy: str, success: bool) -> list[str]:
    try:
        cached_proxies = _as_str_list(
            Variable.get(proxy_cache_key, deserialize_json=True, default=[])
        )
    except Exception:
        cached_proxies = []

    changed = False
    if success:
        if proxy not in cached_proxies:
            cached_proxies.insert(0, proxy)
            cached_proxies = cached_proxies[:MAX_CACHED_PROXIES]
            changed = True
            print(f"添加成功代理到缓存: {proxy}")
    elif proxy in cached_proxies:
        cached_proxies.remove(proxy)
        changed = True
        print(f"从缓存中移除失败代理: {proxy}")

    if changed:
        Variable.set(proxy_cache_key, cached_proxies, serialize_json=True)
    return cached_proxies


def _request_availability(
    venue: PosPalVenue,
    date: str,
    proxy: str | None,
) -> requests.Response | None:
    headers = {
        "STOREID": venue.store_id,
        "Content-Type": "application/json",
        **dict(venue.extra_headers),
    }
    payload: dict[str, object] = {
        "dateTime": date,
        "projectUid": venue.project_uid,
    }
    if venue.include_user_id:
        payload["userId"] = int(venue.store_id)

    target_name = proxy or "direct"
    try:
        if proxy is None:
            candidate = requests.post(
                POSPAL_API_URL,
                headers=headers,
                json=payload,
                verify=venue.verify_tls,
                timeout=PROXY_REQUEST_TIMEOUT_SECONDS,
            )
        else:
            candidate = requests.post(
                POSPAL_API_URL,
                headers=headers,
                json=payload,
                proxies={"https": proxy},
                verify=venue.verify_tls,
                timeout=PROXY_REQUEST_TIMEOUT_SECONDS,
            )
        if candidate.status_code != 200:
            print(f"请求失败: {target_name}, HTTP状态码: {candidate.status_code}")
            if proxy is not None:
                update_proxy_cache(venue.proxy_cache_key, proxy, False)
            return None
        json_data = cast(object, candidate.json())
        payload_data = _as_mapping(json_data)
        if payload_data.get("successed") is not True or payload_data.get("status") != "success":
            print(f"请求失败: {target_name}, API返回错误: {payload_data.get('status')}")
            if proxy is not None:
                update_proxy_cache(venue.proxy_cache_key, proxy, False)
            return None
        result_data = _as_mapping(payload_data.get("result"))
        slots = result_data.get("slots")
        rooms = result_data.get("validClassRooms")
        print(
            f"{venue.venue_name} API返回成功 via {target_name}: "
            f"slots={len(slots) if isinstance(slots, list) else 0}, "
            f"rooms={len(rooms) if isinstance(rooms, list) else 0}"
        )
        if venue.require_rooms_when_in_window and not (isinstance(rooms, list) and len(rooms) > 0):
            raise PosPalEmptyInventoryError(
                f"{venue.venue_name} {date} 返回空的 validClassRooms，门店或项目配置可能已失效"
            )
        return candidate
    except PosPalEmptyInventoryError:
        raise
    except Exception as error:
        print(f"请求异常: {target_name}, 错误: {error}")
        if proxy is not None:
            update_proxy_cache(venue.proxy_cache_key, proxy, False)
        return None


def get_tennis_court_availability(
    venue: PosPalVenue,
    date: str,
    proxy_list: list[str] | None = None,
    *,
    proxy_loader: Callable[[], list[str]] | None = None,
) -> CourtAvailability:
    if venue.try_direct_first:
        direct_response = _request_availability(venue, date, None)
        if direct_response is not None:
            return parse_availability(
                cast(object, direct_response.json()),
                venue.excluded_court_tokens,
                venue.allowed_court_numbers,
            )

    if proxy_list is not None:
        resolved_proxies = proxy_list
    elif proxy_loader is not None:
        resolved_proxies = proxy_loader()
    else:
        resolved_proxies = load_proxy_list()
    try:
        cached_proxies = _as_str_list(
            Variable.get(venue.proxy_cache_key, deserialize_json=True, default=[])
        )
    except Exception:
        cached_proxies = []

    remaining_proxies = [proxy for proxy in resolved_proxies if proxy not in cached_proxies]
    random.shuffle(remaining_proxies)
    attempt_limit = proxy_attempt_limit(venue.lookahead_days)
    all_proxies_to_try = (cached_proxies + remaining_proxies)[:attempt_limit]
    print(
        f"总共尝试代理数量: {len(all_proxies_to_try)} "
        f"(缓存: {min(len(cached_proxies), len(all_proxies_to_try))}, "
        f"其他: {max(0, len(all_proxies_to_try) - len(cached_proxies))}, "
        f"上限: {attempt_limit})"
    )

    for index, proxy in enumerate(all_proxies_to_try):
        print(f"尝试第 {index + 1} 个代理: {proxy}")
        candidate = _request_availability(venue, date, proxy)
        if candidate is None:
            continue
        update_proxy_cache(venue.proxy_cache_key, proxy, True)
        return parse_availability(
            cast(object, candidate.json()),
            venue.excluded_court_tokens,
            venue.allowed_court_numbers,
        )
    raise Exception("all proxies failed")


def load_proxy_list() -> list[str]:
    try:
        response = requests.get(PROXY_LIST_URL, timeout=10, verify=False)
        proxy_list = [line.strip() for line in response.text.strip().split("\n") if line.strip()]
        random.shuffle(proxy_list)
        print(f"Loaded {len(proxy_list)} proxies from {PROXY_LIST_URL}")
        return proxy_list
    except Exception as error:
        print(f"获取代理列表失败: {error}")
        return []


def print_court_data(input_date: str, court_data: CourtAvailability) -> None:
    print_with_timestamp(f"=== {input_date} 可预订场地详细信息 ===")
    if court_data:
        for court_name, free_slots in court_data.items():
            print_with_timestamp(f"【{court_name}】:")
            if free_slots:
                for slot in free_slots:
                    duration_minutes = (
                        parse_end_time_for_duration(slot[1])
                        - datetime.datetime.strptime(slot[0], "%H:%M")
                    ).total_seconds() / 60
                    print_with_timestamp(
                        f"  - {slot[0]}-{slot[1]} (时长: {int(duration_minutes)}分钟)"
                    )
            else:
                print_with_timestamp("  - 无可预订时间段")
    else:
        print_with_timestamp("无可预订场地数据")
    print_with_timestamp("=" * 50)


def enqueue_wechat_message(venue: PosPalVenue, all_in_one_msg: str) -> object:
    chat_names = Variable.get("SZ_TENNIS_CHATROOMS", default="")
    chat_names_list = str(chat_names).splitlines()
    print(f"chat_names_list: {chat_names_list}")
    return send_wechat_text_to_chatrooms_best_effort(
        chat_names_list,
        all_in_one_msg,
        source=venue.dag_id,
        booking_venue_id=venue.venue_id,
    )


def run_check(venue: PosPalVenue) -> None:
    if datetime.time(0, 0) <= datetime.datetime.now().time() < datetime.time(8, 0):
        print("每天0点-8点不巡检")
        publish_venue_observation(venue.venue_id, venue.venue_name, [], healthy=True)
        return

    run_start_time = time.time()
    print_with_timestamp(f"start to check {venue.venue_name}网球场...")
    # Direct-first venues load the proxy list lazily once on first fallback so a
    # multi-day sweep cannot re-download the list (and its 10s timeout) per day.
    loaded_proxies: list[str] | None = None if venue.try_direct_first else load_proxy_list()

    def proxy_loader() -> list[str]:
        nonlocal loaded_proxies
        if loaded_proxies is None:
            loaded_proxies = load_proxy_list()
        return loaded_proxies

    up_for_send_data_list: list[NotificationCourt] = []
    webapp_slots: list[dict[str, str]] = []
    webapp_errors: list[str] = []
    empty_inventory_dates: list[str] = []
    for index in range(venue.lookahead_days):
        input_date = (datetime.datetime.now() + datetime.timedelta(days=index)).strftime("%Y-%m-%d")
        print(f"checking {input_date}...")
        try:
            court_data = get_tennis_court_availability(
                venue,
                input_date,
                loaded_proxies,
                proxy_loader=proxy_loader if venue.try_direct_first else None,
            )
            webapp_slots.extend(flatten_court_slots(input_date, court_data))
            print_court_data(input_date, court_data)
            time.sleep(INTER_DAY_SLEEP_SECONDS)
            up_for_send_data_list.extend(
                filter_court_data_for_notification(venue, input_date, court_data)
            )
        except PosPalEmptyInventoryError as error:
            # The venue publishes only the next few days, so a date beyond that
            # horizon legitimately returns no rooms. Only an entire empty window
            # proves the store/project configuration is stale.
            print(f"Empty inventory for {input_date}: {error}")
            empty_inventory_dates.append(input_date)
        except Exception as error:
            print(f"Error checking date {input_date}: {error}")
            webapp_errors.append(str(error))

    if (
        venue.require_rooms_when_in_window
        and not webapp_errors
        and len(empty_inventory_dates) == venue.lookahead_days
    ):
        stale = (
            f"{venue.venue_name} 未来 {venue.lookahead_days} 天均返回空 validClassRooms，"
            "门店或项目配置可能已失效"
        )
        print(stale)
        webapp_errors.append(stale)

    observation_result = publish_venue_observation(
        venue.venue_id,
        venue.venue_name,
        webapp_slots,
        healthy=not webapp_errors,
        error="; ".join(webapp_errors) or None,
    )

    baseline_initialized = True
    if venue.notification_baseline_key:
        baseline_state = _as_mapping(
            Variable.get(
                venue.notification_baseline_key,
                deserialize_json=True,
                default={},
            )
        )
        baseline_initialized = baseline_state.get("initialized") is True

    if up_for_send_data_list:
        sended_msg_list = _as_str_list(
            Variable.get(venue.cache_key, deserialize_json=True, default=[])
        )
        up_for_send_msg_list = build_new_notifications(up_for_send_data_list, sended_msg_list)
        if up_for_send_msg_list:
            sended_msg_list.extend(up_for_send_msg_list)
            Variable.set(
                key=venue.cache_key,
                value=sended_msg_list[-venue.max_cached_messages :],
                description=(
                    f"{venue.venue_name}网球场场地通知 - 最后更新: "
                    f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                ),
                serialize_json=True,
            )
            if baseline_initialized:
                enqueue_wechat_message(venue, "\n".join(up_for_send_msg_list))
            else:
                print_with_timestamp(
                    f"{venue.venue_name} first successful observation initialized "
                    f"{len(up_for_send_msg_list)} notification baselines without delivery"
                )

    if (
        venue.notification_baseline_key
        and not baseline_initialized
        and not webapp_errors
        and observation_result.get("success") is True
    ):
        Variable.set(
            key=venue.notification_baseline_key,
            value={
                "initialized": True,
                "initialized_at": datetime.datetime.now().isoformat(),
            },
            description=f"{venue.venue_name} notification warm-start marker",
            serialize_json=True,
        )

    print_with_timestamp(f"Total cost time: {time.time() - run_start_time:.2f}s")
