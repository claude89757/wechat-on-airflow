#!/usr/bin/env python3
"""Local Chromium scrape service for the Dashah, Futian (ftty) and Bao'an YDMap tennis venues."""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import ipaddress
import json
import os
import random
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service

DSH_BOOKING_URL = "https://wxsports.ydmap.cn/booking/schedule/100220?salesItemId=100000"
# Futian sports venues: each URL opens its own tennis product natively.
FTTY_BOOKING_URLS = {
    "xmty": "https://ftty.ydmap.cn/booking/schedule/101332?salesItemId=100341",
    "hmg": "https://ftty.ydmap.cn/booking/schedule/101333?salesItemId=100344",
    "lhty": "https://ftty.ydmap.cn/booking/schedule/101335?salesItemId=100347",
}
# Bao'an Tennis Center: one key per product, so an inspection loads one page.
# Kids' short court (111318) is not a standard tennis court and is not read.
# Labels must appear in the page's own product name (风雨球场).
BAOTI_BOOKING_URL = "https://bawtt.ydmap.cn/booking/schedule/104036?salesItemId="
BAOTI_PRODUCTS = {
    "baoti_outdoor": ("室外", "111317"),
    "baoti_indoor": ("室内", "103224"),
    "baoti_covered": ("风雨", "111319"),
}
FTTY_VENUES = frozenset(FTTY_BOOKING_URLS)
FTTY_DEFAULT_ACCOUNT = "ftty-main"
FTTY_ACCOUNTS_CONFIG_NAME = "ftty-accounts.json"
FTTY_ACCOUNTS_CONFIG_MAX_BYTES = 65536
FTTY_ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
FTTY_LOGIN_DEBUG_PORT = int(os.environ.get("YDMAP_FTTY_LOGIN_DEBUG_PORT", "9236"))
FTTY_TOTAL_BUDGET_SECONDS = 135.0
FTTY_ATTEMPT_BUDGET_SECONDS = 70.0
FTTY_MIN_FAILOVER_REMAINING_SECONDS = 50.0
FTTY_TRANSIENT_COOLDOWN_SECONDS = 300.0
FTTY_TRANSIENT_STREAK_THRESHOLD = 3
FTTY_TRANSIENT_STREAK_COOLDOWN_SECONDS = 900.0
FTTY_CHALLENGE_COOLDOWN_BASE_SECONDS = 1800.0
FTTY_CHALLENGE_COOLDOWN_MAX_SECONDS = 7200.0
FTTY_LOGIN_QUARANTINE_PROBE_SECONDS = 21600.0
FTTY_MAX_CHALLENGE_ATTEMPTS_PER_REQUEST = 2
FTTY_MAX_TRANSIENT_ATTEMPTS_PER_REQUEST = 2
FTTY_CHALLENGE_ERRORS = frozenset({"captcha", "rate_limited"})
FTTY_LOGIN_ERRORS = frozenset({"login_required"})
FTTY_NON_ACCOUNT_ERRORS = frozenset(
    {
        "bookability_predicate_unavailable",
        "bookability_predicate_invalid",
        "bookability_product_type_unverified",
        "venue_host_mismatch",
        "venue_id_mismatch",
        "product_id_mismatch",
        "product_name_unverified",
        "product_name_mismatch",
        "court_group_mismatch",
        "requested_date_unavailable",
        "refresh_date_unavailable",
    }
)
_FTTY_ACCOUNT_LOCK = threading.Lock()
_FTTY_ACCOUNT_STATES: dict[str, dict[str, Any]] = {}
_FTTY_SEEN_RESET_TOKENS: dict[str, str | None] = {}
_FTTY_ROTATION_BAG: list[str] = []
_FTTY_ROTATION_CYCLE_MEMBERS: set[str] = set()
_FTTY_LAST_GLOBAL_ACCOUNT: str | None = None
_FTTY_LAST_VENUE_ACCOUNT: dict[str, str] = {}
_FTTY_SHUFFLE = random.SystemRandom().shuffle
BAOTI_VENUES = frozenset(BAOTI_PRODUCTS)
PROXY_REQUIRED_VENUES = BAOTI_VENUES
BAOTI_PROXY_LIST_URL = os.environ.get(
    "YDMAP_BAOTI_PROXY_LIST_URL",
    "https://raw.githubusercontent.com/claude89757/free_https_proxies/main/isz_https_proxies.txt",
)
PROXY_PROBE_TIMEOUT = 8.0
PROXY_FETCH_TIMEOUT = 8.0
PROXY_LIST_TTL_SECONDS = 60.0
PROXY_FAILURE_COOLDOWN_SECONDS = 120.0
PROXY_CHALLENGE_COOLDOWN_SECONDS = 900.0
BAOTI_DIRECT_COOLDOWN_SECONDS = 1800.0
PROXY_MAX_CANDIDATES = 48
_PROXY_STATE_LOCK = threading.Lock()
_STICKY_PROXY: str | None = None
_PROXY_LIST_CACHE: tuple[float, list[str]] = (0.0, [])
_PROXY_COOLDOWNS: dict[str, tuple[float, bool] | float] = {}
_BAOTI_DIRECT_COOLDOWN_UNTIL: float = 0.0
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("YDMAP_LISTEN_PORT", "8788"))
PROFILE_BASE = Path("/var/lib/pi-ydmap-scraper")
ALLOWED_PROFILE_ROOTS = (PROFILE_BASE, Path("/tmp"))
PROFILE = Path(os.environ.get("YDMAP_PROFILE", str(PROFILE_BASE / "profile-v2")))
PROFILE_MARKER = b"pi-ydmap-service-profile-v2\n"
CHROMIUM_TMP_PREFIX = "pi-ydmap-chromium-tmp-"
DEBUG_PORT = int(os.environ.get("YDMAP_DEBUG_PORT", "9224"))
BAOTI_DEBUG_PORT = int(os.environ.get("YDMAP_BAOTI_DEBUG_PORT", str(DEBUG_PORT + 1)))
FTTY_DEBUG_PORT = int(os.environ.get("YDMAP_FTTY_DEBUG_PORT", str(DEBUG_PORT + 2)))
SCHEMA_VERSION = 2
SCRAPE_TIMEOUT = 210
DRIVER_HTTP_TIMEOUT = 30
DRIVER_CLEANUP_TIMEOUT = 5
UI_CAPTURE_MAX_BYTES = 256 * 1024
SHANGHAI = ZoneInfo("Asia/Shanghai")
CHROMIUM_BIN = "/usr/lib/chromium/chromium"
CHROMEDRIVER = "/usr/local/bin/chromedriver"
DEFAULT_DAYS = 5
DEFAULT_VENUE = "dsh"
SCRAPE_LOCK = threading.Lock()
BAOTI_SCRAPE_LOCK = threading.Lock()
FTTY_SCRAPE_LOCK = threading.Lock()
SOURCE_METHODS = (
    "isAvailableStatic",
    "textFun",
    "isNoBook",
    "classObj",
    "closeMsg",
    "sellerMessage",
    "isTicketDisabled",
)
SOURCE_METHOD_BYTES = 4096
SOURCE_TOTAL_BYTES = 24 * 1024
SOURCE_CLASSES = frozenset(
    "col-inprocess col-completed col-locked col-scheduled orderNoBook expired noOpen disabled "
    "not-open col-fight-ing col-fight-request col-fight-respond fight-request fight-request-ing "
    "fight-respond col-max-ball col-ball selected".split()
)
SOURCE_LITERAL_ALLOWLIST = SOURCE_CLASSES | frozenset(
    {
        "",
        " ",
        "/",
        "-",
        ":",
        "(",
        ")",
        "元",
        "分钟",
        "免费",
        "预订中",
        "已预订",
        "已过期",
        "已占用",
        "约战中",
        "已约战",
        "已应战",
        "未开放",
        "不可预约",
        "已售罄",
        "剩余",
        "可约",
        "undefined",
        "object",
        "function",
        "string",
        "number",
        "boolean",
        "length",
        "row",
        "price",
        "platformInfo",
        "venueName",
        "orderInfo",
        "className",
        "onlineBooking",
        "salesItemId",
        "open",
        "closed",
        "enabled",
        "disabled",
    }
)
SOURCE_ONLINE_ENUMS = frozenset(
    word
    for word in ("open", "closed", "enabled", "disabled")
    for word in (word, word.upper(), word.title())
) | {"开放", "关闭", "开启", "不开放"}


VENUE_GROUPS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "dsh": (("", "", DSH_BOOKING_URL),),
    **{venue: (("", "", url),) for venue, url in FTTY_BOOKING_URLS.items()},
    **{
        venue: (("", label, BAOTI_BOOKING_URL + item),)
        for venue, (label, item) in BAOTI_PRODUCTS.items()
    },
}

VENUE_NAMES: dict[str, str] = {
    "dsh": "大沙河国际网球交流中心",
    "xmty": "香蜜体育中心",
    "hmg": "黄木岗网球中心",
    "lhty": "莲花体育中心",
    **{venue: "宝安网球中心" for venue in BAOTI_PRODUCTS},
}

FIND_DATE_JS = """
const target = arguments[0];
const nodes = [...document.querySelectorAll('div,span,button,li,a')];
const matches = nodes.filter((el) => {
  const text = (el.innerText || '').trim().split('\\n')[0];
  return text === target && el.offsetParent !== null;
}).map((el) => {
  const box = el.getBoundingClientRect();
  return { el, children: el.children.length, area: box.width * box.height };
});
if (!matches.length) return null;
matches.sort((left, right) => {
  if (left.children !== right.children) return left.children - right.children;
  return right.area - left.area;
});
return matches[0].el;
"""

FIND_DATE_POINT_JS = """
const target = arguments[0];
const nodes = [...document.querySelectorAll('.dt.datetime, .date-item, div, span, button, li, a')];
const matches = [];
for (const el of nodes) {
  if (el.children.length > 0) continue;
  const text = (el.textContent || '').trim().split(String.fromCharCode(10))[0];
  if (text !== target) continue;
  const box = el.getBoundingClientRect();
  if (box.width <= 0 || box.height <= 0) continue;
  matches.push({ el, x: box.left + box.width / 2, y: box.top + box.height / 2, area: box.width * box.height });
}
if (!matches.length) return null;
matches.sort((left, right) => right.area - left.area);
const hit = matches[0];
const top = document.elementFromPoint(hit.x, hit.y);
const clickable = !!top && (top === hit.el || hit.el.contains(top) || top.contains(hit.el));
return { x: hit.x, y: hit.y, clickable };
"""


def _select_date_tab(driver: webdriver.Remote, venue: str, booking_iso: str) -> str | None:
    if venue not in BAOTI_VENUES:
        element = driver.execute_script(FIND_DATE_JS, booking_iso[5:])
        if element is None:
            return f"date_tab_not_found:{booking_iso}"
        # Native WebDriver click respects overlays/hit testing. Never
        # remove a WAF mask or force a JavaScript click through it.
        element.click()
        return None
    target = driver.execute_script(FIND_DATE_POINT_JS, booking_iso[5:])
    if not isinstance(target, dict):
        return f"date_tab_not_found:{booking_iso}"
    if not target.get("clickable"):
        return f"date_tab_occluded:{booking_iso}"
    from selenium.webdriver.common.actions.action_builder import ActionBuilder

    actions = ActionBuilder(driver)
    actions.pointer_action.move_to_location(int(round(target["x"])), int(round(target["y"])))
    actions.pointer_action.click()
    actions.perform()
    return None


