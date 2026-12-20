#!/usr/bin/env bash
# Avalon / RelayDesk one-click macOS installer (Apple Silicon & Intel).
# - Detects Python >= 3.11 (Homebrew / Python.org / PATH)
# - Creates .venv and installs requirements-binding.txt (+ optional packages)
# - Initializes private state dir (default: ~/Library/Application Support/Avalon/.relay)
# - Installs and starts macOS launchd user service (or runs --no-launchd smoke check)
# - Verifies http://127.0.0.1:<port>/healthz HTTP 200 and prints access info
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"

# Augment PATH so Homebrew / user binaries are visible even in minimal macOS shells.
export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/local/sbin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"

DEFAULT_STATE_DIR="${HOME}/Library/Application Support/Avalon/.relay"
STATE_DIR="${AVALON_STATE_DIR:-${DEFAULT_STATE_DIR}}"
PORT="${AVALON_RELAY_PORT:-8765}"
PYTHON_OVERRIDE=""
NO_LAUNCHD=0
SKIP_HEALTHCHECK=0
WITH_ONNX=0
WITH_MCP=0
LAUNCHD_LABEL="org.avalon.relaydesk"

usage() {
  cat <<'EOF'
Usage: ./scripts/install_macos.sh [OPTIONS]

Options:
  --state DIR         State directory (default: ~/Library/Application Support/Avalon/.relay)
  --port PORT         Local relay port (default: 8765)
  --python PATH       Explicit Python >= 3.11 executable
  --label LABEL       macOS launchd label (default: org.avalon.relaydesk)
  --no-launchd        Skip launchd installation (runs bounded /healthz smoke check unless --skip-healthcheck)
  --skip-healthcheck  Skip /healthz verification (only install venv & initialize state)
  --with-onnx         Install optional on-device PII ONNX runtime (onnxruntime, tokenizers, numpy)
  --with-mcp          Install optional MCP Python SDK package
  -h, --help          Show this help message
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
    --python)
      [ "$#" -ge 2 ] || { echo "Error: --python requires a file path." >&2; exit 2; }
      PYTHON_OVERRIDE="$2"
      shift 2
      ;;
    --label)
      [ "$#" -ge 2 ] || { echo "Error: --label requires a label string." >&2; exit 2; }
      LAUNCHD_LABEL="$2"
      shift 2
      ;;
    --no-launchd)
      NO_LAUNCHD=1
      shift
      ;;
    --skip-healthcheck)
      SKIP_HEALTHCHECK=1
      shift
      ;;
    --with-onnx)
      WITH_ONNX=1
      shift
      ;;
    --with-mcp)
      WITH_MCP=1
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

check_python_ge_311() {
  local bin="$1"
  [ -n "${bin}" ] || return 1
  [ -x "${bin}" ] || return 1
  "${bin}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

detect_python() {
  local cand
  if [ -n "${PYTHON_OVERRIDE}" ]; then
    if check_python_ge_311 "${PYTHON_OVERRIDE}"; then
      printf '%s\n' "${PYTHON_OVERRIDE}"
      return 0
    fi
    echo "Error: specified Python does not exist or is older than 3.11: ${PYTHON_OVERRIDE}" >&2
    return 1
  fi

  for cand in \
    /opt/homebrew/bin/python3.13 \
    /opt/homebrew/bin/python3.12 \
    /opt/homebrew/bin/python3.11 \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3.13 \
    /usr/local/bin/python3.12 \
    /usr/local/bin/python3.11 \
    /usr/local/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.11/bin/python3; do
    if check_python_ge_311 "${cand}"; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done

  if command -v python3 >/dev/null 2>&1; then
    cand="$(command -v python3)"
    if check_python_ge_311 "${cand}"; then
      printf '%s\n' "${cand}"
      return 0
    fi
  fi

  return 1
}

PYTHON_BIN=""
if ! PYTHON_BIN="$(detect_python)"; then
  echo "============================================================" >&2
  echo "未检测到 Python 3.11+（macOS 自带 /usr/bin/python3 版本过低）。" >&2
  echo "请先通过 Homebrew 安装 Python 3.12 后重试：" >&2
  echo "" >&2
  echo "  brew install python@3.12" >&2
  echo "" >&2
  echo "若尚未安装 Homebrew，可先运行：" >&2
  echo '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"' >&2
  echo "============================================================" >&2
  exit 1
fi

PY_VER="$("${PYTHON_BIN}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')"
echo "[1/5] 使用 Python ${PY_VER}: ${PYTHON_BIN}"

VENV_DIR="${REPO_ROOT}/.venv"
VENV_PY="${VENV_DIR}/bin/python3"

if [ -x "${VENV_PY}" ] && check_python_ge_311 "${VENV_PY}"; then
  echo "[2/5] 复用已有虚拟环境: ${VENV_DIR}"
else
  echo "[2/5] 创建虚拟环境: ${VENV_DIR}"
  "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi

echo "[3/5] 安装核心运行依赖 (requirements-binding.txt + websockets)..."
"${VENV_PY}" -m pip install --upgrade pip >/dev/null 2>&1 || true
"${VENV_PY}" -m pip install -r "${REPO_ROOT}/requirements-binding.txt" "websockets==15.0.1"

if [ "${WITH_MCP}" -eq 1 ]; then
  echo "[3/5] 安装可选 MCP SDK..."
  "${VENV_PY}" -m pip install "mcp==2.3.0"
fi

if [ "${WITH_ONNX}" -eq 1 ]; then
  ARCH="$(uname -m)"
  if [ "${ARCH}" = "x86_64" ]; then
    echo "[3/5] 检测到 Intel Mac (x86_64)：onnxruntime>=1.20 已停止提供 macOS x86_64 预编译轮子，尝试安装 onnxruntime<1.20..."
    "${VENV_PY}" -m pip install "onnxruntime<1.20" tokenizers numpy || {
      echo "提示：Intel Mac 若安装 onnxruntime 失败，可改用 L1 规则脱敏或配置本地 Ollama L2 后端（详见 docs/macos-guide.md）。" >&2
    }
  else
    echo "[3/5] 安装 Apple Silicon (${ARCH}) 端侧 ONNX 脱敏运行时..."
    "${VENV_PY}" -m pip install onnxruntime tokenizers numpy
  fi
fi

echo "[4/5] 初始化私密状态目录: ${STATE_DIR}"
umask 077
mkdir -p "${STATE_DIR}"
chmod 700 "${STATE_DIR}" 2>/dev/null || true
cd "${REPO_ROOT}"
"${VENV_PY}" -X utf8 -c '
import sys
from pathlib import Path
from desk.admin import ensure_saber_identity
ensure_saber_identity(Path(sys.argv[1]))
' "${STATE_DIR}"

probe_healthz() {
  local url="http://127.0.0.1:${PORT}/healthz"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 2 "${url}" >/dev/null 2>&1
    return $?
  fi
  "${VENV_PY}" -c '
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=2) as r:
        raise SystemExit(0 if r.status == 200 else 1)
except Exception:
    raise SystemExit(1)
' "${url}" >/dev/null 2>&1
}

