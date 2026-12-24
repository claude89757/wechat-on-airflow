"""Pure domain models, tier policies, booking channels, and Lulu state for iOS."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Final

from wechat_airflow.host_core.domain import SHANGHAI
from wechat_airflow.notifications.booking_links import program_for_venue

FREE_MAX_SUBSCRIPTIONS: Final = 2
PRO_MAX_SUBSCRIPTIONS: Final = 20
FREE_DAILY_PUSH_LIMIT: Final = 10
PRO_DAILY_PUSH_LIMIT: Final = 200
FREE_SUBSCRIPTION_TERMS: Final[tuple[str, ...]] = ("7d", "14d")
PRO_SUBSCRIPTION_TERMS: Final[tuple[str, ...]] = ("7d", "14d", "pro_ongoing")

IOS_SUBSCRIPTION_GROUP: Final = "Zacks Pro"
IOS_PRODUCT_MONTHLY: Final = "com.zacks.tennisalerts.pro.monthly"
IOS_PRODUCT_QUARTERLY: Final = "com.zacks.tennisalerts.pro.quarterly"
IOS_PRODUCT_YEARLY: Final = "com.zacks.tennisalerts.pro.yearly"

LULU_LABELS: Final[dict[str, str]] = {
    "welcoming": "噜噜在欢迎你",
    "idle": "噜噜等待你创建订阅",
    "watching": "噜噜正在帮你盯场",
    "happy": "噜噜今天已送达提醒",
    "celebrating": "噜噜发现了新空场",
    "concerned": "噜噜发现巡检异常",
}

_MINI_PROGRAM_PREFIX: Final = "#小程序://"
_ZH_WEEKDAYS: Final[tuple[str, ...]] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def format_booking_date_with_weekday(value: date | str) -> str:
    """Format a booking date as 'MM-DD 周X' (e.g. '12-13 周日') for intuitive display."""
    parsed: date | None = None
    if isinstance(value, date) and not isinstance(value, datetime):
        parsed = value
    elif isinstance(value, datetime):
        parsed = value.date()
    else:
        raw = str(value).strip()
        try:
            parsed = date.fromisoformat(raw[:10])
        except ValueError:
            return raw[5:] if len(raw) == 10 else raw
    weekday = _ZH_WEEKDAYS[parsed.weekday()]
    return f"{parsed.month:02d}-{parsed.day:02d} {weekday}"


@dataclass(frozen=True)
class BookingChannel:
    program_id: str | None
    mini_program_name: str | None
    mini_program_link: str | None
    copy_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "programId": self.program_id,
            "miniProgramName": self.mini_program_name,
            "miniProgramLink": self.mini_program_link,
            "copyHint": self.copy_hint,
        }


@dataclass(frozen=True)
class InspectionWindow:
    is_off_hours: bool
    timezone: str
    local_time_label: str
    title: str
    message: str
    next_resume_label: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "isOffHours": self.is_off_hours,
            "timezone": self.timezone,
            "localTimeLabel": self.local_time_label,
            "title": self.title,
            "message": self.message,
            "nextResumeLabel": self.next_resume_label,
        }


@dataclass(frozen=True)
class LuluStatus:
    state: str
    label: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "label": self.label,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SubscriptionProductSpec:
    product_id: str
    billing_period: str
    display_name: str
    reference_price_cny: int
    trial_days: int
    recommended: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "productId": self.product_id,
            "billingPeriod": self.billing_period,
            "displayName": self.display_name,
            "referencePriceCny": self.reference_price_cny,
            "trialDays": self.trial_days,
            "recommended": self.recommended,
        }


IOS_SUBSCRIPTION_PRODUCTS: Final[tuple[SubscriptionProductSpec, ...]] = (
    SubscriptionProductSpec(
        product_id=IOS_PRODUCT_MONTHLY,
        billing_period="monthly",
        display_name="月度 Pro",
        reference_price_cny=15,
        trial_days=7,
    ),
    SubscriptionProductSpec(
        product_id=IOS_PRODUCT_QUARTERLY,
        billing_period="quarterly",
        display_name="季度 Pro",
        reference_price_cny=38,
        trial_days=7,
    ),
    SubscriptionProductSpec(
        product_id=IOS_PRODUCT_YEARLY,
        billing_period="yearly",
        display_name="年度 Pro",
        reference_price_cny=108,
        trial_days=7,
        recommended=True,
    ),
)


def parse_mini_program_name(link: str | None) -> str | None:
    if not link:
        return None
    stripped = link.strip()
    if not stripped.startswith(_MINI_PROGRAM_PREFIX):
        return None
    remainder = stripped[len(_MINI_PROGRAM_PREFIX) :]
    name = remainder.split("/", 1)[0].strip()
    return name or None


_WEB_BOOKING_CHANNEL_NAMES: Final[dict[str, str]] = {
    "xmty": "福田文体通",
    "hmg": "福田文体通",
    "lhty": "福田文体通",
    "baoti": "宝安文体通",
}


def booking_channel_for_venue(venue_id: str) -> BookingChannel:
    program = program_for_venue(venue_id)
    if program is None:
        return BookingChannel(
            program_id=None,
            mini_program_name=None,
            mini_program_link=None,
            copy_hint="请在微信搜索该场馆官方小程序进行预订。",
        )
    parsed_mini = parse_mini_program_name(program.link)
    if parsed_mini:
        return BookingChannel(
            program_id=program.program_id,
            mini_program_name=parsed_mini,
            mini_program_link=program.link,
            copy_hint=f"复制口令后，打开微信粘贴发送给自己或任意聊天，点击即可进入「{parsed_mini}」订场。",
        )
    web_name = _WEB_BOOKING_CHANNEL_NAMES.get(program.program_id, program.program_id)
    return BookingChannel(
        program_id=program.program_id,
        mini_program_name=web_name,
        mini_program_link=program.link,
        copy_hint=f"复制链接后在微信打开，即可直达「{web_name}」官方订场页面。",
    )


def resolve_inspection_window(now: datetime) -> InspectionWindow:
    local = now.astimezone(SHANGHAI)
    local_time_label = local.strftime("%H:%M")
    hour = local.hour
    if hour < 8:
        return InspectionWindow(
            is_off_hours=True,
            timezone="Asia/Shanghai",
            local_time_label=local_time_label,
            title="深圳场馆夜间休馆时段",
            message="当前为深圳凌晨休馆时段（00:00–08:00），大部分场馆暂无可订空场，将于今日 08:00 自动恢复密集巡检。",
            next_resume_label="今日 08:00",
        )
    if hour >= 22:
        return InspectionWindow(
            is_off_hours=False,
            timezone="Asia/Shanghai",
            local_time_label=local_time_label,
            title="晚间部分场馆休馆",
            message="深圳湾、大湾区在 21:00–08:00 停止巡检，福田三馆在 22:00–10:00 停止巡检，其余场馆仍按计划监测实时空位。",
            next_resume_label="明日 08:00",
        )
    if hour >= 21:
        return InspectionWindow(
            is_off_hours=False,
            timezone="Asia/Shanghai",
            local_time_label=local_time_label,
            title="晚间部分场馆休馆",
            message="深圳湾、大湾区网球场在 21:00–08:00 停止巡检，其余场馆仍按计划监测实时空位。",
            next_resume_label="明日 08:00",
        )
    return InspectionWindow(
        is_off_hours=False,
        timezone="Asia/Shanghai",
        local_time_label=local_time_label,
        title="实时巡检运行中",
        message="所有活跃深圳网球场馆正在按分钟级频率自动巡检空位。",
        next_resume_label=None,
    )


def resolve_lulu_status(
    *,
    service_online: bool,
    healthy_venues: int,
    total_venues: int,
    authenticated: bool,
    subscription_count: int,
    pushes_today: int,
    available_slot_count: int,
    is_off_hours: bool,
) -> LuluStatus:
    degraded = total_venues > 0 and healthy_venues < total_venues
    if not service_online or degraded:
        state = "concerned"
        detail = f"{healthy_venues}/{total_venues} 家场馆巡检正常，正在自动重试异常场馆。"
    elif available_slot_count > 0 and not authenticated:
        state = "celebrating"
        detail = (
            f"当前发现 {available_slot_count} 个可订空位，登录 Apple 账号即可开启实时推送提醒。"
        )
    elif not authenticated:
        state = "welcoming"
        detail = (
            "深圳场馆夜间休馆中，可先浏览场馆并登录准备明日盯场。"
            if is_off_hours
            else "浏览全部深圳场馆实时空位，登录 Apple 账号即可订阅空场推送。"
        )
    elif subscription_count == 0:
        state = "idle"
        detail = "创建第一条场馆订阅规则，有空场第一时间推送到你的 iPhone。"
    elif available_slot_count > 0:
        state = "celebrating"
        detail = f"发现 {available_slot_count} 个实时空位，点击场馆查看各时段空场。"
    elif pushes_today > 0:
        state = "happy"
        detail = f"今天已为你送达 {pushes_today} 次空场推送，继续盯场中。"
    else:
        state = "watching"
        detail = f"正在按你设置的 {subscription_count} 条规则持续盯场。"
    return LuluStatus(state=state, label=LULU_LABELS[state], detail=detail)


def tier_policy_payload() -> dict[str, Any]:
    return {
        "free": {
            "maxSubscriptions": FREE_MAX_SUBSCRIPTIONS,
            "dailyPushLimit": FREE_DAILY_PUSH_LIMIT,
            "terms": list(FREE_SUBSCRIPTION_TERMS),
            "timeSensitiveEnabled": False,
            "widgetsEnabled": False,
        },
        "pro": {
            "maxSubscriptions": PRO_MAX_SUBSCRIPTIONS,
            "dailyPushLimit": PRO_DAILY_PUSH_LIMIT,
            "terms": list(PRO_SUBSCRIPTION_TERMS),
            "timeSensitiveEnabled": True,
            "widgetsEnabled": True,
        },
    }


def subscription_products_payload() -> dict[str, Any]:
    return {
        "subscriptionGroup": IOS_SUBSCRIPTION_GROUP,
        "products": [item.to_dict() for item in IOS_SUBSCRIPTION_PRODUCTS],
    }
