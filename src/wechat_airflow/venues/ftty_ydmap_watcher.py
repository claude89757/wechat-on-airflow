"""福田区体育场馆（ftty.ydmap.cn）巡检：香蜜体育中心、黄木岗网球中心、莲花体育中心。

三个场馆与大沙河国际网球中心同属 YDMap 预订平台，由树莓派上的同一个
``dsh_ydmap`` Chromium 采集服务按 ``venue`` 读取。这里只负责场馆配置、
时间窗口、防并发随机抖动、场地过滤、发布观测和微信去重。

巡检规则是「仅在北京时间 10:00–22:00 巡检」，固定读今明两天。
22:00 至次日 10:00 窗口外不访问树莓派和站点，仅发布内部健康空观测以
保活并清空夜间残留空场。

三个 DAG 用 cron 错开 5 分钟（0/5/10，基准每馆 15 分钟）在独立资源池
``ydmap_ftty_browser`` 中串行运行（与树莓派 ``9226`` 端口 / ``FTTY_SCRAPE_LOCK``
物理隔离）。每次巡检前在 5 分钟独占时间槽内随机延迟 0–150 秒（扣除调度
延迟后总耗时仍严格小于 300 秒，硬保证三馆零并发碰撞），且由树莓派侧按
不连号洗牌轮换多账号并自动容灾切换。恢复调度或发布后明显晚于计划时间
启动的运行（补跑、重试）直接跳过以免拥堵。

宝安网球中心（``baoti_ydmap_watcher``）复用这里的巡检流程：一个场馆有多
个独立产品，每次运行只读当前两分钟窗口对应的那一个产品，并通过代理池访问。
"""

from __future__ import annotations

import datetime
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from airflow.sdk import Variable

from wechat_airflow.notifications.webapp import (
    flatten_court_slots,
    publish_venue_observation,
)
from wechat_airflow.notifications.wechat import send_wechat_text_to_chatrooms_best_effort
from wechat_airflow.venue_catalog import VENUE_CATALOG, Venue
from wechat_airflow.venues.dsh_ydmap_client import (
    CONFIG_VARIABLE,
    CourtAvailability,
    PiDeviceConfig,
    fetch_inspect_payload,
    parse_inspect_payload,
)
from wechat_airflow.venues.dsh_ydmap_watcher import (
    NotificationCourt,
    build_new_notifications,
    canonicalize_court_availability,
    filter_court_data_for_notification,
    print_court_data,
    print_with_timestamp,
)

LOOKAHEAD_DAYS = 2
BOOKING_OPEN_TIME = datetime.time(9, 0)
FTTY_INSPECTION_START = datetime.time(10, 0)
FTTY_INSPECTION_END = datetime.time(22, 0)
FTTY_MAX_JITTER_SECONDS = 150
FTTY_MAX_START_DELAY = datetime.timedelta(seconds=90)
MAX_CACHED_MESSAGES = 100
LOCAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
ROTATION_MINUTES = 2
# Natural runs start within seconds of their tick. Anything later is a catch-up
# or retry that would land close to a neighbouring venue's page load.
MAX_START_DELAY = datetime.timedelta(seconds=45)
_JITTER_RNG = random.SystemRandom()


@dataclass(frozen=True)
class YdmapProduct:
    """One product tab on a multi-product YDMap venue."""

    scraper_venue: str
    observation_scope: str


@dataclass(frozen=True)
class YdmapVenue:
    """One YDMap venue; names come from the venue catalog."""

    venue_id: str
    excluded_court_tokens: tuple[str, ...] = ()
    booking_open: datetime.time = BOOKING_OPEN_TIME
    booking_close: datetime.time | None = None
    products: tuple[YdmapProduct, ...] = ()
    proxy_provider: Callable[[], list[str]] | None = None
    max_start_delay: datetime.timedelta = MAX_START_DELAY
    rotation_minutes: int = ROTATION_MINUTES
    max_jitter_seconds: int = 0

    @property
    def _entry(self) -> Venue:
        return next(item for item in VENUE_CATALOG if item["id"] == self.venue_id)

    @property
    def name(self) -> str:
        return self._entry["name"]

    @property
    def dag_id(self) -> str:
        return self._entry["dagId"]

    @property
    def cache_key(self) -> str:
        # The catalog's wechatName is the WeChat dedupe Variable for this venue.
        return self._entry["wechatName"]


