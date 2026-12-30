#!/usr/bin/env bash
set -euo pipefail

APPLY=false
NO_START=false
TARGET_COMMIT=""
INSTALL_DIR="${WECHAT_BRIDGE_INSTALL_DIR:-/opt/wechat-bridge}"
RELEASES_DIR="${WECHAT_BRIDGE_RELEASES_DIR:-/opt/wechat-bridge-releases}"
SOURCE_DIR="${WECHAT_BRIDGE_SOURCE_DIR:-}"
SRC_CACHE="${WECHAT_BRIDGE_SRC_CACHE:-/opt/wechat-bridge-src}"
VENV_DIR="${WECHAT_BRIDGE_VENV_DIR:-/opt/wechat-bridge-venv}"
ENV_FILE="${WECHAT_BRIDGE_ENV_FILE:-/etc/wechat-bridge/bridge.env}"
REPO_URL="${WECHAT_BRIDGE_REPOSITORY_URL:-https://github.com/claude89757/wechat-on-airflow.git}"
SERVICE_NAME="wechat-bridge.service"
SENDER_LIVE_DIR="/opt/wechat-on-airflow"
UNIT_DEST="${WECHAT_BRIDGE_UNIT_DEST:-/etc/systemd/system/wechat-bridge.service}"

usage() {
  cat <<'EOF'
Usage: scripts/install_wechat_bridge.sh --target-commit <full-sha> [options]

Read-only by default. Dry-run does not require /etc/wechat-bridge/bridge.env.

Options:
  --apply                 Install the exact commit into an isolated release directory
  --no-start              With --apply, stage files without enabling or starting the service
  --target-commit SHA     Full 40-character Git commit
  --install-dir DIR       Prefix that holds the current symlink (default /opt/wechat-bridge)
  --releases-dir DIR      Isolated release root (default /opt/wechat-bridge-releases)
  --source-dir DIR        Existing Git checkout used only as a read-only archive source
  --venv-dir DIR          Dedicated virtualenv (default /opt/wechat-bridge-venv)
  --env-file FILE         Environment file (default /etc/wechat-bridge/bridge.env)

This installer never checks out, fetches, or mutates the live wechat-sender
directory /opt/wechat-on-airflow. It never sends WeChat messages.
EOF
}

fail() {
  printf 'wechat-bridge deploy: %s\n' "$*" >&2
  exit 1
}

abspath() {
  local path="$1"
  if command -v realpath >/dev/null 2>&1; then
    realpath -m "$path"
  else
    python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$path"
  fi
}

refuse_sender_path() {
  local label="$1"
  local path="$2"
  local resolved
  resolved="$(abspath "$path")"
  local sender
  sender="$(abspath "$SENDER_LIVE_DIR")"
  if [[ "$resolved" == "$sender" || "$resolved" == "$sender/"* ]]; then
    fail "$label must not use the live wechat-sender directory $SENDER_LIVE_DIR"
  fi
}

select_python() {
  local candidate
  for candidate in "${WECHAT_BRIDGE_PYTHON:-}" python3.11 python3.12 python3; do
    [[ -n "$candidate" ]] || continue
    if command -v "$candidate" >/dev/null 2>&1 &&
      "$candidate" -c 'import sys, venv; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
        >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  fail "Python 3.11 or newer with venv support is required"
}

render_unit() {
  local source_unit="$1"
  local dest_unit="$2"
  local current_dir="$INSTALL_DIR/current"
  sed \
    -e "s|^WorkingDirectory=.*|WorkingDirectory=${current_dir}|" \
    -e "s|^Environment=PYTHONPATH=.*|Environment=PYTHONPATH=${current_dir}|" \
    -e "s|^ExecStart=.*|ExecStart=${VENV_DIR}/bin/python -m wechat_bridge|" \
    -e "s|^ReadOnlyPaths=.*|ReadOnlyPaths=/etc/wechat-bridge ${INSTALL_DIR} ${RELEASES_DIR} ${VENV_DIR}|" \
    "$source_unit" >"$dest_unit"
}