# Public field shape was recorded by PR223's source diagnostic, workflow run
# 35073589879 (booking-schedule-venue.b6226c5c.js). The current deployment must
# still satisfy these checks. Product-name aliases below are runtime-validated
# catalog fields; fixtures are not proof of today's vendor schema or labels.
EXTRACT_DAY_JS = r"""
const bodyText = document.body && document.body.innerText || '';
function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const box = el.getBoundingClientRect();
  if (box.width <= 0 || box.height <= 0 || box.bottom <= 0 || box.right <= 0 ||
      box.top >= innerHeight || box.left >= innerWidth) return false;
  for (let node = el; node; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (style.display === 'none' || style.visibility === 'hidden' ||
        style.visibility === 'collapse' || Number(style.opacity) === 0 ||
        style.contentVisibility === 'hidden') return false;
  }
  return true;
}
// Slider is the ordinary product/date strip, not a verification challenge.
// Bare 验证码 is the SMS OTP label on ydmap login pages. Matching it before the
// login-surface check used to classify expired sessions as captcha; FTTY failover
// then stops after two challenges and never tries a remaining healthy account
// (suspected_ip_challenge → /inspect 503 → availability wipe). Keep WAF-specific
// phrases and the visible waf-nc-mask as captcha on every page; only treat bare
// 验证码 as a challenge when the page is not a login surface.
const loginPath = /\/(?:user\/login|pages\/login\/login)(?:\/|$)/i.test(location.pathname || '');
const loginHint = loginPath || /请先登录|您好，?请登录|登录后查看|请登录后再操作|手机短信验证登录|请选择快捷登录方式|sign in to continue/i.test(bodyText);
const wafChallengeText = /Access\s+Verification|slide\s+to\s+verify|访问\s*验证|安全\s*验证|人机\s*验证|滑动\s*验证/i.test(bodyText);
const challengeText = wafChallengeText || (!loginHint && /验证码/i.test(bodyText));
const challengeMaskVisible = [...document.querySelectorAll('.waf-nc-mask')].some(visible);
const captcha = challengeText || challengeMaskVisible;
const accessError = captcha ? 'captcha' :
  /访问的?频次过快|请求过于频繁|too many requests|rate limit/i.test(bodyText) ? 'rate_limited' :
  loginHint ? 'login_required' : null;
function findByName(vm, name, seen) {
  if (!vm || seen.has(vm)) return null;
  seen.add(vm);
  const current = (vm.$options && (vm.$options.name || vm.$options._componentTag)) || '';
  if (current === name) return vm;
  for (const child of vm.$children || []) {
    const hit = findByName(child, name, seen);
    if (hit) return hit;
  }
  return null;
}
const root = document.querySelector('#app') && document.querySelector('#app').__vue__;
const table = findByName(root, 'ScheduleTable', new Set());
const parent = table && table.$parent;
const params = table && table.params || {};
const item = params.salesItem || {};
function isoDate(value) {
  if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const number = Number(value);
  if (!Number.isFinite(number) || number < 1e12 || number >= 1e13) return null;
  return new Date(number + 8 * 3600 * 1000).toISOString().slice(0, 10);
}
function productName(product) {
  // Name fields are read from the selected source object, never from our URL/label.
  for (const key of ['salesItemName', 'itemName', 'name']) {
    if (typeof product[key] === 'string' && product[key].trim()) {
      return {name: product[key].trim(), field: key};
    }
  }
  return {name: null, field: null};
}
const product = productName(item);
const items = parent && parent.serverData && parent.serverData.itemDataList || [];
const catalogItem = items.find(value => String(value.salesItemId) === String(item.salesItemId));
const productInCatalog = !!catalogItem && productName(catalogItem).name === product.name;
// Track only object identities in our own namespace; do not change Vue data,
// intercept requests, replay credentials, or modify verification elements.
const stateKey = '__ydmapReadOnlyDataIdentityV2';
const state = window[stateKey] || (window[stateKey] = {ids: new WeakMap(), next: 1});
function objectId(value) {
  if (!Array.isArray(value)) return null;
  if (!state.ids.has(value)) state.ids.set(value, state.next++);
  return state.ids.get(value);
}
const sourceData = table && table.serverData || {};
const rows = (table && table.rows) || [];
const courts = {};
const courtNames = [];
const sourceCells = [];
const includedCells = new Set();
let cellCount = 0;
rows.forEach((row) => {
  const cells = Array.isArray(row) ? row : Object.values(row || {});
  cells.forEach((col) => {
    if (!col || !col.startTimeText || !col.endTimeText) return;
    cellCount += 1;
    sourceCells.push(col);
    const venue = col.platformInfo && col.platformInfo.venueName;
    if (!venue) return;
    if (!courtNames.includes(venue)) courtNames.push(venue);
    // Use the page's read-only booking predicate, not a subset of CSS states.
    // It also checks price, online booking, release time and merged cells.
    // Missing/changed predicates fail the scrape rather than imply empty courts.
    if (!accessError) {
      if (typeof table.isAvailableStatic !== 'function') {
        throw new Error('bookability_predicate_unavailable');
      }
      if (table.isTicket !== false) throw new Error('bookability_product_type_unverified');
      const available = table.isAvailableStatic(col);
      if (typeof available !== 'boolean') throw new Error('bookability_predicate_invalid');
      if (!available || col.orderInfo != null) return;
    } else {
      return;
    }
    const cls = col.className || '';
    const expired = col.expired === true || col.expired === 1;
    if (expired) return;
    if (col.orderNoBook || col.orderInfo && Object.keys(col.orderInfo).length) return;
    if (/completed|locked|scheduled|inprocess|disabled|expired|not-open|noOpen|fight|max-ball/i.test(cls)) return;
    includedCells.add(col);
    const ranges = courts[venue] || [];
    if (!ranges.some((item) => item[0] === col.startTimeText && item[1] === col.endTimeText)) {
      ranges.push([col.startTimeText, col.endTimeText]);
    }
    courts[venue] = ranges;
  });
});
const result = {
  captcha,
  challengeText,
  challengeMaskVisible,
  documentComplete: document.readyState === 'complete',
  scheduleComponentPresent: !!table,
  accessError,
  ready: cellCount > 0,
  signature: `${cellCount}:${Object.keys(courts).sort().join(',')}:${JSON.stringify(courts)}`,
  courts,
  courtNames,
  cellCount,
  pageHost: location.hostname,
  selectedDate: isoDate(parent && parent.curDate),
  queryDate: isoDate(params.dateTime),
  selectedProduct: parent?.salesItemId == null ? null : String(parent.salesItemId),
  sourceProduct: item.salesItemId == null ? null : String(item.salesItemId),
  selectedSalesId: parent?.salesId == null ? null : String(parent.salesId),
  sourceSalesId: params.salesId == null ? null : String(params.salesId),
  productName: product.name,
  productNameField: product.field,
  productInCatalog,
  availableDates: (parent && parent.serverData && parent.serverData.dateDataList || [])
    .map(value => isoDate(value.day)).filter(Boolean),
  loadingCounter: table && table.tableLoadingCounter,
  loadGeneration: table && table.tableLoadingFlag,
  dataVersion: {
    platforms: objectId(sourceData.sportPlatformList),
    orders: objectId(sourceData.orderInfoList),
  },
};
if (arguments[0] === true && !accessError) {
  const methodNames = ['isAvailableStatic', 'textFun', 'isNoBook', 'classObj', 'closeMsg', 'sellerMessage', 'isTicketDisabled'];
  const pending = table ? [table] : [];
  const seen = new Set();
  const covered = new Set();
  const components = [];
  const methods = [];
  const definitions = new Map();
  const encoder = new TextEncoder();
  let scanTruncated = false;
  let sourceTruncated = false;
  let remaining = 24576;
  function definition(vm, name) {
    for (const kind of ['methods', 'computed']) {
      const entry = Object.getOwnPropertyDescriptor(vm.$options?.[kind] || {}, name)?.value;
      const fn = typeof entry === 'function' ? entry :
        kind === 'computed' ? Object.getOwnPropertyDescriptor(entry || {}, 'get')?.value : null;
      if (typeof fn === 'function') return {fn, kind: kind === 'methods' ? 'method' : 'computed'};
    }
    return null;
  }
  while (pending.length && seen.size < 256) {
    const vm = pending.shift();
    if (!vm || seen.has(vm)) continue;
    seen.add(vm);
    const children = Array.isArray(vm.$children) ? vm.$children : [];
    const room = Math.max(0, 256 - seen.size - pending.length);
    pending.push(...children.slice(0, room));
    if (children.length > room) scanTruncated = true;
    const found = methodNames.map(name => ({name, definition: definition(vm, name)}));
    if (!found.some(value => value.definition)) continue;
    if (components.length >= 16) { scanTruncated = true; continue; }
    const index = components.length;
    // Read the already-bound row prop only. Never evaluate renderer/computed
    // functions, call booking handlers, or assume offscreen rows are mounted.
    const bound = vm.row;
    const mounted = vm._isMounted === true && vm._isDestroyed !== true && vm.$el?.isConnected === true;
    const matched = mounted && Array.isArray(bound) ? sourceCells.filter(col => bound.includes(col)) : [];
    matched.forEach(col => covered.add(col));
    const rawName = vm.$options?.name || vm.$options?._componentTag;
    components.push({
      index, name: typeof rawName === 'string' && /^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(rawName) ? rawName : null,
      matched_cell_count: matched.length,
      methods: Object.fromEntries(found.map(value => [value.name, !!value.definition])),
    });
    for (const {name, definition: item} of found) {
      if (!item) continue;
      const key = name + ':' + item.kind;
      const previous = definitions.get(item.fn)?.get(key);
      if (previous !== undefined) { methods[previous].component_indices.push(index); continue; }
      if (methods.length >= 24) { sourceTruncated = true; continue; }
      const raw = Function.prototype.toString.call(item.fn);
      const bytes = encoder.encode(raw);
      const limit = Math.min(4096, remaining);
      const source = new TextDecoder().decode(bytes.slice(0, limit), {stream: true});
      const emitted = encoder.encode(source).length;
      const truncated = bytes.length > emitted;
      remaining -= emitted;
      sourceTruncated ||= truncated;
      const record = {name, kind: item.kind, component_indices: [index], source,
        original_bytes: bytes.length, truncated};
      if (!definitions.has(item.fn)) definitions.set(item.fn, new Map());
      definitions.get(item.fn).set(key, methods.length);
      methods.push(record);
    }
  }
  scanTruncated ||= pending.length > 0;
  const matched = sourceCells.filter(col => covered.has(col)).length;
  const samples = [];
  for (const included of [true, false]) {
    const col = sourceCells.find(value => includedCells.has(value) === included && value.platformInfo?.venueName);
    if (!col) continue;
    const rawOnline = col.platformInfo.onlineBooking;
    samples.push({included, court: col.platformInfo.venueName, start: col.startTimeText, end: col.endTimeText,
      known_classes: typeof col.className === 'string' ? col.className.split(/\s+/).slice(0, 32) : [],
      expired: col.expired === true || col.expired === 1, order_no_book: !!col.orderNoBook,
      has_order: !!col.orderInfo && Object.keys(col.orderInfo).length > 0, has_price: !!col.priceBean,
      online_booking: ['string', 'number', 'boolean'].includes(typeof rawOnline) ? rawOnline : null,
      online_booking_redacted: rawOnline != null && !['string', 'number', 'boolean'].includes(typeof rawOnline),
    });
  }
  result.sourceEvidence = {schema_version: 1, bookability_verified: false,
    source_cell_count: sourceCells.length, matched_cell_count: matched,
    unmatched_cell_count: sourceCells.length - matched,
    coverage_complete: !scanTruncated && sourceCells.length > 0 && matched === sourceCells.length,
    component_scan_truncated: scanTruncated, source_truncated: sourceTruncated,
    components, methods, samples};
}
return result;
"""


def _is_allowed_profile_root(base: Path) -> bool:
    for root in ALLOWED_PROFILE_ROOTS:
        if root != Path("/tmp") and root.is_symlink():
            continue
        resolved_root = root.resolve()
        if base != resolved_root and base.is_relative_to(resolved_root):
            return True
    return False


def _valid_ftty_account_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not FTTY_ACCOUNT_ID_RE.fullmatch(text):
        return None
    return text


def _ftty_accounts_config_path() -> Path:
    return PROFILE / FTTY_ACCOUNTS_CONFIG_NAME


def _load_ftty_accounts_config() -> tuple[list[str], dict[str, str | None]]:
    """Load enabled ftty account IDs from profile-v2/ftty-accounts.json.

    Missing config falls back to the single legacy profile ``ftty-main``.
    An explicit valid config with zero enabled accounts returns an empty list
    so disabled accounts are never silently used.
    """
    path = _ftty_accounts_config_path()
    try:
        if path.is_symlink() or not path.is_file():
            return [FTTY_DEFAULT_ACCOUNT], {FTTY_DEFAULT_ACCOUNT: None}
        raw_bytes = path.read_bytes()
    except OSError:
        return [FTTY_DEFAULT_ACCOUNT], {FTTY_DEFAULT_ACCOUNT: None}
    if len(raw_bytes) > FTTY_ACCOUNTS_CONFIG_MAX_BYTES:
        return [FTTY_DEFAULT_ACCOUNT], {FTTY_DEFAULT_ACCOUNT: None}
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return [FTTY_DEFAULT_ACCOUNT], {FTTY_DEFAULT_ACCOUNT: None}
    if not isinstance(parsed, dict) or not isinstance(parsed.get("accounts"), list):
        return [FTTY_DEFAULT_ACCOUNT], {FTTY_DEFAULT_ACCOUNT: None}
    enabled: list[str] = []
    seen: set[str] = set()
    reset_tokens: dict[str, str | None] = {}
    for item in parsed["accounts"]:
        if not isinstance(item, dict):
            continue
        account_id = _valid_ftty_account_id(item.get("id"))
        if account_id is None or account_id in seen:
            continue
        seen.add(account_id)
        raw_reset = item.get("reset_at")
        reset_tokens[account_id] = (
            raw_reset.strip() if isinstance(raw_reset, str) and raw_reset.strip() else None
        )
        if item.get("enabled") is True:
            enabled.append(account_id)
    return enabled, reset_tokens


