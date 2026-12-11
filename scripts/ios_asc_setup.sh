#!/usr/bin/env bash
# Reconcile Zacks Pro subscription group & SKUs in App Store Connect using `asc`.
# Read-only dry run by default; pass `--apply` after confirming ASC_APP_ID & credentials.
set -Eeuo pipefail

if [[ -z "${ASC_BYPASS_KEYCHAIN+x}" ]]; then
  export ASC_BYPASS_KEYCHAIN=1
fi

APPLY=false
APP_ID="${ASC_APP_ID:-}"
TERRITORIES="${ASC_TERRITORIES:-CHN}"
PRICE_TERRITORY="${ASC_PRICE_TERRITORY:-CHN}"
REVIEW_SCREENSHOT="${ASC_SUBSCRIPTION_SCREENSHOT:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply) APPLY=true; shift ;;
    --app) APP_ID="$2"; shift 2 ;;
    --territories) TERRITORIES="$2"; shift 2 ;;
    --review-screenshot) REVIEW_SCREENSHOT="$2"; shift 2 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$APP_ID" ]]; then
  echo "Usage: $0 --app <ASC_APP_ID> [--apply] [--territories CHN] [--review-screenshot path.png]" >&2
  exit 2
fi

run_cmd() {
  if [[ "$APPLY" == "true" ]]; then
    "$@"
  else
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  fi
}

setup_sku() {
  local ref_name="$1"
  local product_id="$2"
  local period="$3"
  local price="$4"
  local display_name="$5"
  local description="$6"

  local cmd=(
    asc subscriptions setup
    --app "$APP_ID"
    --group-reference-name "Zacks Pro"
    --group-display-name "Zacks Pro"
    --group-locale "zh-Hans"
    --reference-name "$ref_name"
    --product-id "$product_id"
    --subscription-period "$period"
    --price "$price"
    --price-territory "$PRICE_TERRITORY"
    --territories "$TERRITORIES"
    --locale "zh-Hans"
    --display-name "$display_name"
    --description "$description"
    --no-verify
  )
  if [[ -n "$REVIEW_SCREENSHOT" ]]; then
    cmd+=(--review-screenshot "$REVIEW_SCREENSHOT")
  fi
  run_cmd "${cmd[@]}"
}

setup_sku "Zacks Pro Monthly" "com.zacks.tennisalerts.pro.monthly" "ONE_MONTH" "15" \
  "月度 Pro" "每月自动续订，解锁 20 条长期盯场规则、专注模式穿透与实时小组件。"

setup_sku "Zacks Pro Quarterly" "com.zacks.tennisalerts.pro.quarterly" "THREE_MONTHS" "38" \
  "季度 Pro" "每 3 个月自动续订，解锁 20 条长期盯场规则、专注模式穿透与实时小组件。"

setup_sku "Zacks Pro Yearly" "com.zacks.tennisalerts.pro.yearly" "ONE_YEAR" "108" \
  "年度 Pro" "每年自动续订（折合 ¥9/月），解锁 20 条长期盯场规则、专注模式穿透与实时小组件。"

run_cmd asc subscriptions pricing summary --app "$APP_ID"

if [[ "$APPLY" == "false" ]]; then
  echo "Dry run complete. Re-run with --apply to reconcile subscriptions in App Store Connect."
fi