while (($#)); do
  case "$1" in
    --apply)
      APPLY=true
      shift
      ;;
    --no-start)
      NO_START=true
      shift
      ;;
    --target-commit)
      (($# >= 2)) || fail "--target-commit requires a value"
      TARGET_COMMIT="$2"
      shift 2
      ;;
    --install-dir)
      (($# >= 2)) || fail "--install-dir requires a value"
      INSTALL_DIR="$2"
      shift 2
      ;;
    --releases-dir)
      (($# >= 2)) || fail "--releases-dir requires a value"
      RELEASES_DIR="$2"
      shift 2
      ;;
    --source-dir)
      (($# >= 2)) || fail "--source-dir requires a value"
      SOURCE_DIR="$2"
      shift 2
      ;;
    --venv-dir)
      (($# >= 2)) || fail "--venv-dir requires a value"
      VENV_DIR="$2"
      shift 2
      ;;
    --env-file)
      (($# >= 2)) || fail "--env-file requires a value"
      ENV_FILE="$2"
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
[[ "$NO_START" != true || "$APPLY" == true ]] || fail "--no-start requires --apply"

refuse_sender_path "install directory" "$INSTALL_DIR"
refuse_sender_path "releases directory" "$RELEASES_DIR"
refuse_sender_path "source cache" "$SRC_CACHE"
refuse_sender_path "virtualenv" "$VENV_DIR"
if [[ -n "$SOURCE_DIR" ]]; then
  refuse_sender_path "source directory" "$SOURCE_DIR"
fi

BRIDGE_PYTHON="$(select_python)"
PYTHON_VERSION="$("$BRIDGE_PYTHON" -c 'import sys; print("%s.%s.%s" % sys.version_info[:3])')"
CURRENT_LINK="$INSTALL_DIR/current"
RELEASE_DIR="$RELEASES_DIR/$TARGET_COMMIT"
ENV_PRESENT=false
[[ -f "$ENV_FILE" ]] && ENV_PRESENT=true
CURRENT_COMMIT=""
if [[ -L "$CURRENT_LINK" || -d "$CURRENT_LINK" ]]; then
  CURRENT_COMMIT="$(basename "$(abspath "$CURRENT_LINK")")"
fi

printf 'install_dir=%s\n' "$INSTALL_DIR"
printf 'releases_dir=%s\n' "$RELEASES_DIR"
printf 'release_dir=%s\n' "$RELEASE_DIR"
printf 'current_link=%s\n' "$CURRENT_LINK"
printf 'current_commit=%s\n' "${CURRENT_COMMIT:-none}"
printf 'target_commit=%s\n' "$TARGET_COMMIT"
printf 'venv_dir=%s\n' "$VENV_DIR"
printf 'python=%s\n' "$BRIDGE_PYTHON"
printf 'python_version=%s\n' "$PYTHON_VERSION"
printf 'env_file=%s\n' "$ENV_FILE"
printf 'env_file_present=%s\n' "$ENV_PRESENT"
printf 'sender_live_dir_untouched=%s\n' "$SENDER_LIVE_DIR"

if [[ "$APPLY" != true ]]; then
  printf 'dry_run=true\n'
  exit 0
fi

[[ "$(id -u)" == "0" ]] || fail "--apply must run as root"
id wechat-sender >/dev/null 2>&1 || fail "wechat-sender account is required"
if [[ "$NO_START" != true ]]; then
  [[ "$ENV_PRESENT" == true ]] || fail "missing environment file"
fi

archive_source=""
if [[ -n "$SOURCE_DIR" ]]; then
  [[ -d "$SOURCE_DIR/.git" || -f "$SOURCE_DIR/.git" ]] || fail "source directory is not a Git checkout"
  git -C "$SOURCE_DIR" cat-file -e "${TARGET_COMMIT}^{commit}" ||
    fail "target commit is not available from the source directory"
  archive_source="$SOURCE_DIR"
else
  if [[ ! -d "$SRC_CACHE/.git" ]]; then
    git clone --filter=blob:none --no-checkout "$REPO_URL" "$SRC_CACHE"
  fi
  if ! git -C "$SRC_CACHE" cat-file -e "${TARGET_COMMIT}^{commit}" 2>/dev/null; then
    fetched=false
    for attempt in 1 2 3; do
      if git -C "$SRC_CACHE" fetch --force origin "$TARGET_COMMIT"; then
        fetched=true
        break
      fi
      sleep "$((attempt * 5))"
    done
    [[ "$fetched" == true ]] || fail "Git fetch failed after 3 attempts"
  fi
  git -C "$SRC_CACHE" cat-file -e "${TARGET_COMMIT}^{commit}" ||
    fail "target commit is not available from the repository"
  archive_source="$SRC_CACHE"
fi

install -d -m 0755 "$RELEASES_DIR" "$INSTALL_DIR"
rm -rf "$RELEASE_DIR"
install -d -m 0755 "$RELEASE_DIR"
git -C "$archive_source" archive --format=tar "$TARGET_COMMIT" | tar -x -C "$RELEASE_DIR"
[[ -f "$RELEASE_DIR/wechat_bridge/requirements.txt" ]] ||
  fail "release is missing wechat_bridge/requirements.txt"
[[ -f "$RELEASE_DIR/deploy/systemd/wechat-bridge.service" ]] ||
  fail "release is missing wechat-bridge.service"

"$BRIDGE_PYTHON" -m venv "$VENV_DIR"
"$VENV_DIR/bin/python" -m pip install --upgrade pip
"$VENV_DIR/bin/python" -m pip install --requirement "$RELEASE_DIR/wechat_bridge/requirements.txt"
PYTHONPATH="$RELEASE_DIR" "$VENV_DIR/bin/python" -c \
  'import sys; assert sys.version_info >= (3, 11); import wechat_bridge, fastapi, requests, cryptography, PIL'

ln -sfn "$RELEASE_DIR" "$CURRENT_LINK"
PYTHONPATH="$RELEASE_DIR" "$VENV_DIR/bin/python" -m wechat_bridge.release_cleanup \
  --releases-dir "$RELEASES_DIR" \
  --current-link "$CURRENT_LINK" \
  --keep 2
install -d -o wechat-sender -g wechat-sender -m 0700 /var/lib/wechat-bridge /var/lib/wechat-bridge/media
install -d -o root -g root -m 0700 /etc/wechat-bridge
if [[ ! -f /etc/wechat-bridge/google-drive.json ]]; then
  install -o root -g root -m 0600 /dev/null /etc/wechat-bridge/google-drive.json
  printf '{}\n' >/etc/wechat-bridge/google-drive.json
fi

unit_tmp="$(mktemp)"
render_unit "$RELEASE_DIR/deploy/systemd/wechat-bridge.service" "$unit_tmp"
install -o root -g root -m 0644 "$unit_tmp" "$UNIT_DEST"
rm -f "$unit_tmp"

if [[ "$NO_START" == true ]]; then
  printf 'apply=true\n'
  printf 'started=false\n'
  exit 0
fi

systemctl daemon-reload
systemctl enable --now "$SERVICE_NAME"
systemctl --no-pager --full status "$SERVICE_NAME" || true
printf 'apply=true\n'
printf 'started=true\n'