FttyVenue = YdmapVenue

XMTY = YdmapVenue(
    "xmty",
    booking_open=FTTY_INSPECTION_START,
    booking_close=FTTY_INSPECTION_END,
    max_start_delay=FTTY_MAX_START_DELAY,
    max_jitter_seconds=FTTY_MAX_JITTER_SECONDS,
)
# Training walls are practice walls, not bookable match courts.
HMG = YdmapVenue(
    "hmg",
    excluded_court_tokens=("训练墙",),
    booking_open=FTTY_INSPECTION_START,
    booking_close=FTTY_INSPECTION_END,
    max_start_delay=FTTY_MAX_START_DELAY,
    max_jitter_seconds=FTTY_MAX_JITTER_SECONDS,
)
LHTY = YdmapVenue(
    "lhty",
    booking_open=FTTY_INSPECTION_START,
    booking_close=FTTY_INSPECTION_END,
    max_start_delay=FTTY_MAX_START_DELAY,
    max_jitter_seconds=FTTY_MAX_JITTER_SECONDS,
)
FTTY_VENUES = (XMTY, HMG, LHTY)


def _local_now() -> datetime.datetime:
    return datetime.datetime.now(LOCAL_TIMEZONE)


def _load_device_config() -> PiDeviceConfig:
    return PiDeviceConfig.from_value(Variable.get(CONFIG_VARIABLE, deserialize_json=True))


def _as_str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]


def exclude_courts(venue: YdmapVenue, court_data: CourtAvailability) -> CourtAvailability:
    return {
        name: slots
        for name, slots in court_data.items()
        if not any(token in name for token in venue.excluded_court_tokens)
    }


def enqueue_wechat_message(venue: YdmapVenue, all_in_one_msg: str) -> object:
    chat_names = Variable.get("SZ_TENNIS_CHATROOMS", default="")
    return send_wechat_text_to_chatrooms_best_effort(
        str(chat_names).splitlines(),
        all_in_one_msg,
        source=venue.dag_id,
        booking_venue_id=venue.venue_id,
    )


def start_delay(dag_run: object, now: datetime.datetime) -> datetime.timedelta | None:
    """How late a scheduled run started; None for manual or unknown runs."""
    run_type = getattr(dag_run, "run_type", None)
    run_after = getattr(dag_run, "run_after", None)
    if str(getattr(run_type, "value", run_type)) != "scheduled":
        return None
    if not isinstance(run_after, datetime.datetime) or run_after.tzinfo is None:
        return None
    return now - run_after


def product_for(venue: YdmapVenue, slot: datetime.datetime) -> YdmapProduct | None:
    """The product a run reads: one per configured rotation window, cycling through all of them."""
    if not venue.products:
        return None
    index = int(slot.timestamp()) // (venue.rotation_minutes * 60) % len(venue.products)
    return venue.products[index]


def _current_dag_run() -> object:
    try:
        from airflow.sdk import get_current_context

        return get_current_context().get("dag_run")
    except Exception:
        return None


def _late_start() -> datetime.timedelta | None:
    return start_delay(_current_dag_run(), datetime.datetime.now(datetime.UTC))


def _run_slot() -> datetime.datetime | None:
    """The run's own tick, so a delayed start still reads the product of its slot."""
    run_after = getattr(_current_dag_run(), "run_after", None)
    if isinstance(run_after, datetime.datetime) and run_after.tzinfo is not None:
        return run_after
    return None


def _sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def _sample_jitter_seconds(upper_bound: int) -> int:
    if upper_bound <= 0:
        return 0
    return _JITTER_RNG.randint(0, upper_bound)


