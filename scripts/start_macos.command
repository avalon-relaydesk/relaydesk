#!/usr/bin/env bash
# Avalon / RelayDesk Finder double-click launcher for macOS.
# Double-clicking this .command file in Finder automatically:
# 1. Moves to the repository root
# 2. Ensures .venv and state directory are initialized
# 3. Starts Avalon in the background if port 8765 is not listening yet
# 4. Waits for /healthz HTTP 200, opens http://127.0.0.1:8765/, and prints token instructions
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
cd "${REPO_ROOT}"

export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/local/sbin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"

DEFAULT_STATE_DIR="${HOME}/Library/Application Support/Avalon/.relay"
STATE_DIR="${AVALON_STATE_DIR:-${DEFAULT_STATE_DIR}}"
PORT="${AVALON_RELAY_PORT:-8765}"
NO_OPEN=0
LAUNCHD_LABEL="org.avalon.relaydesk"

usage() {
  cat <<'EOF'
Usage: ./scripts/start_macos.command [OPTIONS]

Options:
  --state DIR   State directory (default: ~/Library/Application Support/Avalon/.relay)
  --port PORT   Local relay port (default: 8765)
  --no-open     Do not open browser automatically
  -h, --help    Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --state)
      [ "$#" -ge 2 ] || { echo "Error: --state requires a directory argument." >&2; exit 2; }
      STATE_DIR="$2"
      shift 2
      ;;
    --port)
      [ "$#" -ge 2 ] || { echo "Error: --port requires a port number." >&2; exit 2; }
      PORT="$2"
      shift 2
      ;;
    --no-open)
      NO_OPEN=1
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

case "${PORT}" in
  ''|*[!0-9]*)
    echo "Error: --port must be an integer between 1 and 65535 (got: ${PORT})." >&2
    exit 2
    ;;
esac
if [ "${PORT}" -lt 1 ] || [ "${PORT}" -gt 65535 ]; then
  echo "Error: --port must be between 1 and 65535 (got: ${PORT})." >&2
  exit 2
fi

VENV_PY="${REPO_ROOT}/.venv/bin/python3"

venv_ready() {
  [ -x "${VENV_PY}" ] || return 1
  "${VENV_PY}" -c 'import sys, cryptography, nacl; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

if ! venv_ready; then
  echo "检测到尚未完成 Python 环境初始化，正在自动运行 scripts/install_macos.sh..."
  bash "${SCRIPT_DIR}/install_macos.sh" \
    --no-launchd \
    --skip-healthcheck \
    --state "${STATE_DIR}" \
    --port "${PORT}"
fi

umask 077
mkdir -p "${STATE_DIR}"
chmod 700 "${STATE_DIR}" 2>/dev/null || true

"${VENV_PY}" -X utf8 -c '
import sys
from pathlib import Path
from desk.admin import ensure_saber_identity
ensure_saber_identity(Path(sys.argv[1]))
' "${STATE_DIR}"

HEALTH_URL="http://127.0.0.1:${PORT}/healthz"
APP_URL="http://127.0.0.1:${PORT}/"

probe_healthz() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 2 "${HEALTH_URL}" >/dev/null 2>&1
    return $?
  fi
  "${VENV_PY}" -c '
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=2) as r:
        raise SystemExit(0 if r.status == 200 else 1)
except Exception:
    raise SystemExit(1)
' "${HEALTH_URL}" >/dev/null 2>&1
}

if probe_healthz; then
  echo "Avalon 已在 ${APP_URL} 运行中。"
else
  STARTED_VIA_LAUNCHD=0
  if [ "$(uname -s)" = "Darwin" ] && [ "${PORT}" -eq 8765 ] && [ -f "${HOME}/Library/LaunchAgents/${LAUNCHD_LABEL}.plist" ]; then
    if launchctl kickstart -k "gui/$(id -u)/${LAUNCHD_LABEL}" >/dev/null 2>&1; then
      STARTED_VIA_LAUNCHD=1
      echo "已通过 macOS launchd 拉起 ${LAUNCHD_LABEL}，正在等待就绪..."
    fi
  fi

  if [ "${STARTED_VIA_LAUNCHD}" -eq 0 ]; then
    LOG_FILE="${STATE_DIR}/start-macos.log"
    echo "正在后台启动 Avalon (${APP_URL})..."
    nohup "${VENV_PY}" -X utf8 -m desk.service run \
      --state "${STATE_DIR}" \
      --port "${PORT}" \
      --saber \
      --auto-discover-agents \
      >>"${LOG_FILE}" 2>&1 </dev/null &
  fi

  READY=0
  ATTEMPT=0
  while [ "${ATTEMPT}" -lt 50 ]; do
    if probe_healthz; then
      READY=1
      break
    fi
    ATTEMPT=$((ATTEMPT + 1))
    sleep 0.5
  done

  if [ "${READY}" -ne 1 ]; then
    echo "错误：25 秒内未检测到 ${HEALTH_URL} 返回 HTTP 200。" >&2
    echo "请查看日志：${STATE_DIR}/start-macos.log 或 ${STATE_DIR}/service.log" >&2
    exit 1
  fi
  echo "健康检查通过：${HEALTH_URL} -> HTTP 200"
fi

if [ "${NO_OPEN}" -eq 0 ] && command -v open >/dev/null 2>&1; then
  open "${APP_URL}"
fi

TOKEN_FILE="${STATE_DIR}/tokens/owner"
echo ""
echo "============================================================"
echo "Avalon 已就绪！浏览器地址: ${APP_URL}"
echo ""
echo "首次登录页面需要粘贴本机机主口令（位于私密文件，不会自动打印）："
echo "  口令路径: ${TOKEN_FILE}"
echo "  查看口令: cat \"${TOKEN_FILE}\""
echo "  复制口令: tr -d '\\r\\n' < \"${TOKEN_FILE}\" | pbcopy"
echo ""
echo "提示：后台服务已独立运行，可直接关闭此终端窗口。"
echo "如需配置开机自启常驻服务，请运行: ./scripts/install_macos.sh"
echo "============================================================"