wait_for_healthz() {
  local max_tries="${1:-40}"
  local attempt=0
  while [ "${attempt}" -lt "${max_tries}" ]; do
    if probe_healthz; then
      return 0
    fi
    attempt=$((attempt + 1))
    sleep 0.5
  done
  return 1
}

SMOKE_PID=""
cleanup_smoke() {
  if [ -n "${SMOKE_PID}" ] && kill -0 "${SMOKE_PID}" 2>/dev/null; then
    kill -TERM "${SMOKE_PID}" 2>/dev/null || true
    local i=0
    while [ "${i}" -lt 20 ] && kill -0 "${SMOKE_PID}" 2>/dev/null; do
      sleep 0.2
      i=$((i + 1))
    done
    kill -KILL "${SMOKE_PID}" 2>/dev/null || true
    wait "${SMOKE_PID}" 2>/dev/null || true
  fi
}

if [ "${NO_LAUNCHD}" -eq 0 ] && [ "$(uname -s)" = "Darwin" ]; then
  echo "[5/5] 安装并启动 macOS launchd 常驻服务 (${LAUNCHD_LABEL})..."
  "${VENV_PY}" -X utf8 -m desk.service install-macos \
    --state "${STATE_DIR}" \
    --port "${PORT}" \
    --label "${LAUNCHD_LABEL}" \
    --saber \
    --auto-discover-agents
  if [ "${SKIP_HEALTHCHECK}" -eq 0 ]; then
    echo "正在等待 http://127.0.0.1:${PORT}/healthz 返回 HTTP 200..."
    if ! wait_for_healthz 50; then
      echo "警告：25 秒内未收到 /healthz 200，请检查日志：${STATE_DIR}/service.log 与 ${STATE_DIR}/launchd-stderr.log" >&2
      exit 1
    fi
    echo "健康检查通过：http://127.0.0.1:${PORT}/healthz -> HTTP 200"
  fi
else
  if [ "${NO_LAUNCHD}" -eq 1 ]; then
    echo "[5/5] 已按 --no-launchd 跳过 launchd 注册。"
  else
    echo "[5/5] 当前系统非 macOS，跳过 launchd 注册。"
  fi
  if [ "${SKIP_HEALTHCHECK}" -eq 0 ]; then
    trap cleanup_smoke EXIT INT TERM
    echo "正在执行前台无常驻冒烟检查 (http://127.0.0.1:${PORT}/healthz)..."
    SMOKE_LOG="${STATE_DIR}/install-smoke.log"
    "${VENV_PY}" -X utf8 -m desk.service run \
      --state "${STATE_DIR}" \
      --port "${PORT}" \
      --saber \
      --auto-discover-agents \
      >"${SMOKE_LOG}" 2>&1 </dev/null &
    SMOKE_PID=$!
    if ! wait_for_healthz 50; then
      echo "错误：冒烟启动失败，最近日志 (${SMOKE_LOG})：" >&2
      tail -n 30 "${SMOKE_LOG}" >&2 || true
      exit 1
    fi
    echo "冒烟健康检查通过：http://127.0.0.1:${PORT}/healthz -> HTTP 200"
    cleanup_smoke
    SMOKE_PID=""
    trap - EXIT INT TERM
  fi
fi

TOKEN_FILE="${STATE_DIR}/tokens/owner"
echo ""
echo "============================================================"
echo "Avalon / RelayDesk macOS 初始化完成！"
echo "  访问地址: http://127.0.0.1:${PORT}/"
echo "  状态目录: ${STATE_DIR}"
echo "  本机登录口令文件 (仅本机 0600 权限，切勿外传):"
echo "    ${TOKEN_FILE}"
echo ""
echo "  查看口令: cat \"${TOKEN_FILE}\""
echo "  一键复制: tr -d '\\r\\n' < \"${TOKEN_FILE}\" | pbcopy"
if [ "${NO_LAUNCHD}" -eq 0 ] && [ "$(uname -s)" = "Darwin" ]; then
  echo "  查看服务: launchctl print gui/\$(id -u)/${LAUNCHD_LABEL}"
  echo "  卸载服务: ./scripts/uninstall_macos.sh"
else
  echo "  双击启动: open \"${REPO_ROOT}/scripts/start_macos.command\""
fi
echo "============================================================"