def _is_manual_run(dag_run: object) -> bool:
    run_type = getattr(dag_run, "run_type", None)
    return str(getattr(run_type, "value", run_type)) == "manual"


def inspection_window_open(venue: YdmapVenue, now: datetime.datetime) -> bool:
    local_time = now.astimezone(LOCAL_TIMEZONE).time()
    if local_time < venue.booking_open:
        return False
    if venue.booking_close is not None and local_time >= venue.booking_close:
        return False
    return True


def compute_jitter_seconds(
    venue: YdmapVenue,
    now: datetime.datetime,
    *,
    delay: datetime.timedelta | None,
    manual_run: bool = False,
) -> int:
    """Pick an in-slot random delay that never crosses the next 5-min venue slot or close time."""
    if manual_run or venue.max_jitter_seconds <= 0:
        return 0
    elapsed = max(0, int(delay.total_seconds())) if delay is not None else 0
    remaining_slot_budget = max(0, venue.max_jitter_seconds - elapsed)
    if venue.booking_close is not None:
        local = now.astimezone(LOCAL_TIMEZONE)
        close_dt = datetime.datetime.combine(
            local.date(), venue.booking_close, tzinfo=LOCAL_TIMEZONE
        )
        seconds_until_close = max(0, int((close_dt - local).total_seconds()))
        # Reserve enough time so we do not sleep right into the close boundary.
        remaining_slot_budget = min(remaining_slot_budget, max(0, seconds_until_close - 1))
    return _sample_jitter_seconds(remaining_slot_budget)


def _publish_idle_observation(venue: YdmapVenue, scope: str | None) -> None:
    opens = venue.booking_open.strftime("%H:%M")
    if venue.booking_close is not None:
        closes = venue.booking_close.strftime("%H:%M")
        print(f"{venue.name}仅在北京时间{opens}–{closes}巡检，本轮不查询场地")
    else:
        print(f"{venue.name}每天{opens}开放预定，{opens}前不巡检")
    if scope is not None:
        publish_venue_observation(
            venue.venue_id, venue.name, [], healthy=True, observation_scope=scope
        )
    else:
        publish_venue_observation(venue.venue_id, venue.name, [], healthy=True)


def _log_account_diagnostics(venue: YdmapVenue, payload: object) -> None:
    if not isinstance(payload, dict):
        return
    diagnostics = payload.get("diagnostics")
    if not isinstance(diagnostics, dict):
        return
    account_id = diagnostics.get("accountId")
    enabled = diagnostics.get("enabledAccountCount")
    healthy = diagnostics.get("healthyAccountCount")
    failover_count = diagnostics.get("failoverCount")
    degraded = diagnostics.get("degradedAccounts")
    if account_id is not None or enabled is not None:
        print(
            f"[FTTY_ACCOUNT] venue={venue.venue_id} account={account_id or 'none'} "
            f"failover={failover_count or 0} healthy={healthy}/{enabled}"
        )
    degraded_list = [str(item) for item in degraded] if isinstance(degraded, list) else []
    if degraded_list or (
        isinstance(healthy, int) and isinstance(enabled, int) and healthy < enabled
    ):
        print(
            f"[FTTY_ACCOUNT_DEGRADED] venue={venue.venue_id} account={account_id or 'none'} "
            f"healthy={healthy}/{enabled} degraded={','.join(degraded_list) or 'unknown'}"
        )


