#!/usr/bin/env bash
# Uninstall Avalon / RelayDesk macOS launchd LaunchAgent.
# Preserves user .relay state data by default unless --purge-data is explicitly passed.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"

export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/local/sbin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"

DEFAULT_STATE_DIR="${HOME}/Library/Application Support/Avalon/.relay"
STATE_DIR="${AVALON_STATE_DIR:-${DEFAULT_STATE_DIR}}"
LAUNCHD_LABEL="org.avalon.relaydesk"
PURGE_DATA=0
ASSUME_YES=0

usage() {
  cat <<'EOF'
Usage: ./scripts/uninstall_macos.sh [OPTIONS]

Options:
  --state DIR    State directory (default: ~/Library/Application Support/Avalon/.relay)
  --label LABEL  macOS launchd label (default: org.avalon.relaydesk)
  --purge-data   Also delete local state directory (DESTRUCTIVE: removes ledgers, tokens, pairing keys)
  -y, --yes      Skip confirmation prompt when used with --purge-data
  -h, --help     Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --state)
      [ "$#" -ge 2 ] || { echo "Error: --state requires a directory argument." >&2; exit 2; }
      STATE_DIR="$2"
      shift 2
      ;;
    --label)
      [ "$#" -ge 2 ] || { echo "Error: --label requires a label string." >&2; exit 2; }
      LAUNCHD_LABEL="$2"
      shift 2
      ;;
    --purge-data)
      PURGE_DATA=1
      shift
      ;;
    -y|--yes)
      ASSUME_YES=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

find_python() {
  local cand
  for cand in \
    "${REPO_ROOT}/.venv/bin/python3" \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3 \
    "$(command -v python3 2>/dev/null || true)"; do
    if [ -n "${cand}" ] && [ -x "${cand}" ]; then
      if "${cand}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
        printf '%s\n' "${cand}"
        return 0
      fi
    fi
  done
  return 1
}

echo "正在停止并卸载 macOS launchd 服务 (${LAUNCHD_LABEL})..."
PY_BIN=""
if PY_BIN="$(find_python)"; then
  cd "${REPO_ROOT}"
  "${PY_BIN}" -X utf8 -m desk.service uninstall-macos \
    --state "${STATE_DIR}" \
    --label "${LAUNCHD_LABEL}"
else
  PLIST_PATH="${HOME}/Library/LaunchAgents/${LAUNCHD_LABEL}.plist"
  if command -v launchctl >/dev/null 2>&1; then
    launchctl bootout "gui/$(id -u)/${LAUNCHD_LABEL}" >/dev/null 2>&1 || true
  fi
  if [ -L "${PLIST_PATH}" ]; then
    echo "错误：拒绝删除符号链接 plist：${PLIST_PATH}" >&2
    exit 1
  fi
  if [ -f "${PLIST_PATH}" ]; then
    rm -f "${PLIST_PATH}"
    echo "已删除 ${PLIST_PATH}"
  else
    echo "未发现已安装的 LaunchAgent plist (${PLIST_PATH})。"
  fi
fi

if [ "${PURGE_DATA}" -eq 1 ]; then
  if [ -L "${STATE_DIR}" ]; then
    echo "错误：拒绝删除符号链接状态目录：${STATE_DIR}" >&2
    exit 1
  fi
  case "${STATE_DIR}" in
    ""|"/"|"${HOME}"|"${HOME}/"|"${HOME}/Library"|"${HOME}/Library/Application Support")
      echo "错误：安全保护已拦截危险路径删除：${STATE_DIR}" >&2
      exit 1
      ;;
  esac

  if [ -d "${STATE_DIR}" ]; then
    if [ "${ASSUME_YES}" -ne 1 ] && [ -t 0 ]; then
      printf '确认彻底删除状态目录（含账本、配对密钥与令牌）%s ? [y/N]: ' "${STATE_DIR}"
      read -r REPLY
      case "${REPLY}" in
        y|Y|yes|YES)
          ;;
        *)
          echo "已取消删除状态目录，数据已保留：${STATE_DIR}"
          exit 0
          ;;
      esac
    fi
    rm -rf "${STATE_DIR}"
    echo "已按 --purge-data 清理状态目录：${STATE_DIR}"
  else
    echo "状态目录不存在，无需清理：${STATE_DIR}"
  fi
else
  echo "已保留用户状态目录数据（账本、配对密钥与令牌）：${STATE_DIR}"
  echo "如需一并清空本机数据，请显式执行：./scripts/uninstall_macos.sh --purge-data"
fi