def _sync_ftty_account_resets_locked(reset_tokens: dict[str, str | None]) -> None:
    for account_id, token in reset_tokens.items():
        if account_id not in _FTTY_SEEN_RESET_TOKENS:
            _FTTY_SEEN_RESET_TOKENS[account_id] = token
            continue
        if token and _FTTY_SEEN_RESET_TOKENS[account_id] != token:
            _FTTY_SEEN_RESET_TOKENS[account_id] = token
            state = _FTTY_ACCOUNT_STATES.get(account_id)
            if state is not None:
                state["status"] = "healthy"
                state["cooldown_until"] = 0.0
                state["quarantined_at"] = None
                state["consecutive_challenges"] = 0
                state["consecutive_transient"] = 0
                state["last_error"] = None


def _ensure_ftty_state_locked(account_id: str) -> dict[str, Any]:
    state = _FTTY_ACCOUNT_STATES.get(account_id)
    if state is None:
        state = {
            "status": "healthy",
            "cooldown_until": 0.0,
            "quarantined_at": None,
            "consecutive_challenges": 0,
            "consecutive_transient": 0,
            "last_error": None,
            "last_success_at": None,
            "last_failure_at": None,
            "success_count": 0,
            "failure_count": 0,
        }
        _FTTY_ACCOUNT_STATES[account_id] = state
    return state


def _account_status_locked(account_id: str, now: float) -> str:
    state = _FTTY_ACCOUNT_STATES.get(account_id)
    if state is None:
        return "healthy"
    if state.get("status") == "login_required":
        return "login_required"
    if float(state.get("cooldown_until") or 0.0) > now:
        return "cooldown"
    return "healthy"


def _ftty_accounts_summary(now: float | None = None) -> dict[str, Any]:
    enabled, reset_tokens = _load_ftty_accounts_config()
    current = time.monotonic() if now is None else now
    accounts: list[dict[str, Any]] = []
    with _FTTY_ACCOUNT_LOCK:
        _sync_ftty_account_resets_locked(reset_tokens)
        for account_id in enabled:
            state = _FTTY_ACCOUNT_STATES.get(account_id) or {}
            status = _account_status_locked(account_id, current)
            cooldown_remaining = (
                max(0, int(round(float(state.get("cooldown_until") or 0.0) - current)))
                if status == "cooldown"
                else 0
            )
            accounts.append(
                {
                    "id": account_id,
                    "status": status,
                    "cooldownRemainingSeconds": cooldown_remaining,
                    "lastError": state.get("last_error"),
                    "lastSuccessAt": state.get("last_success_at"),
                    "lastFailureAt": state.get("last_failure_at"),
                    "successCount": int(state.get("success_count") or 0),
                    "failureCount": int(state.get("failure_count") or 0),
                }
            )
    healthy_count = sum(1 for item in accounts if item["status"] == "healthy")
    degraded = [item["id"] for item in accounts if item["status"] != "healthy"]
    return {
        "enabledCount": len(enabled),
        "healthyCount": healthy_count,
        "degradedAccounts": degraded,
        "accounts": accounts,
    }


def _select_ftty_candidates(venue: str) -> list[str]:
    """Select an ordered candidate list via no-repeat shuffled rotation."""
    global _FTTY_ROTATION_BAG, _FTTY_ROTATION_CYCLE_MEMBERS
    enabled, reset_tokens = _load_ftty_accounts_config()
    if not enabled:
        return []
    now = time.monotonic()
    with _FTTY_ACCOUNT_LOCK:
        _sync_ftty_account_resets_locked(reset_tokens)
        healthy = [a for a in enabled if _account_status_locked(a, now) == "healthy"]
        transient_cooled = sorted(
            (
                a
                for a in enabled
                if _account_status_locked(a, now) == "cooldown"
                and (_FTTY_ACCOUNT_STATES.get(a) or {}).get("last_error")
                not in FTTY_CHALLENGE_ERRORS
            ),
            key=lambda a: float((_FTTY_ACCOUNT_STATES.get(a) or {}).get("cooldown_until") or 0.0),
        )
        quarantined_probeable = sorted(
            (
                a
                for a in enabled
                if _account_status_locked(a, now) == "login_required"
                and (now - float((_FTTY_ACCOUNT_STATES.get(a) or {}).get("quarantined_at") or now))
                >= FTTY_LOGIN_QUARANTINE_PROBE_SECONDS
            ),
            key=lambda a: float((_FTTY_ACCOUNT_STATES.get(a) or {}).get("quarantined_at") or 0.0),
        )
        if not healthy:
            if transient_cooled:
                return transient_cooled[:1]
            if quarantined_probeable:
                return quarantined_probeable[:1]
            return []

        healthy_set = set(healthy)
        _FTTY_ROTATION_BAG = [a for a in _FTTY_ROTATION_BAG if a in healthy_set]
        _FTTY_ROTATION_CYCLE_MEMBERS &= healthy_set
        newly_healthy = [a for a in healthy if a not in _FTTY_ROTATION_CYCLE_MEMBERS]
        if newly_healthy:
            _FTTY_ROTATION_BAG.extend(newly_healthy)
            _FTTY_SHUFFLE(_FTTY_ROTATION_BAG)
            _FTTY_ROTATION_CYCLE_MEMBERS.update(newly_healthy)
        if not _FTTY_ROTATION_BAG:
            _FTTY_ROTATION_BAG = list(healthy)
            _FTTY_SHUFFLE(_FTTY_ROTATION_BAG)
            _FTTY_ROTATION_CYCLE_MEMBERS = set(healthy)

        last_global = _FTTY_LAST_GLOBAL_ACCOUNT
        last_venue = _FTTY_LAST_VENUE_ACCOUNT.get(venue)
        strict_forbidden = {x for x in (last_global, last_venue) if x is not None}

        def pop_first_allowed(forbidden: set[str]) -> str | None:
            for index, candidate in enumerate(_FTTY_ROTATION_BAG):
                if candidate not in forbidden:
                    return _FTTY_ROTATION_BAG.pop(index)
            return None

        primary = pop_first_allowed(strict_forbidden)
        if primary is None and len(healthy) >= 3:
            extra_cycle = list(healthy)
            _FTTY_SHUFFLE(extra_cycle)
            _FTTY_ROTATION_BAG.extend(extra_cycle)
            _FTTY_ROTATION_CYCLE_MEMBERS = set(healthy)
            primary = pop_first_allowed(strict_forbidden)
        if primary is None and last_global is not None:
            primary = pop_first_allowed({last_global})
        if primary is None and last_venue is not None:
            primary = pop_first_allowed({last_venue})
        if primary is None:
            primary = _FTTY_ROTATION_BAG.pop(0)

        seen = {primary}
        tail: list[str] = []
        for candidate in _FTTY_ROTATION_BAG:
            if candidate not in seen:
                tail.append(candidate)
                seen.add(candidate)
        rest = [candidate for candidate in healthy if candidate not in seen]
        _FTTY_SHUFFLE(rest)
        tail.extend(rest)
        return [primary, *tail]


def _mark_ftty_account_success(
    account_id: str, *, venue: str | None = None, consume_from_bag: bool = False
) -> None:
    global _FTTY_LAST_GLOBAL_ACCOUNT
    iso_now = datetime.now(UTC).isoformat()
    with _FTTY_ACCOUNT_LOCK:
        state = _ensure_ftty_state_locked(account_id)
        state["status"] = "healthy"
        state["cooldown_until"] = 0.0
        state["quarantined_at"] = None
        state["consecutive_challenges"] = 0
        state["consecutive_transient"] = 0
        state["last_error"] = None
        state["last_success_at"] = iso_now
        state["success_count"] = int(state["success_count"]) + 1
        if venue is not None:
            _FTTY_LAST_GLOBAL_ACCOUNT = account_id
            _FTTY_LAST_VENUE_ACCOUNT[venue] = account_id
            if consume_from_bag and account_id in _FTTY_ROTATION_BAG:
                _FTTY_ROTATION_BAG.remove(account_id)


def _mark_ftty_account_login_required(account_id: str) -> None:
    now = time.monotonic()
    iso_now = datetime.now(UTC).isoformat()
    with _FTTY_ACCOUNT_LOCK:
        state = _ensure_ftty_state_locked(account_id)
        state["status"] = "login_required"
        state["cooldown_until"] = 0.0
        state["quarantined_at"] = now
        state["last_error"] = "login_required"
        state["last_failure_at"] = iso_now
        state["failure_count"] = int(state["failure_count"]) + 1


def _mark_ftty_account_challenge(account_id: str, *, error: str) -> None:
    now = time.monotonic()
    iso_now = datetime.now(UTC).isoformat()
    with _FTTY_ACCOUNT_LOCK:
        state = _ensure_ftty_state_locked(account_id)
        streak = int(state["consecutive_challenges"]) + 1
        cooldown = min(
            FTTY_CHALLENGE_COOLDOWN_MAX_SECONDS,
            FTTY_CHALLENGE_COOLDOWN_BASE_SECONDS * (2 ** (streak - 1)),
        )
        state["status"] = "cooldown"
        state["cooldown_until"] = now + cooldown
        state["consecutive_challenges"] = streak
        state["last_error"] = error
        state["last_failure_at"] = iso_now
        state["failure_count"] = int(state["failure_count"]) + 1


def _mark_ftty_account_transient_failure(account_id: str, *, error: str) -> None:
    now = time.monotonic()
    iso_now = datetime.now(UTC).isoformat()
    with _FTTY_ACCOUNT_LOCK:
        state = _ensure_ftty_state_locked(account_id)
        streak = int(state["consecutive_transient"]) + 1
        cooldown = (
            FTTY_TRANSIENT_STREAK_COOLDOWN_SECONDS
            if streak >= FTTY_TRANSIENT_STREAK_THRESHOLD
            else FTTY_TRANSIENT_COOLDOWN_SECONDS
        )
        state["status"] = "cooldown"
        state["cooldown_until"] = now + cooldown
        state["consecutive_transient"] = streak
        state["last_error"] = error
        state["last_failure_at"] = iso_now
        state["failure_count"] = int(state["failure_count"]) + 1


def _attach_ftty_diagnostics(
    result: dict[str, Any],
    *,
    account_id: str | None,
    attempted: list[str],
    failover_stopped_reason: str | None = None,
) -> dict[str, Any]:
    summary = _ftty_accounts_summary()
    diagnostics = result.setdefault("diagnostics", {})
    if account_id is not None:
        diagnostics["accountId"] = account_id
    diagnostics["attemptedAccounts"] = list(attempted)
    diagnostics["failoverCount"] = max(0, len(attempted) - 1)
    diagnostics["enabledAccountCount"] = summary["enabledCount"]
    diagnostics["healthyAccountCount"] = summary["healthyCount"]
    diagnostics["degradedAccounts"] = list(summary["degradedAccounts"])
    if failover_stopped_reason is not None:
        diagnostics["failoverStoppedReason"] = failover_stopped_reason
    return result


def _venue_profile(venue: str, key: str, *, account_id: str | None = None) -> Path:
    # Venues sharing one origin and scrape lock reuse dedicated per-account
    # profiles so each owner login stays isolated on disk across reboots.
    if venue in FTTY_VENUES:
        chosen = account_id or FTTY_DEFAULT_ACCOUNT
        if _valid_ftty_account_id(chosen) is None:
            raise ValueError("invalid ftty account id")
        return PROFILE / chosen
    if venue in BAOTI_VENUES:
        return PROFILE / "baoti-main"
    return PROFILE / f"{venue}-{key or 'main'}"


def _chromium_tmpdir(debug_port: int) -> Path:
    return Path("/tmp") / f"{CHROMIUM_TMP_PREFIX}{debug_port}"


def _remove_chromium_tmpdir(tmpdir: Path) -> None:
    tmp_root = Path("/tmp").resolve()
    if tmpdir.is_symlink():
        return
    try:
        resolved = tmpdir.resolve()
    except OSError:
        return
    if (
        resolved == tmp_root
        or not resolved.is_relative_to(tmp_root)
        or not resolved.name.startswith(CHROMIUM_TMP_PREFIX)
    ):
        return
    shutil.rmtree(resolved, ignore_errors=True)


