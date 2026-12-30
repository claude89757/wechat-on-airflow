#!/usr/bin/env bash
set -euo pipefail

APPLY=false
TARGET_COMMIT=""
INSTALL_DIR="${WECHAT_BRIDGE_INSTALL_DIR:-/opt/wechat-on-airflow}"
VENV_DIR="${WECHAT_BRIDGE_VENV_DIR:-/opt/wechat-bridge-venv}"
ENV_FILE="${WECHAT_BRIDGE_ENV_FILE:-/etc/wechat-bridge/bridge.env}"
SERVICE_NAME="wechat-bridge.service"

usage() {
  cat <<'EOF'
Usage: scripts/install_wechat_bridge.sh --target-commit <full-sha> [--apply]

Read-only by default. Apply mode installs the exact Git commit into the existing
Android-host checkout, creates an isolated virtual environment, and enables
wechat-bridge.service. The environment file must already exist and stay
root-owned. This installer never sends WeChat messages.
EOF
}

fail() {
  printf 'wechat-bridge deploy: %s\n' "$*" >&2
  exit 1
}

while (($#)); do
  case "$1" in
    --apply)
      APPLY=true
      shift
      ;;
    --target-commit)
      (($# >= 2)) || fail "--target-commit requires a value"
      TARGET_COMMIT="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      fail "unknown argument: $1"
      ;;
  esac
done

[[ "$TARGET_COMMIT" =~ ^[0-9a-f]{40}$ ]] || fail "target commit must be a full SHA"
[[ -d "$INSTALL_DIR/.git" ]] || fail "install directory is not a Git checkout"
[[ -f "$ENV_FILE" ]] || fail "missing environment file"

current="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
printf 'install_dir=%s\ncurrent_commit=%s\ntarget_commit=%s\nenv_file_present=true\n' \
  "$INSTALL_DIR" "$current" "$TARGET_COMMIT"

if [[ "$APPLY" != true ]]; then
  printf 'dry_run=true\n'
  exit 0
fi

id wechat-sender >/dev/null 2>&1 || fail "wechat-sender account is required"
git -C "$INSTALL_DIR" fetch --force origin "$TARGET_COMMIT"
git -C "$INSTALL_DIR" checkout --detach "$TARGET_COMMIT"
python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/python" -m pip install --upgrade pip
(
  cd "$INSTALL_DIR"
  "$VENV_DIR/bin/python" -m pip install -e '.[sender]'
)
install -d -o wechat-sender -g wechat-sender -m 0700 /var/lib/wechat-bridge /var/lib/wechat-bridge/media
install -o root -g root -m 0644 \
  "$INSTALL_DIR/deploy/systemd/wechat-bridge.service" \
  /etc/systemd/system/wechat-bridge.service
systemctl daemon-reload
systemctl enable --now "$SERVICE_NAME"
systemctl --no-pager --full status "$SERVICE_NAME" || true
printf 'apply=true\n'