def run_check(venue: YdmapVenue) -> None:
    now = _local_now()
    product = product_for(venue, _run_slot() or now)
    # Each product replaces only its own scope; None keeps a single-product venue's default.
    scope = product.observation_scope if product else None
    scraper_venue = product.scraper_venue if product else venue.venue_id
    if not inspection_window_open(venue, now):
        _publish_idle_observation(venue, scope)
        return
    delay = _late_start()
    if delay is not None and delay > venue.max_start_delay:
        # Keep the previous observation; the next natural tick will refresh it.
        print(
            f"{venue.name}本轮晚于计划 {int(delay.total_seconds())} 秒启动（补跑或重试），跳过以免同站连抓"
        )
        return

    jitter = compute_jitter_seconds(
        venue,
        now,
        delay=delay,
        manual_run=_is_manual_run(_current_dag_run()),
    )
    if jitter > 0:
        print(f"{venue.name}槽内随机延迟 {jitter} 秒后开始巡检（防规律且不跨槽并发）")
        _sleep(jitter)
        now = _local_now()
        if not inspection_window_open(venue, now):
            _publish_idle_observation(venue, scope)
            return

    run_start_time = time.time()
    print_with_timestamp(f"start to check {venue.name} ({scraper_venue})...")
    webapp_slots: list[dict[str, str]] = []
    up_for_send_data_list: list[NotificationCourt] = []
    try:
        if venue.proxy_provider is not None:
            proxies = venue.proxy_provider()
            payload = fetch_inspect_payload(
                _load_device_config(),
                days=LOOKAHEAD_DAYS,
                venue=scraper_venue,
                proxies=proxies or None,
            )
        else:
            payload = fetch_inspect_payload(
                _load_device_config(), days=LOOKAHEAD_DAYS, venue=scraper_venue
            )
        _log_account_diagnostics(venue, payload)
        availability = parse_inspect_payload(payload)
        after_fetch = _local_now()
        if not inspection_window_open(venue, after_fetch):
            # A scrape already in flight crossed the closing boundary; discard it
            # and publish the intentional-idle empty observation instead.
            _publish_idle_observation(venue, scope)
            return
        for offset in range(LOOKAHEAD_DAYS):
            input_date = (after_fetch.date() + datetime.timedelta(days=offset)).isoformat()
            court_data = canonicalize_court_availability(
                exclude_courts(venue, availability.get(input_date, {}))
            )
            webapp_slots.extend(flatten_court_slots(input_date, court_data))
            print_court_data(input_date, court_data)
            up_for_send_data_list.extend(
                filter_court_data_for_notification(input_date, court_data, venue.name)
            )
        if scope is not None:
            publish_venue_observation(
                venue.venue_id,
                venue.name,
                webapp_slots,
                healthy=True,
                observation_scope=scope,
            )
        else:
            publish_venue_observation(venue.venue_id, venue.name, webapp_slots, healthy=True)
    except Exception as error:
        print(f"Error checking {venue.name}: {error}")
        if scope is not None:
            publish_venue_observation(
                venue.venue_id,
                venue.name,
                webapp_slots,
                healthy=False,
                error=type(error).__name__,
                observation_scope=scope,
            )
        else:
            publish_venue_observation(
                venue.venue_id,
                venue.name,
                webapp_slots,
                healthy=False,
                error=type(error).__name__,
            )
        print_with_timestamp(f"Total cost time: {time.time() - run_start_time:.2f}s")
        return

    if up_for_send_data_list:
        sended_msg_list = _as_str_list(
            Variable.get(venue.cache_key, deserialize_json=True, default=[])
        )
        up_for_send_msg_list = build_new_notifications(
            up_for_send_data_list, sended_msg_list, current_year=now.year
        )
        if up_for_send_msg_list:
            sended_msg_list.extend(up_for_send_msg_list)
            Variable.set(
                key=venue.cache_key,
                value=sended_msg_list[-MAX_CACHED_MESSAGES:],
                description=(
                    f"{venue.name}网球场场地通知 - 最后更新: {now.strftime('%Y-%m-%d %H:%M:%S')}"
                ),
                serialize_json=True,
            )
            enqueue_wechat_message(venue, "\n".join(up_for_send_msg_list))

    print_with_timestamp(f"Total cost time: {time.time() - run_start_time:.2f}s")


def run_check_xmty() -> None:
    run_check(XMTY)


def run_check_hmg() -> None:
    run_check(HMG)


def run_check_lhty() -> None:
    run_check(LHTY)