def _cleanup_stale_browser(profile: Path | None = None, *, debug_port: int = DEBUG_PORT) -> None:
    # Never reuse or chmod a shared/home profile via a typo or final symlink.
    profile = profile or PROFILE
    base = PROFILE.resolve()
    resolved = profile.resolve()
    if (
        PROFILE.is_symlink()
        or profile.is_symlink()
        or not _is_allowed_profile_root(base)
        or not resolved.is_relative_to(base)
    ):
        raise ValueError(
            "YDMAP_PROFILE must be a dedicated directory below /var/lib/pi-ydmap-scraper or /tmp"
        )
    subprocess.run(
        ["pkill", "-f", "--", f"--remote-debugging-port={debug_port}([[:space:]]|$)"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(1)
    _remove_chromium_tmpdir(_chromium_tmpdir(debug_port))
    # Let Chromium retain its own site state/cache across inspections. This is
    # the service's dedicated profile, never a copied personal browser profile.
    try:
        PROFILE.mkdir(parents=True, mode=0o700)
    except FileExistsError:
        pass
    else:
        # /tmp can be cleared at boot. A root created by this service must
        # remain recognizable to the next guarded installer without adopting
        # or overwriting an existing unmarked directory.
        marker = PROFILE / ".pi-ydmap-profile"
        with marker.open("xb") as output:
            marker.chmod(0o600)
            output.write(PROFILE_MARKER)
    PROFILE.chmod(0o700)
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    profile.chmod(0o700)


def _start_chromium(
    url: str,
    *,
    profile: Path | None = None,
    proxy: str | None = None,
    debug_port: int = DEBUG_PORT,
) -> subprocess.Popen[Any]:
    env = os.environ.copy()
    env["DISPLAY"] = env.get("DISPLAY") or ":0"
    env.setdefault("XAUTHORITY", "/home/claude/.Xauthority")
    env["LANG"] = "zh_CN.UTF-8"
    env["LANGUAGE"] = "zh_CN:zh"
    env["LC_ALL"] = "zh_CN.UTF-8"
    tmpdir = _chromium_tmpdir(debug_port)
    if not tmpdir.is_symlink():
        tmpdir.mkdir(mode=0o700, exist_ok=True)
        tmpdir.chmod(0o700)
        env["TMPDIR"] = str(tmpdir)
    cmd = [
        CHROMIUM_BIN,
        f"--remote-debugging-port={debug_port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile or PROFILE}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-dev-shm-usage",
        "--disable-extensions",
        "--disable-sync",
        "--lang=zh-CN",
        "--accept-lang=zh-CN,zh,en-US,en",
        "--window-size=1280,800",
        "--window-position=80,40",
    ]
    if proxy is not None:
        cmd.append(f"--proxy-server=http://{proxy}")
    cmd.append(url)
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    proc._ydmap_tmpdir = tmpdir  # type: ignore[attr-defined]
    return proc


def _validate_proxy(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text) or "://" in text or "@" in text:
        return None
    if text.count(":") != 1:
        return None
    host, port_text = text.split(":", 1)
    if not port_text.isdigit():
        return None
    port = int(port_text)
    if not 1 <= port <= 65535:
        return None
    try:
        addr = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        return None
    if not addr.is_global or addr.is_multicast:
        return None
    return f"{addr}:{port}"


def _normalize_proxy_candidates(
    candidates: Sequence[str] | None, *, limit: int = PROXY_MAX_CANDIDATES
) -> list[str]:
    valid: list[str] = []
    seen: set[str] = set()
    for item in candidates or ():
        proxy = _validate_proxy(item)
        if proxy and proxy not in seen:
            seen.add(proxy)
            valid.append(proxy)
            if len(valid) >= limit:
                break
    return valid


def _fetch_remote_proxy_list(
    url: str = BAOTI_PROXY_LIST_URL,
    *,
    timeout: float = PROXY_FETCH_TIMEOUT,
    max_candidates: int = PROXY_MAX_CANDIDATES,
) -> list[str]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "pi-ydmap/2",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read(256 * 1024).decode("utf-8", errors="ignore")
    except Exception:
        return []
    return _normalize_proxy_candidates(text.splitlines(), limit=max_candidates)


def _probe_proxy(
    proxy: str,
    url: str,
    *,
    timeout: float = PROXY_PROBE_TIMEOUT,
) -> tuple[bool, float]:
    validated = _validate_proxy(proxy)
    if validated is None:
        return False, float("inf")
    proxy_host, proxy_port_text = validated.split(":", 1)
    proxy_port = int(proxy_port_text)
    parsed = urlparse(url)
    target_host = parsed.hostname or ""
    target_port = parsed.port or 443
    if not target_host:
        return False, float("inf")
    target_path = parsed.path or "/"
    if parsed.query:
        target_path = f"{target_path}?{parsed.query}"

    started = time.monotonic()
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
        sock.settimeout(timeout)
        connect_req = (
            f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
            f"Host: {target_host}:{target_port}\r\n"
            f"Proxy-Connection: Keep-Alive\r\n\r\n"
        ).encode("ascii")
        sock.sendall(connect_req)
        header_buf = b""
        while b"\r\n\r\n" not in header_buf:
            chunk = sock.recv(4096)
            if not chunk:
                return False, float("inf")
            header_buf += chunk
            if len(header_buf) > 16384:
                return False, float("inf")
        connect_status = header_buf.split(b"\r\n", 1)[0]
        if not re.match(rb"^HTTP/1\.[01]\s+200\b", connect_status):
            return False, float("inf")

        context = ssl.create_default_context()
        with context.wrap_socket(sock, server_hostname=target_host) as tls_sock:
            tls_sock.settimeout(timeout)
            http_req = (
                f"GET {target_path} HTTP/1.1\r\n"
                f"Host: {target_host}\r\n"
                f"User-Agent: Mozilla/5.0\r\n"
                f"Accept: text/html\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            tls_sock.sendall(http_req)
            resp = b""
            while len(resp) < 65536:
                chunk = tls_sock.recv(4096)
                if not chunk:
                    break
                resp += chunk
        head, sep, body = resp.partition(b"\r\n\r\n")
        if not sep:
            return False, float("inf")
        http_status = head.split(b"\r\n", 1)[0]
        if not re.match(rb"^HTTP/1\.[01]\s+200\b", http_status):
            return False, float("inf")
        if len(body) < 1000 or b"<!doctype html>" not in body[:512].lower():
            return False, float("inf")
        head_text = body[:4096].decode("utf-8", errors="ignore")
        if re.search(
            r"(?:Access\s+Verification|slide\s+to\s+verify|访问\s*验证|安全\s*验证|"
            r"999998|频次过快|请求过于频繁|too\s+many\s+requests|rate\s+limit)",
            head_text,
            re.IGNORECASE,
        ):
            return False, float("inf")
        return True, time.monotonic() - started
    except Exception:
        return False, float("inf")
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _mark_proxy_success(proxy: str) -> None:
    global _STICKY_PROXY
    with _PROXY_STATE_LOCK:
        _STICKY_PROXY = proxy
        _PROXY_COOLDOWNS.pop(proxy, None)


def _mark_proxy_failure(proxy: str, *, challenge: bool = False) -> None:
    global _STICKY_PROXY
    cooldown = PROXY_CHALLENGE_COOLDOWN_SECONDS if challenge else PROXY_FAILURE_COOLDOWN_SECONDS
    now = time.monotonic()
    with _PROXY_STATE_LOCK:
        if _STICKY_PROXY == proxy:
            _STICKY_PROXY = None
        _PROXY_COOLDOWNS[proxy] = (now + cooldown, challenge)


def _baoti_direct_in_cooldown() -> bool:
    now = time.monotonic()
    with _PROXY_STATE_LOCK:
        return now < _BAOTI_DIRECT_COOLDOWN_UNTIL


def _mark_baoti_direct_challenge() -> None:
    global _BAOTI_DIRECT_COOLDOWN_UNTIL
    now = time.monotonic()
    with _PROXY_STATE_LOCK:
        _BAOTI_DIRECT_COOLDOWN_UNTIL = now + BAOTI_DIRECT_COOLDOWN_SECONDS


def _cooldown_entry(value: tuple[float, bool] | float) -> tuple[float, bool]:
    if isinstance(value, tuple):
        return float(value[0]), bool(value[1])
    return float(value), False


def _probe_pool(
    pool: Sequence[str],
    url: str,
    *,
    sticky: str | None,
    tier: int,
) -> list[str]:
    if not pool:
        return []
    results: list[tuple[int, int, float, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(pool))) as executor:
        futures = {executor.submit(_probe_proxy, proxy, url): proxy for proxy in pool}
        for future in concurrent.futures.as_completed(futures):
            proxy = futures[future]
            try:
                ok, elapsed = future.result()
            except Exception:
                ok, elapsed = False, float("inf")
            if ok:
                results.append((tier, 0 if proxy == sticky else 1, elapsed, proxy))
    results.sort()
    return [proxy for _, _, _, proxy in results]


def _select_working_proxies(
    url: str,
    candidates: Sequence[str] | None = None,
    *,
    limit: int = 3,
) -> list[str]:
    global _PROXY_LIST_CACHE
    passed = _normalize_proxy_candidates(candidates)
    now = time.monotonic()
    with _PROXY_STATE_LOCK:
        sticky = _STICKY_PROXY
        cached_at, cached_list = _PROXY_LIST_CACHE
        active_cooldowns: dict[str, tuple[float, bool]] = {}
        for p, raw_entry in list(_PROXY_COOLDOWNS.items()):
            until, is_challenge = _cooldown_entry(raw_entry)
            if until <= now:
                _PROXY_COOLDOWNS.pop(p, None)
            else:
                active_cooldowns[p] = (until, is_challenge)

    if passed:
        with _PROXY_STATE_LOCK:
            _PROXY_LIST_CACHE = (now, list(passed))
        ordered_candidates = ([sticky] if sticky and sticky in passed else []) + passed
    else:
        remote_list = cached_list
        if not cached_list or now - cached_at >= PROXY_LIST_TTL_SECONDS:
            fetched = _fetch_remote_proxy_list()
            if fetched:
                remote_list = fetched
                with _PROXY_STATE_LOCK:
                    _PROXY_LIST_CACHE = (now, fetched)
        ordered_candidates = ([sticky] if sticky else []) + remote_list

    merged: list[str] = []
    seen: set[str] = set()
    for item in ordered_candidates:
        proxy = _validate_proxy(item)
        if proxy and proxy not in seen:
            seen.add(proxy)
            merged.append(proxy)
            if len(merged) >= PROXY_MAX_CANDIDATES:
                break

    if not merged:
        return []

    selected: list[str] = []
    selected_set: set[str] = set()
    active = [p for p in merged if p not in active_cooldowns]
    transient_cooled = [p for p in merged if p in active_cooldowns and not active_cooldowns[p][1]]
    for proxy in _probe_pool(active, url, sticky=sticky, tier=0):
        if proxy not in selected_set:
            selected_set.add(proxy)
            selected.append(proxy)
            if len(selected) >= limit:
                return selected
    if len(selected) < limit and transient_cooled:
        for proxy in _probe_pool(transient_cooled, url, sticky=sticky, tier=1):
            if proxy not in selected_set:
                selected_set.add(proxy)
                selected.append(proxy)
                if len(selected) >= limit:
                    return selected

    return selected[:limit]


def _wait_devtools(timeout: float = 40, *, debug_port: int = DEBUG_PORT) -> None:
    url = f"http://127.0.0.1:{debug_port}/json/version"
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                json.loads(resp.read().decode())
                return
        except Exception as exc:
            last = str(exc)
            time.sleep(0.4)
    raise RuntimeError(f"devtools not ready: {last}")


def _stop_driver_service(service: Any) -> None:
    process = getattr(service, "process", None)
    if process is None:
        return
    try:
        process.terminate()
        process.wait(timeout=2)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass
    service.process = None


def _attach(
    timeout: float = 30, *, proxied: bool = False, debug_port: int = DEBUG_PORT
) -> webdriver.Remote:
    from selenium.webdriver.remote.client_config import ClientConfig
    from selenium.webdriver.remote.remote_connection import RemoteConnection

    # Configure the connection before NEW_SESSION. Calling the deprecated
    # class-level set_timeout before a connection exists fails on recent
    # Selenium; setting it after Chrome() leaves session startup unbounded.
    opts = Options()
    opts.debugger_address = f"127.0.0.1:{debug_port}"
    opts.set_capability("goog:loggingPrefs", {"performance": "ALL", "browser": "ALL"})
    service = Service(CHROMEDRIVER)
    watchdog = threading.Timer(timeout, _stop_driver_service, args=(service,))
    watchdog.daemon = True
    watchdog.start()
    try:
        service.start()
        # The wire timeout must exceed the 20-second (or 30-second proxied) page-load
        # limit, allowing ChromeDriver to return its own bounded error instead of
        # losing the local command response. The startup watchdog still bounds NEW_SESSION.
        config = ClientConfig(
            remote_server_addr=service.service_url,
            keep_alive=False,
            timeout=max(DRIVER_HTTP_TIMEOUT, 38 if proxied else DRIVER_HTTP_TIMEOUT),
        )
        connection = RemoteConnection(client_config=config)
        driver = webdriver.Remote(command_executor=connection, options=opts)
        driver._ydmap_service = service
        driver._ydmap_client_config = config
        driver.set_page_load_timeout(30 if proxied else 20)
        driver.set_script_timeout(12 if proxied else 8)
        return driver
    except Exception:
        _stop_driver_service(service)
        raise
    finally:
        watchdog.cancel()


def _stop(proc: subprocess.Popen[Any], driver: webdriver.Remote | None) -> None:
    if driver is not None:
        config = getattr(driver, "_ydmap_client_config", None)
        if config is not None:
            config.timeout = DRIVER_CLEANUP_TIMEOUT
        try:
            # Closing our own final tab lets Chromium flush its profile before
            # the fallback process termination. Remote-attached quit alone need
            # not close the independently launched browser.
            driver.close()
        except Exception:
            pass
        try:
            driver.quit()
        except Exception:
            pass
        _stop_driver_service(getattr(driver, "_ydmap_service", None))
    try:
        try:
            proc.wait(timeout=5)
            return
        except Exception:
            pass
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
    finally:
        tmpdir = getattr(proc, "_ydmap_tmpdir", None)
        if isinstance(tmpdir, Path):
            _remove_chromium_tmpdir(tmpdir)


def _extract_day(driver: webdriver.Remote, *, source_evidence: bool = False) -> dict[str, Any]:
    payload = driver.execute_script(EXTRACT_DAY_JS, source_evidence)
    return payload if isinstance(payload, dict) else {}


def _utf8_prefix(value: str, limit: int) -> str:
    return value.encode("utf-8")[: max(0, limit)].decode("utf-8", errors="ignore")


def _regexp_end(source: str, start: int) -> int | None:
    index = start + 1
    in_class = False
    while index < len(source) and source[index] not in "\r\n":
        if source[index] == "\\":
            index += 2
            continue
        if source[index] == "[":
            in_class = True
        elif source[index] == "]":
            in_class = False
        elif source[index] == "/" and not in_class:
            index += 1
            while index < len(source) and source[index] in "dgimsuvy":
                index += 1
            return index
        index += 1
    return None


def _literal_end(source: str, start: int, *, template: bool = False, depth: int = 0) -> int:
    """Skip literal contents, including nested template expressions, without executing JS."""
    if depth > 16:
        return len(source)
    quote = source[start]
    index = start + 1
    braces = 0
    while index < len(source):
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if template and not braces and source.startswith("${", index):
            braces = 1
            index += 2
            continue
        if template and braces:
            if char in "\"'`":
                index = _literal_end(source, index, template=char == "`", depth=depth + 1)
                continue
            if source.startswith("//", index):
                end = source.find("\n", index + 2)
                index = len(source) if end < 0 else end + 1
                continue
            if source.startswith("/*", index):
                end = source.find("*/", index + 2)
                index = len(source) if end < 0 else end + 2
                continue
            if char == "/":
                regex_end = _regexp_end(source, index)
                if regex_end is not None:
                    index = regex_end
                    continue
            if char == "{":
                braces += 1
            elif char == "}":
                braces -= 1
            index += 1
            continue
        if char == quote:
            return index + 1
        index += 1
    return len(source)


def _sanitize_function_source(source: str) -> tuple[str, bool, bool]:
    """Keep reviewable static code, with no arbitrary literal/comment contents."""
    output: list[str] = []
    index = 0
    redacted = False
    incomplete = False
    while index < len(source):
        char = source[index]
        if source.startswith(("//", "/*"), index):
            block = source[index + 1] == "*"
            end = source.find("*/" if block else "\n", index + 2)
            index = len(source) if end < 0 else end + (2 if block else 1)
            output.append(" ")
            redacted = True
        elif char in "\"'`":
            end = _literal_end(source, index, template=char == "`")
            raw = source[index + 1 : max(index + 1, end - 1)]
            closed = end > index + 1 and source[end - 1] == char
            allowed = (
                char != "`"
                and closed
                and "\\" not in raw
                and (raw in SOURCE_LITERAL_ALLOWLIST or re.fullmatch(r"\d{1,3}", raw) is not None)
            )
            value = raw if allowed else "[redacted template]" if char == "`" else "[redacted]"
            output.append(json.dumps(value, ensure_ascii=False))
            redacted |= not allowed
            incomplete |= not closed
            index = end
        elif char == "/":
            # Conservatively omit regexp contents. An ambiguous division tail
            # may be omitted too; that is reported as incomplete, never inferred.
            regex_end = _regexp_end(source, index)
            closed = regex_end is not None
            index = regex_end if regex_end is not None else len(source)
            output.append('"[redacted regex]"')
            redacted = True
            incomplete |= not closed
        elif char.isascii() and (char.isalpha() or char in "_$"):
            match = re.match(r"[A-Za-z_$][A-Za-z0-9_$]*", source[index:])
            assert match is not None
            word = match[0]
            output.append(word if len(word) <= 64 else "redactedIdentifier")
            redacted |= len(word) > 64
            index += len(word)
        elif char.isascii() and char.isdigit():
            match = re.match(
                r"(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", source[index:]
            )
            assert match is not None
            number = match[0]
            output.append(number if len(number) <= 6 else "0")
            redacted |= len(number) > 6
            index += len(number)
        else:
            if ord(char) >= 32 or char in "\n\r\t":
                output.append(char)
            else:
                redacted = True
            index += 1
    return "".join(output), redacted, incomplete


def _source_evidence(raw: dict[str, Any], label: str, budget: dict[str, Any]) -> dict[str, Any]:
    """Bound and sanitize optional diagnostics before any HTTP response is built."""
    result = {
        key: raw[key]
        for key in (
            "schema_version",
            "bookability_verified",
            "source_cell_count",
            "matched_cell_count",
            "unmatched_cell_count",
            "coverage_complete",
            "component_scan_truncated",
            "source_truncated",
        )
    }
    result["bookability_verified"] = False
    result["components"] = raw.get("components", [])[:16]
    result["methods"] = []
    for record in raw.get("methods", [])[:24]:
        if record.get("name") not in SOURCE_METHODS or record.get("kind") not in {
            "method",
            "computed",
        }:
            continue
        source, redacted, incomplete = _sanitize_function_source(str(record.get("source") or ""))
        canonical = _utf8_prefix(source, SOURCE_METHOD_BYTES)
        truncated = bool(record.get("truncated")) or incomplete or canonical != source
        full_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        reused = (record["name"], full_hash) in budget["seen"]
        emitted = "" if reused else _utf8_prefix(canonical, budget["remaining"])
        if not reused:
            truncated |= emitted != canonical
            full_hash = hashlib.sha256(emitted.encode("utf-8")).hexdigest()
            budget["seen"].add((record["name"], full_hash))
            budget["remaining"] -= len(emitted.encode("utf-8"))
        result["source_truncated"] |= truncated
        result["methods"].append(
            {
                "component_indices": record["component_indices"][:16],
                "name": record["name"],
                "kind": record["kind"],
                "sha256": full_hash,
                "source": emitted,
                "original_bytes": record["original_bytes"],
                "emitted_bytes": len(emitted.encode("utf-8")),
                "truncated": truncated,
                "redacted": redacted,
                "reused": reused,
            }
        )
    result["samples"] = []
    for sample in raw.get("samples", [])[:2]:
        online = sample.get("online_booking")
        safe_online = (
            online is None
            or type(online) is bool
            or (type(online) in (int, float) and -1000 <= online <= 1000)
            or (
                isinstance(online, str)
                and (
                    online in SOURCE_ONLINE_ENUMS
                    or re.fullmatch(r"-?\d{1,3}(?:\.\d{1,3})?", online)
                )
            )
        )
        if not all(isinstance(sample.get(key), str) for key in ("court", "start", "end")):
            continue
        if not re.fullmatch(r"[\w\u3400-\u9fff ·.()（）-]{1,120}", sample["court"]):
            continue
        if not all(re.fullmatch(r"\d{2}:\d{2}", sample[key]) for key in ("start", "end")):
            continue
        result["samples"].append(
            {
                key: bool(sample.get(key))
                for key in ("included", "expired", "order_no_book", "has_order", "has_price")
            }
            | {
                "court": _prefixed_court_name(label, sample["court"]),
                "start": sample["start"],
                "end": sample["end"],
                "known_classes": sorted(set(sample.get("known_classes", [])) & SOURCE_CLASSES),
                "online_booking": online if safe_online else None,
                "online_booking_redacted": bool(sample.get("online_booking_redacted"))
                or not safe_online,
            }
        )
    return result


class VenueIdentity(TypedDict):
    host: str
    sales_id: str
    sales_item_id: str
    label: str


def _snapshot_issue(
    payload: dict[str, Any],
    *,
    host: str,
    sales_id: str,
    sales_item_id: str,
    label: str,
    expected_date: str | None = None,
    previous: dict[str, Any] | None = None,
) -> str | None:
    if payload.get("captcha"):
        return "captcha"
    if payload.get("accessError"):
        return str(payload["accessError"])
    if (
        not payload.get("ready")
        or type(payload.get("cellCount")) is not int
        or payload["cellCount"] < 1
    ):
        return "schedule_not_ready"
    if payload.get("pageHost") != host:
        return "venue_host_mismatch"
    if payload.get("selectedSalesId") != sales_id or payload.get("sourceSalesId") != sales_id:
        return "venue_id_mismatch"
    if (
        payload.get("selectedProduct") != sales_item_id
        or payload.get("sourceProduct") != sales_item_id
    ):
        return "product_id_mismatch"
    product_name = payload.get("productName")
    if not isinstance(product_name, str) or not product_name or not payload.get("productInCatalog"):
        return "product_name_unverified"
    if label and label not in product_name:
        return "product_name_mismatch"
    selected = payload.get("selectedDate")
    if not selected or selected != payload.get("queryDate"):
        return "date_identity_mismatch"
    if expected_date is not None and selected != expected_date:
        return "date_not_selected"
    if payload.get("loadingCounter") != 0:
        return "schedule_loading"
    generation = payload.get("loadGeneration")
    version = payload.get("dataVersion")
    if (
        type(generation) is not int
        or generation < 1
        or not isinstance(version, dict)
        or any(
            type(version.get(key)) is not int or version[key] < 1 for key in ("platforms", "orders")
        )
    ):
        return "source_identity_unavailable"
    if previous is not None:
        old = previous.get("dataVersion") or {}
        # Both public data arrays must have been replaced by a new successful
        # generation. A changed selected tab or changed availability signature
        # alone does not prove that the response belongs to that date.
        # A product switch can mount a new table with a fresh generation counter.
        # Both actual source arrays must still be new; a relabelled old table fails.
        product_changed = isinstance(previous.get("sourceProduct"), str) and (
            payload.get("sourceProduct") != previous["sourceProduct"]
        )
        if (not product_changed and generation <= previous.get("loadGeneration", 0)) or any(
            version[key] == old.get(key) for key in ("platforms", "orders")
        ):
            return "source_not_refreshed"
    names = payload.get("courtNames")
    courts = payload.get("courts")
    if (
        not isinstance(names, list)
        or not names
        or any(not isinstance(name, str) or not name.strip() for name in names)
        or not isinstance(courts, dict)
        or not set(courts).issubset(names)
    ):
        return "court_identity_unavailable"
    if label and any(
        other in name for name in names for other in ("室外", "室内", "风雨") if other != label
    ):
        return "court_group_mismatch"
    return None


def _wait_for_schedule(
    driver: webdriver.Remote,
    timeout: float = 45,
    *,
    deadline: float | None = None,
    phase: str = "initial_schedule",
    **identity: Any,
) -> dict[str, Any]:
    end = (
        min(time.monotonic() + timeout, deadline)
        if deadline is not None
        else time.monotonic() + timeout
    )
    last: dict[str, Any] = {}
    issue: str | None = "schedule_not_ready"
    while time.monotonic() < end:
        last = _extract_day(driver)
        issue = _snapshot_issue(last, **identity)
        if issue is None:
            return last
        if issue in {"captcha", "rate_limited", "login_required"}:
            return {
                **last,
                "accessDiagnostics": _access_diagnostics(driver),
                "ready": False,
                "error": issue,
                "failurePhase": phase,
                "requestedProduct": identity.get("sales_item_id"),
            }
        time.sleep(min(1.0, max(0.0, end - time.monotonic())))
    # Never return a ready stale snapshot when the date switch timed out.
    diagnostics = _access_diagnostics(driver)
    error = issue or "schedule_timeout"
    if error == "schedule_not_ready" and diagnostics.get("lastOrderStatus") == 401:
        error = "login_required"
    return {
        **last,
        "accessDiagnostics": diagnostics,
        "ready": False,
        "error": error,
        "failurePhase": phase,
        "requestedProduct": identity.get("sales_item_id"),
    }


def _remaining(deadline: float, maximum: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("scrape_deadline_exceeded")
    return min(remaining, maximum)


ACCESS_DIAGNOSTIC_JS = r"""
// Export counts only, never page text, URLs, attributes or challenge material.
const visible = el => el.getClientRects().length &&
  getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
const roots = [...document.querySelectorAll('.waf-nc-mask, #WAF_NC_WRAPPER')].filter(visible);
const inside = selector => [...new Set(roots.flatMap(root => [...root.querySelectorAll(selector)]))];
const frames = inside('iframe');
const first = {
  documentHidden: Number(document.hidden),
  documentFocused: Number(document.hasFocus()),
  appRootPresent: Number(!!document.querySelector('#app')),
  vueRootPresent: Number(!!document.querySelector('#app')?.__vue__),
  scriptReferences: document.scripts.length,
  maskRoots: roots.length,
  maskChildren: roots.reduce((n, root) => n + root.children.length, 0),
  semanticHandles: inside('[role="slider"], [aria-label="滑块"]').filter(visible).length,
  legacyHandles: inside('.nc_iconfont.btn_slide, [id$="_n1z"]').filter(visible).length,
  frames: frames.length,
  accessibleFrames: frames.filter(frame => {try {return !!frame.contentDocument;} catch (_) {return false;}}).length,
  verificationScripts: [...document.scripts].filter(script => /(?:captcha|nocaptcha|awsc|\/nc\/|waf)/i.test(script.src)).length
};
// Allow asynchronous challenge rendering to settle without another navigation,
// request replay, or interaction. WebDriver's eight-second script limit applies.
return new Promise(resolve => setTimeout(() => resolve({...first,
  settledLegacyHandles: inside('.nc_iconfont.btn_slide, [id$="_n1z"]').filter(visible).length,
  settledSemanticHandles: inside('[role="slider"], [aria-label="滑块"]').filter(visible).length,
  settledFrames: inside('iframe').length,
  settledMaskChildren: roots.reduce((n, root) => n + root.children.length, 0)
}), 3000));
"""


def _access_diagnostics(driver: webdriver.Remote) -> dict[str, int]:
    """Summarize passive browser evidence locally; raw logs never leave the Pi."""
    counts: dict[str, int] = {}
    try:
        ui = driver.execute_script(ACCESS_DIAGNOSTIC_JS)
        if isinstance(ui, dict):
            for key in (
                "documentHidden",
                "documentFocused",
                "appRootPresent",
                "vueRootPresent",
                "scriptReferences",
                "maskRoots",
                "maskChildren",
                "semanticHandles",
                "legacyHandles",
                "frames",
                "accessibleFrames",
                "verificationScripts",
                "settledLegacyHandles",
                "settledSemanticHandles",
                "settledFrames",
                "settledMaskChildren",
            ):
                if type(ui.get(key)) is int and 0 <= ui[key] <= 10000:
                    counts[key] = ui[key]
    except Exception:
        pass

    def increment(key: str) -> None:
        counts[key] = min(counts.get(key, 0) + 1, 10000)

    try:
        # Generic Remote has no Chromium get_log helper in Selenium 4.46.
        # Use the same wire command as ChromiumDriver, without changing sessions.
        events = driver.execute("getLog", {"type": "performance"})["value"]
        counts["performanceLogEntries"] = min(len(events), 10000)
        requests: dict[str, str] = {}
        hosts: dict[str, str] = {}
        for entry in events:
            message = json.loads(entry["message"])["message"]
            params = message.get("params", {})
            method = message.get("method")
            if method == "Network.requestWillBeSent":
                path = urlparse(params.get("request", {}).get("url", "")).path
                requests[params.get("requestId", "")] = (
                    "order" if path.endswith("/getVenueOrderList") else "other"
                )
                host = urlparse(params.get("request", {}).get("url", "")).hostname or ""
                hosts[params.get("requestId", "")] = (
                    "aliyunCdnFailures"
                    if host == "alicdn.com" or host.endswith(".alicdn.com")
                    else "ydmapFailures"
                    if host == "ydmap.cn" or host.endswith(".ydmap.cn")
                    else "otherHostFailures"
                )
            elif method == "Network.responseReceived":
                response = params.get("response", {})
                path = urlparse(response.get("url", "")).path
                mime = response.get("mimeType", "")
                status = response.get("status", 0)
                if isinstance(status, int | float) and status >= 400:
                    increment("httpErrors")
                    if params.get("type") == "Document":
                        increment("documentHttpErrors")
                    if path.endswith("/favicon.ico"):
                        increment("faviconHttpErrors")
                endpoint = path.rsplit("/", 1)[-1]
                api = {
                    "getSalesItemList": "catalog",
                    "getVenueCalendarList": "calendar",
                    "getSportVenueConfig": "config",
                }.get(endpoint)
                if api:
                    increment(
                        api
                        + (
                            "HtmlResponses"
                            if mime == "text/html"
                            else "JsonResponses"
                            if "json" in mime
                            else "OtherResponses"
                        )
                    )
                if path.endswith("/getVenueOrderList"):
                    increment(
                        "orderHtmlResponses"
                        if mime == "text/html"
                        else "orderJsonResponses"
                        if "json" in mime
                        else "orderOtherResponses"
                    )
                    status = response.get("status")
                    if type(status) is int and 100 <= status <= 599:
                        counts["lastOrderStatus"] = status
                if params.get("type") == "Script":
                    increment("scriptResponses")
                    if mime == "text/html":
                        increment("scriptHtmlResponses")
                    if response.get("status", 0) >= 400:
                        increment("scriptHttpErrors")
            elif method == "Network.loadingFailed":
                increment(hosts.get(params.get("requestId", ""), "otherHostFailures"))
                increment(
                    "orderFailures"
                    if requests.get(params.get("requestId")) == "order"
                    else "scriptFailures"
                    if params.get("type") == "Script"
                    else "otherFailures"
                )
                error = params.get("errorText", "")
                if "CERT" in error or "SSL" in error:
                    increment("tlsFailures")
                elif "NAME_NOT_RESOLVED" in error:
                    increment("dnsFailures")
                if params.get("blockedReason"):
                    increment("blockedFailures")
    except Exception:
        counts["performanceLogUnavailable"] = 1
    try:
        browser_events = driver.execute("getLog", {"type": "browser"})["value"]
        counts["browserLogEntries"] = min(len(browser_events), 10000)
        for entry in browser_events:
            message = entry.get("message", "")
            if "Content Security Policy" in message or "Content-Security-Policy" in message:
                increment("cspErrors")
            if "ReferenceError" in message:
                increment("referenceErrors")
            if "TypeError" in message:
                increment("typeErrors")
            if "SyntaxError" in message:
                increment("syntaxErrors")
            if "MIME type" in message:
                increment("mimeTypeErrors")
            http_error = re.search(r"status of (401|403|404|429|500|502|503)\b", message)
            if http_error:
                increment("consoleHttp" + http_error[1] + "Errors")
            if "ERR_CERT" in message or "ERR_SSL" in message:
                increment("consoleTlsErrors")
            if "ERR_NAME_NOT_RESOLVED" in message:
                increment("consoleDnsErrors")
            if "unsafe-eval" in message:
                increment("evalBlockedErrors")
            if "Failed to load resource" in message:
                increment("resourceLoadErrors")
    except Exception:
        counts["browserLogUnavailable"] = 1
    return counts


def _prefixed_court_name(label: str, court: str) -> str:
    """Disambiguate courts whose raw name omits its venue group."""
    name = str(court).strip()
    if not label or not name or label in name:
        return name
    return f"{label}{name}"


def _browser_environment(driver: webdriver.Remote) -> dict[str, Any]:
    capabilities = getattr(driver, "capabilities", {})
    if not isinstance(capabilities, dict):
        return {}
    browser = capabilities.get("browserVersion")
    if not isinstance(browser, str) or not re.fullmatch(r"\d{1,4}(?:\.\d{1,6}){1,3}", browser):
        return {}
    result: dict[str, Any] = {
        "browserVersion": browser,
        "userAgentOverrideEnabled": False,
        "profileResetBeforeScrape": False,
    }
    chrome = capabilities.get("chrome")
    driver_value = chrome.get("chromedriverVersion") if isinstance(chrome, dict) else None
    if isinstance(driver_value, str):
        version = driver_value.split(" ", 1)[0]
        if re.fullmatch(r"\d{1,4}(?:\.\d{1,6}){1,3}", version):
            result["driverVersion"] = version
            result["driverMajorMatchesBrowser"] = version.split(".")[0] == browser.split(".")[0]
    return result


def _capture_failure_ui(driver: webdriver.Remote, venue: str) -> dict[str, Any] | None:
    """Explicit manual preflight only; capture our public page, never credentials."""
    if os.environ.get("YDMAP_CAPTURE_BROWSER_UI") != "1":
        return None
    config = getattr(driver, "_ydmap_client_config", None)
    previous = getattr(config, "timeout", None)
    try:
        if config is not None:
            config.timeout = DRIVER_CLEANUP_TIMEOUT
        sensitive = driver.execute_script(r"""
const text = document.body?.innerText || '';
return /[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}/i.test(text) ||
  /\b1[3-9]\d{9}\b/.test(text) ||
  /\b(?:\d{1,3}\.){3}\d{1,3}\b/.test(text) ||
  /(?:[0-9a-f]{0,4}:){3,7}[0-9a-f]{0,4}|\b[0-9a-f]{1,4}::[0-9a-f]+\b/i.test(text) ||
  /扫码登录|扫码授权|扫描二维码.{0,12}登录|scan.{0,20}(?:login|log in|sign in)/i.test(text) ||
  [...document.querySelectorAll('input[type=email],input[type=password],input[type=tel]')]
    .some(input => !!input.value);
""")
        if sensitive is not False:
            return None
        png = driver.get_screenshot_as_png()
        if not isinstance(png, bytes) or not 24 <= len(png) <= UI_CAPTURE_MAX_BYTES:
            return None
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        encoded = base64.b64encode(png).decode("ascii")
        return {
            "venue": venue,
            "mime_type": "image/png",
            "sha256": hashlib.sha256(png).hexdigest(),
            "chunks": [encoded[offset : offset + 4096] for offset in range(0, len(encoded), 4096)],
        }
    except Exception:
        return None
    finally:
        if config is not None:
            config.timeout = previous


def _stop_with_error(
    *,
    error: str,
    venue: str,
    payload: dict[str, Any] | None = None,
    captcha: bool = False,
) -> dict[str, Any]:
    observed = payload or {}
    result = {
        "schema_version": SCHEMA_VERSION,
        "venue": venue,
        "ok": False,
        "captcha": captcha,
        "error": error,
        # A partial group/date result must never become an observation.
        "days": [],
        "diagnostics": {
            key: observed.get(key)
            for key in (
                "pageHost",
                "selectedDate",
                "queryDate",
                "selectedSalesId",
                "sourceSalesId",
                "selectedProduct",
                "sourceProduct",
                "productName",
                "productNameField",
                "productInCatalog",
                "loadingCounter",
                "loadGeneration",
                "dataVersion",
                "courtNames",
                "cellCount",
                "challengeText",
                "challengeMaskVisible",
                "documentComplete",
                "scheduleComponentPresent",
                "failurePhase",
                "requestedProduct",
                "accessDiagnostics",
            )
            if key in observed
        },
    }
    if isinstance(observed.get("diagnostic_ui"), dict):
        result["diagnostic_ui"] = observed["diagnostic_ui"]
    return result


def _days_payload(
    days: dict[str, dict[str, list[list[str]]]],
    names: dict[str, list[str]],
    evidence: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    return [
        {
            "date": booking_date,
            "courts": days[booking_date],
            "court_names": names.get(booking_date) or [],
            "groups": evidence.get(booking_date) or [],
        }
        for booking_date in sorted(days)
    ]


def _scrape_available_slots(
    venue: str,
    days: int,
    *,
    source_evidence: bool,
    runtime: dict[str, Any] | None = None,
    proxy: str | None = None,
    budget_seconds: float = 135,
    account_id: str | None = None,
) -> dict[str, Any]:
    groups = VENUE_GROUPS.get(venue)
    if not groups:
        return _stop_with_error(error=f"unknown_venue:{venue}", venue=venue)
    days = min(max(days, 1), 7)
    # Reserve driver/browser cleanup time inside the caller's 240-second limit.
    budget = min(SCRAPE_TIMEOUT, budget_seconds)
    deadline = time.monotonic() + budget - 30
    today = datetime.now(SHANGHAI).date()
    requested = [(today + timedelta(days=offset)).isoformat() for offset in range(days)]
    proc = None
    driver = None
    collected: dict[str, dict[str, list[list[str]]]] = {}
    court_names: dict[str, list[str]] = {}
    evidence: dict[str, list[dict[str, Any]]] = {}
    source_budget: dict[str, Any] = {"remaining": SOURCE_TOTAL_BYTES, "seen": set()}
    phase = "browser_start"
    requested_product = parse_qs(urlparse(groups[0][2]).query)["salesItemId"][0]
    # A larger local wire timeout must never extend the complete scrape budget.
    # Kill only this scrape's current driver if a renderer stops answering;
    # the reserved thirty seconds remain available for browser cleanup.
    watchdog = threading.Timer(
        max(0, deadline - time.monotonic()),
        lambda: _stop_driver_service(getattr(driver, "_ydmap_service", None)),
    )
    watchdog.daemon = True
    watchdog.start()
    try:
        for index, (key, label, url) in enumerate(groups):
            requested_product = parse_qs(urlparse(url).query)["salesItemId"][0]
            if proc is not None:
                _stop(proc, driver)
                proc = None
                driver = None
            phase = "browser_start"
            _remaining(deadline, 20)
            # A fixed private profile belongs to this venue origin across polls.
            # Each source opens its supported URL natively, like Dashah;
            # no cross-product browser/app state or product-tab click is reused.
            profile = (
                _venue_profile(venue, key, account_id=account_id)
                if account_id is not None
                else _venue_profile(venue, key)
            )
            debug_port = (
                BAOTI_DEBUG_PORT
                if venue in BAOTI_VENUES
                else FTTY_DEBUG_PORT
                if venue in FTTY_VENUES
                else DEBUG_PORT
            )
            proxied = proxy is not None
            if debug_port != DEBUG_PORT:
                _cleanup_stale_browser(profile, debug_port=debug_port)
                proc = _start_chromium(url, profile=profile, proxy=proxy, debug_port=debug_port)
                _wait_devtools(timeout=_remaining(deadline, 40), debug_port=debug_port)
                time.sleep(_remaining(deadline, 4))
                phase = "browser_attach"
                driver = _attach(
                    timeout=_remaining(deadline, 30),
                    proxied=proxied,
                    debug_port=debug_port,
                )
            else:
                _cleanup_stale_browser(profile)
                proc = (
                    _start_chromium(url, profile=profile, proxy=proxy)
                    if proxy is not None
                    else _start_chromium(url, profile=profile)
                )
                _wait_devtools(timeout=_remaining(deadline, 40))
                time.sleep(_remaining(deadline, 4))
                phase = "browser_attach"
                driver = (
                    _attach(timeout=_remaining(deadline, 30), proxied=True)
                    if proxy is not None
                    else _attach(timeout=_remaining(deadline, 30))
                )
            if runtime is not None:
                runtime.update(_browser_environment(driver))
            parsed = urlparse(url)
            identity: VenueIdentity = {
                "host": parsed.hostname or "",
                "sales_id": parsed.path.rsplit("/", 1)[-1],
                "sales_item_id": parse_qs(parsed.query)["salesItemId"][0],
                "label": label,
            }
            phase = "initial_schedule" if index == 0 else "product_navigation"
            payload = _wait_for_schedule(
                driver,
                timeout=35 if proxy is not None else 45,
                deadline=deadline,
                phase=phase,
                **identity,
            )
            if not payload.get("ready"):
                if source_evidence:
                    payload["diagnostic_ui"] = _capture_failure_ui(driver, venue)
                return _stop_with_error(
                    error=payload.get("error") or "schedule_not_ready",
                    venue=venue,
                    payload=payload,
                    captcha=bool(payload.get("captcha")),
                )
            initial_issue = _snapshot_issue(payload, **identity)
            if initial_issue:
                return _stop_with_error(error=initial_issue, venue=venue, payload=payload)
            order = list(requested)
            if payload["selectedDate"] == order[0]:
                if len(order) > 1:
                    order[0], order[1] = order[1], order[0]
                else:
                    alternatives = [
                        value for value in payload.get("availableDates", []) if value != order[0]
                    ]
                    if not alternatives:
                        return _stop_with_error(
                            error="refresh_date_unavailable", venue=venue, payload=payload
                        )
                    order.insert(0, alternatives[0])
            for booking_iso in order:
                phase = "date_selection"
                _remaining(deadline, 25)
                if booking_iso not in payload.get("availableDates", []):
                    return _stop_with_error(
                        error="requested_date_unavailable", venue=venue, payload=payload
                    )
                select_error = _select_date_tab(driver, venue, booking_iso)
                if select_error is not None:
                    return _stop_with_error(error=select_error, venue=venue)
                previous = payload
                phase = "refreshed_schedule"
                payload = _wait_for_schedule(
                    driver,
                    timeout=30 if venue in BAOTI_VENUES else 25,
                    deadline=deadline,
                    expected_date=booking_iso,
                    previous=previous,
                    phase=phase,
                    **identity,
                )
                if not payload.get("ready"):
                    if source_evidence:
                        payload["diagnostic_ui"] = _capture_failure_ui(driver, venue)
                    return _stop_with_error(
                        error=payload.get("error") or "schedule_not_ready",
                        venue=venue,
                        payload=payload,
                        captcha=bool(payload.get("captcha")),
                    )
                issue = _snapshot_issue(
                    payload, expected_date=booking_iso, previous=previous, **identity
                )
                if issue:
                    return _stop_with_error(error=issue, venue=venue, payload=payload)
                if booking_iso not in requested:
                    continue
                if source_evidence:
                    phase = "source_evidence"
                    _remaining(deadline, 10)
                    payload = _extract_day(driver, source_evidence=True)
                    issue = _snapshot_issue(
                        payload, expected_date=booking_iso, previous=previous, **identity
                    )
                    if issue:
                        return _stop_with_error(
                            error=issue,
                            venue=venue,
                            payload=payload,
                            captcha=bool(payload.get("captcha")),
                        )
                    if not isinstance(payload.get("sourceEvidence"), dict):
                        return _stop_with_error(
                            error="source_identity_unavailable", venue=venue, payload=payload
                        )
                bucket = collected.setdefault(booking_iso, {})
                known = court_names.setdefault(booking_iso, [])
                group_names = [_prefixed_court_name(label, name) for name in payload["courtNames"]]
                for name in group_names:
                    if name not in known:
                        known.append(name)
                for court, ranges in payload["courts"].items():
                    name = _prefixed_court_name(label, str(court))
                    bucket[name] = ranges
                group = {
                    "key": key,
                    "sales_item_id": payload["sourceProduct"],
                    "source_sales_id": payload["sourceSalesId"],
                    "source_host": payload["pageHost"],
                    "product_name": payload["productName"],
                    "product_name_field": payload["productNameField"],
                    "source_date": payload["queryDate"],
                    "selected_date": payload["selectedDate"],
                    "court_names": group_names,
                    "cell_count": payload["cellCount"],
                    "load_generation": payload["loadGeneration"],
                    "data_version": payload["dataVersion"],
                    "freshness": "both_source_arrays_replaced_after_date_selection",
                }
                if source_evidence:
                    group["source_evidence"] = _source_evidence(
                        payload["sourceEvidence"], label, source_budget
                    )
                evidence.setdefault(booking_iso, []).append(group)
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "captcha": False,
            "venue": venue,
            "venue_name": VENUE_NAMES.get(venue, venue),
            "days": _days_payload(collected, court_names, evidence),
        }
    except Exception as exc:
        error = type(exc).__name__
        # Only our fixed JS sentinel codes may cross the browser exception boundary.
        # Never publish Selenium messages, stacks, URLs or page content.
        if error == "JavascriptException":
            for code in (
                "bookability_predicate_unavailable",
                "bookability_predicate_invalid",
                "bookability_product_type_unverified",
            ):
                if code in str(exc):
                    error = code
                    break
        observed: dict[str, Any] = {"failurePhase": phase, "requestedProduct": requested_product}
        if driver is not None and error in {
            "ReadTimeoutError",
            "MaxRetryError",
            "ProtocolError",
            "TimeoutException",
            "WebDriverException",
        }:
            # Passive local logs/UI only; do not repeat the failed source request
            # or interaction. Limit each diagnostic command and total lifetime.
            config = getattr(driver, "_ydmap_client_config", None)
            if config is not None:
                config.timeout = DRIVER_CLEANUP_TIMEOUT
            observed["accessDiagnostics"] = _access_diagnostics(driver)
        return _stop_with_error(error=error, venue=venue, payload=observed)
    finally:
        watchdog.cancel()
        if proc is not None:
            _stop(proc, driver)


def _scrape_ftty_with_failover(
    venue: str,
    days: int,
    *,
    source_evidence: bool = False,
    account: str | None = None,
) -> dict[str, Any]:
    if account is not None:
        validated = _valid_ftty_account_id(account)
        if validated is None:
            return _stop_with_error(error="invalid_account", venue=venue)
        _, reset_tokens = _load_ftty_accounts_config()
        with _FTTY_ACCOUNT_LOCK:
            _sync_ftty_account_resets_locked(reset_tokens)
        runtime: dict[str, Any] = {}
        result = _scrape_available_slots(
            venue,
            days,
            source_evidence=source_evidence,
            runtime=runtime,
            budget_seconds=FTTY_TOTAL_BUDGET_SECONDS,
            account_id=validated,
        )
        if runtime:
            result.setdefault("diagnostics", {}).update(runtime)
        if result.get("ok") is True:
            _mark_ftty_account_success(validated, venue=venue)
        else:
            err = str(result.get("error") or "")
            is_captcha = bool(result.get("captcha"))
            if err in FTTY_LOGIN_ERRORS:
                _mark_ftty_account_login_required(validated)
            elif is_captcha or err in FTTY_CHALLENGE_ERRORS:
                _mark_ftty_account_challenge(validated, error="captcha" if is_captcha else err)
            elif err not in FTTY_NON_ACCOUNT_ERRORS:
                _mark_ftty_account_transient_failure(validated, error=err or "scrape_failed")
        return _attach_ftty_diagnostics(result, account_id=validated, attempted=[validated])

    candidates = _select_ftty_candidates(venue)
    if not candidates:
        return _attach_ftty_diagnostics(
            _stop_with_error(error="all_ftty_accounts_unavailable", venue=venue),
            account_id=None,
            attempted=[],
        )

    started = time.monotonic()
    attempted: list[str] = []
    challenge_failures = 0
    transient_failures = 0
    last_result: dict[str, Any] | None = None
    last_account: str | None = None
    stopped_reason: str | None = None

    for index, account_id in enumerate(candidates):
        elapsed = time.monotonic() - started
        remaining = FTTY_TOTAL_BUDGET_SECONDS - elapsed
        if index > 0 and remaining < FTTY_MIN_FAILOVER_REMAINING_SECONDS:
            stopped_reason = "budget_exhausted"
            break
        has_more = index < len(candidates) - 1
        attempt_budget = (
            min(remaining, FTTY_ATTEMPT_BUDGET_SECONDS)
            if has_more
            else max(FTTY_MIN_FAILOVER_REMAINING_SECONDS, min(FTTY_TOTAL_BUDGET_SECONDS, remaining))
        )
        runtime = {}
        result = _scrape_available_slots(
            venue,
            days,
            source_evidence=source_evidence,
            runtime=runtime,
            budget_seconds=attempt_budget,
            account_id=account_id,
        )
        if runtime:
            result.setdefault("diagnostics", {}).update(runtime)
        attempted.append(account_id)
        last_account = account_id
        last_result = result
        if result.get("ok") is True:
            _mark_ftty_account_success(account_id, venue=venue, consume_from_bag=index > 0)
            return _attach_ftty_diagnostics(result, account_id=account_id, attempted=attempted)

        err = str(result.get("error") or "")
        is_captcha = bool(result.get("captcha"))
        if err in FTTY_NON_ACCOUNT_ERRORS:
            stopped_reason = "non_account_error"
            break
        if err in FTTY_LOGIN_ERRORS:
            _mark_ftty_account_login_required(account_id)
            continue
        if is_captcha or err in FTTY_CHALLENGE_ERRORS:
            _mark_ftty_account_challenge(account_id, error="captcha" if is_captcha else err)
            challenge_failures += 1
            if challenge_failures >= FTTY_MAX_CHALLENGE_ATTEMPTS_PER_REQUEST:
                stopped_reason = "suspected_ip_challenge"
                break
            continue
        _mark_ftty_account_transient_failure(account_id, error=err or "scrape_failed")
        transient_failures += 1
        if transient_failures >= FTTY_MAX_TRANSIENT_ATTEMPTS_PER_REQUEST:
            stopped_reason = "transient_limit_reached"
            break

    assert last_result is not None
    return _attach_ftty_diagnostics(
        last_result,
        account_id=last_account,
        attempted=attempted,
        failover_stopped_reason=stopped_reason,
    )


def scrape_available_slots(
    venue: str = DEFAULT_VENUE,
    days: int = DEFAULT_DAYS,
    *,
    source_evidence: bool = False,
    proxies: Sequence[str] | None = None,
    account: str | None = None,
) -> dict[str, Any]:
    if venue in FTTY_VENUES:
        return _scrape_ftty_with_failover(
            venue,
            days,
            source_evidence=source_evidence,
            account=account,
        )
    if venue not in BAOTI_VENUES:
        runtime: dict[str, Any] = {}
        result = _scrape_available_slots(
            venue, days, source_evidence=source_evidence, runtime=runtime
        )
        if runtime:
            result.setdefault("diagnostics", {}).update(runtime)
        return result

    groups = VENUE_GROUPS.get(venue)
    if not groups:
        return _stop_with_error(error=f"unknown_venue:{venue}", venue=venue)
    started = time.monotonic()
    direct_result: dict[str, Any] | None = None
    if not _baoti_direct_in_cooldown():
        runtime = {}
        direct_result = _scrape_available_slots(
            venue,
            days,
            source_evidence=source_evidence,
            runtime=runtime,
            proxy=None,
            budget_seconds=135,
        )
        if runtime:
            direct_result.setdefault("diagnostics", {}).update(runtime)
        if direct_result.get("ok") is True:
            direct_result.setdefault("diagnostics", {})["transport"] = "direct"
            return direct_result
        is_direct_challenge = (
            bool(direct_result.get("captcha")) or direct_result.get("error") == "rate_limited"
        )
        if not is_direct_challenge:
            direct_result.setdefault("diagnostics", {})["transport"] = "direct"
            return direct_result
        _mark_baoti_direct_challenge()
        if time.monotonic() - started >= 85.0:
            direct_result.setdefault("diagnostics", {}).update(
                {"transport": "direct", "proxyFallback": "budget_exhausted"}
            )
            return direct_result

    selected = _select_working_proxies(groups[0][2], proxies, limit=3)
    if not selected:
        if direct_result is not None:
            direct_result.setdefault("diagnostics", {}).update(
                {"transport": "direct", "proxyFallback": "unavailable"}
            )
            return direct_result
        return _stop_with_error(error="proxy_unavailable", venue=venue)

    last_result: dict[str, Any] | None = None
    for index, proxy in enumerate(selected):
        elapsed = time.monotonic() - started
        if index > 0 and elapsed >= 85.0:
            break
        remaining = max(45.0, min(110.0, 135.0 - elapsed))
        if index < len(selected) - 1:
            attempt_budget = min(remaining, 65.0 if index == 0 else 60.0)
        else:
            attempt_budget = remaining
        runtime = {}
        result = _scrape_available_slots(
            venue,
            days,
            source_evidence=source_evidence,
            runtime=runtime,
            proxy=proxy,
            budget_seconds=attempt_budget,
        )
        if runtime:
            result.setdefault("diagnostics", {}).update(runtime)
        result.setdefault("diagnostics", {})["transport"] = "proxy"
        if result.get("ok") is True:
            _mark_proxy_success(proxy)
            return result
        is_challenge = bool(result.get("captcha")) or result.get("error") == "rate_limited"
        _mark_proxy_failure(proxy, challenge=is_challenge)
        last_result = result
    assert last_result is not None
    return last_result


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        print(f"[dsh-ydmap] {format % args}")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "dsh_ydmap",
                    "protocolVersion": SCHEMA_VERSION,
                    "deploymentCommit": os.environ.get("YDMAP_DEPLOYMENT_COMMIT"),
                    "sourceSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                    "venues": sorted(VENUE_GROUPS),
                    "busy": SCRAPE_LOCK.locked(),
                    "baoti_busy": BAOTI_SCRAPE_LOCK.locked(),
                    "ftty_busy": FTTY_SCRAPE_LOCK.locked(),
                    "fttyAccounts": _ftty_accounts_summary(),
                },
            )
            return
        if parsed.path != "/inspect":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        query = parse_qs(parsed.query)
        venue = str((query.get("venue") or [DEFAULT_VENUE])[0]).strip() or DEFAULT_VENUE
        if venue not in VENUE_GROUPS or "verification" in query:
            self._send_json(400, _stop_with_error(error="unsupported_inspection", venue=venue))
            return
        account_id: str | None = None
        if "account" in query:
            if venue not in FTTY_VENUES or len(query["account"]) != 1:
                self._send_json(400, _stop_with_error(error="unsupported_inspection", venue=venue))
                return
            account_id = _valid_ftty_account_id(query["account"][0])
            if account_id is None:
                self._send_json(400, _stop_with_error(error="invalid_account", venue=venue))
                return
        try:
            days = int((query.get("days") or [str(DEFAULT_DAYS)])[0])
        except ValueError:
            days = DEFAULT_DAYS
        raw_proxies: list[str] = []
        for entry in query.get("proxies", []):
            raw_proxies.extend(part for part in entry.split(",") if part.strip())
        passed_proxies = _normalize_proxy_candidates(raw_proxies) if venue in BAOTI_VENUES else []
        lock = (
            BAOTI_SCRAPE_LOCK
            if venue in BAOTI_VENUES
            else FTTY_SCRAPE_LOCK
            if venue in FTTY_VENUES
            else SCRAPE_LOCK
        )
        if not lock.acquire(blocking=False):
            self._send_json(429, _stop_with_error(error="busy", venue=venue))
            return
        try:
            requested_evidence = query.get("evidence") == ["source-v1"]
            if passed_proxies:
                payload = scrape_available_slots(
                    venue,
                    days,
                    source_evidence=requested_evidence,
                    proxies=passed_proxies,
                )
            elif account_id is not None:
                payload = scrape_available_slots(
                    venue,
                    days,
                    source_evidence=requested_evidence,
                    account=account_id,
                )
            else:
                payload = scrape_available_slots(
                    venue,
                    days,
                    source_evidence=requested_evidence,
                )
            self._send_json(200 if payload.get("ok") else 503, payload)
        except Exception as exc:
            self._send_json(500, _stop_with_error(error=type(exc).__name__, venue=venue))
        finally:
            lock.release()


def _read_ftty_accounts_document() -> dict[str, Any]:
    path = _ftty_accounts_config_path()
    if path.is_symlink():
        raise ValueError("ftty-accounts.json must not be a symlink")
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("accounts"), list):
            return {"schema_version": 1, "accounts": list(raw["accounts"])}
    return {
        "schema_version": 1,
        "accounts": [{"id": FTTY_DEFAULT_ACCOUNT, "enabled": True}],
    }


def _write_ftty_accounts_document(document: dict[str, Any]) -> Path:
    base = PROFILE.resolve()
    if PROFILE.is_symlink() or not _is_allowed_profile_root(base):
        raise ValueError(
            "YDMAP_PROFILE must be a dedicated directory below /var/lib/pi-ydmap-scraper or /tmp"
        )
    PROFILE.mkdir(parents=True, mode=0o700, exist_ok=True)
    PROFILE.chmod(0o700)
    path = _ftty_accounts_config_path()
    if path.is_symlink():
        raise ValueError("ftty-accounts.json must not be a symlink")
    payload = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".ftty-accounts-", dir=PROFILE)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.chmod(0o600)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return path


def _mutate_ftty_account_entry(
    account_id: str,
    *,
    enabled: bool | None = None,
    bump_reset: bool = False,
    require_profile_dir: bool = False,
) -> dict[str, Any]:
    validated = _valid_ftty_account_id(account_id)
    if validated is None:
        raise ValueError(f"invalid account id: {account_id!r}")
    profile_dir = PROFILE / validated
    if profile_dir.is_symlink():
        raise ValueError(f"profile directory must not be a symlink: {profile_dir}")
    if require_profile_dir and not profile_dir.is_dir():
        raise FileNotFoundError(
            f"profile directory does not exist yet: {profile_dir} (run 'accounts login {validated}' first)"
        )
    doc = _read_ftty_accounts_document()
    accounts: list[dict[str, Any]] = [
        dict(item)
        for item in doc["accounts"]
        if isinstance(item, dict) and _valid_ftty_account_id(item.get("id")) is not None
    ]
    entry = next((item for item in accounts if item["id"] == validated), None)
    if entry is None:
        entry = {"id": validated, "enabled": bool(enabled) if enabled is not None else False}
        accounts.append(entry)
    elif enabled is not None:
        entry["enabled"] = enabled
    if bump_reset:
        entry["reset_at"] = datetime.now(UTC).isoformat()
    doc["accounts"] = accounts
    _write_ftty_accounts_document(doc)
    return doc


def _accounts_cli(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="server.py accounts",
        description="Manage local Chromium profiles for ftty.ydmap.cn multi-account rotation.",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="Show configured and live ftty account pool status.")
    login_p = sub.add_parser(
        "login", help="Open Chromium with an isolated profile for manual interactive login."
    )
    login_p.add_argument("account_id")
    login_p.add_argument("--venue", choices=sorted(FTTY_VENUES), default="xmty")
    verify_p = sub.add_parser(
        "verify", help="Run a read-only /inspect check against one ftty account."
    )
    verify_p.add_argument("account_id")
    verify_p.add_argument("--venue", choices=sorted(FTTY_VENUES), default="xmty")
    enable_p = sub.add_parser("enable", help="Enable an account in ftty-accounts.json.")
    enable_p.add_argument("account_id")
    enable_p.add_argument("--create-dir", action="store_true")
    disable_p = sub.add_parser("disable", help="Disable an account in ftty-accounts.json.")
    disable_p.add_argument("account_id")
    reset_p = sub.add_parser(
        "reset", help="Clear quarantine/cooldown for an account in the live service."
    )
    reset_p.add_argument("account_id")
    args = parser.parse_args(argv)

    if args.action == "status":
        config_doc = _read_ftty_accounts_document()
        live: dict[str, Any] | None = None
        try:
            with urllib.request.urlopen(
                f"http://{LISTEN_HOST}:{LISTEN_PORT}/healthz", timeout=5
            ) as resp:
                live = json.loads(resp.read().decode("utf-8")).get("fttyAccounts")
        except Exception as exc:
            live = {"unavailable": type(exc).__name__}
        print(
            json.dumps(
                {
                    "configPath": str(_ftty_accounts_config_path()),
                    "configured": config_doc["accounts"],
                    "live": live,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.action == "login":
        account_id = _valid_ftty_account_id(args.account_id)
        if account_id is None:
            raise SystemExit(f"invalid account id: {args.account_id!r}")
        profile = _venue_profile(args.venue, "", account_id=account_id)
        _cleanup_stale_browser(profile, debug_port=FTTY_LOGIN_DEBUG_PORT)
        url = FTTY_BOOKING_URLS[args.venue]
        print(
            f"[ftty-accounts] launching Chromium for '{account_id}' at {profile} -> {url}\n"
            "[ftty-accounts] sign in manually in the browser, verify the schedule loads, "
            "then close the browser window cleanly.",
            flush=True,
        )
        proc = _start_chromium(url, profile=profile, debug_port=FTTY_LOGIN_DEBUG_PORT)
        try:
            proc.wait()
        finally:
            tmpdir = getattr(proc, "_ydmap_tmpdir", None)
            if isinstance(tmpdir, Path):
                _remove_chromium_tmpdir(tmpdir)
        print(
            f"[ftty-accounts] browser closed. Next run:\n"
            f"  python3 {Path(__file__).resolve()} accounts verify {account_id}\n"
            f"  python3 {Path(__file__).resolve()} accounts enable {account_id}",
            flush=True,
        )
        return 0

    if args.action == "verify":
        account_id = _valid_ftty_account_id(args.account_id)
        if account_id is None:
            raise SystemExit(f"invalid account id: {args.account_id!r}")
        url = f"http://{LISTEN_HOST}:{LISTEN_PORT}/inspect?venue={args.venue}&days=2&account={account_id}"
        try:
            with urllib.request.urlopen(url, timeout=160) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode("utf-8"))
        summary = {
            "ok": payload.get("ok") is True,
            "venue": payload.get("venue"),
            "accountId": account_id,
            "error": payload.get("error"),
            "days": [
                {"date": d.get("date"), "courtCount": len(d.get("court_names") or [])}
                for d in (payload.get("days") or [])
                if isinstance(d, dict)
            ],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary["ok"] else 1

    if args.action == "enable":
        if args.create_dir:
            validated = _valid_ftty_account_id(args.account_id)
            if validated is None:
                raise SystemExit(f"invalid account id: {args.account_id!r}")
            profile = _venue_profile("xmty", "", account_id=validated)
            profile.mkdir(parents=True, mode=0o700, exist_ok=True)
            profile.chmod(0o700)
        doc = _mutate_ftty_account_entry(
            args.account_id,
            enabled=True,
            bump_reset=True,
            require_profile_dir=not args.create_dir,
        )
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0

    if args.action == "disable":
        doc = _mutate_ftty_account_entry(args.account_id, enabled=False)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0

    if args.action == "reset":
        doc = _mutate_ftty_account_entry(args.account_id, bump_reset=True)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0

    return 1


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "accounts":
        raise SystemExit(_accounts_cli(sys.argv[2:]))
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    print(f"[dsh-ydmap] listening on {LISTEN_HOST}:{LISTEN_PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
