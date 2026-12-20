#!/usr/bin/env bash
# Build native macOS Avalon.app and Avalon .dmg locally via Tauri v2.
# Validates Rust, Node.js, and Python+Pillow, generates .icns + tray template icons,
# stages standalone Python, builds .app + .dmg, and performs ad-hoc deep codesign when
# APPLE_SIGNING_IDENTITY is not configured.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
DESKTOP_DIR="${REPO_ROOT}/desktop"

export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/local/sbin:${HOME}/.cargo/bin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"

HOST_ARCH="$(uname -m)"
if [ "${HOST_ARCH}" = "arm64" ] || [ "${HOST_ARCH}" = "aarch64" ]; then
  TARGET="aarch64-apple-darwin"
else
  TARGET="x86_64-apple-darwin"
fi

SKIP_PYTHON=0
SKIP_TESTS=0
SKIP_SIGN=0

usage() {
  cat <<'EOF'
Usage: ./scripts/build_macos_app.sh [OPTIONS]

Options:
  --target TRIPLE   Rust/macOS target triple (aarch64-apple-darwin or x86_64-apple-darwin)
  --skip-python     Reuse existing desktop/src-tauri/bundled-python without re-staging
  --skip-tests      Skip cargo test before packaging
  --skip-sign       Skip ad-hoc codesign verification step
  -h, --help        Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --target)
      [ "$#" -ge 2 ] || { echo "Error: --target requires a target triple." >&2; exit 2; }
      TARGET="$2"
      shift 2
      ;;
    --skip-python)
      SKIP_PYTHON=1
      shift
      ;;
    --skip-tests)
      SKIP_TESTS=1
      shift
      ;;
    --skip-sign)
      SKIP_SIGN=1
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

if [ "$(uname -s)" != "Darwin" ]; then
  echo "Error: scripts/build_macos_app.sh must be run on macOS." >&2
  exit 1
fi

case "${TARGET}" in
  aarch64-apple-darwin|x86_64-apple-darwin)
    ;;
  *)
    echo "Error: unsupported macOS target: ${TARGET} (expected aarch64-apple-darwin or x86_64-apple-darwin)." >&2
    exit 2
    ;;
esac

echo "[1/7] 校验本地构建工具链 (Rust / Node.js / Python + Pillow)..."
if ! command -v cargo >/dev/null 2>&1 || ! command -v rustc >/dev/null 2>&1; then
  echo "错误：未检测到 Rust 工具链。请先安装：" >&2
  echo "  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal" >&2
  exit 1
fi

if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
  echo "错误：未检测到 Node.js / npm。请先执行: brew install node" >&2
  exit 1
fi

PYTHON_BIN=""
for cand in \
  "${REPO_ROOT}/.venv/bin/python3" \
  /opt/homebrew/bin/python3 \
  /usr/local/bin/python3 \
  "$(command -v python3 2>/dev/null || true)"; do
  if [ -n "${cand}" ] && [ -x "${cand}" ]; then
    if "${cand}" -c 'import PIL' >/dev/null 2>&1; then
      PYTHON_BIN="${cand}"
      break
    fi
  fi
done

if [ -z "${PYTHON_BIN}" ]; then
  echo "错误：未找到已安装 Pillow 的 Python 3。请先执行: python3 -m pip install Pillow" >&2
  exit 1
fi

if command -v rustup >/dev/null 2>&1; then
  rustup target add "${TARGET}" >/dev/null 2>&1 || true
fi

export AVALON_PYTHON="${PYTHON_BIN}"

echo "  rustc:  $(rustc --version)"
echo "  node:   $(node --version)"
echo "  python: ${PYTHON_BIN}"
echo "  target: ${TARGET}"

echo "[2/7] 生成 macOS .icns 与托盘模板图标 (desktop/scripts/gen_icons.py)..."
"${PYTHON_BIN}" "${DESKTOP_DIR}/scripts/gen_icons.py"

if [ "${SKIP_PYTHON}" -eq 0 ]; then
  echo "[3/7] 准备随包独立 Python 运行时 (${TARGET})..."
  bash "${DESKTOP_DIR}/scripts/stage_macos_python.sh" --arch "${TARGET}"
else
  echo "[3/7] 按 --skip-python 复用已有 desktop/src-tauri/bundled-python。"
fi

echo "[4/7] 安装 Tauri CLI 依赖并校验前端启动页..."
cd "${DESKTOP_DIR}"
npm install
npm run check:dist

if [ "${SKIP_TESTS}" -eq 0 ]; then
  echo "[5/7] 运行 Rust 桌面端单元测试..."
  cargo test --manifest-path src-tauri/Cargo.toml
else
  echo "[5/7] 按 --skip-tests 跳过 cargo test。"
fi

echo "[6/7] 清理 __pycache__ 并执行 Tauri v2 构建 (${TARGET})..."
find "${REPO_ROOT}/desk" "${REPO_ROOT}/saber_agent" "${DESKTOP_DIR}/src-tauri/bundled-python" \
  -type d -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true

# Unset empty APPLE_* env vars so tauri-bundler never attempts empty keychain import.
[ -n "${APPLE_SIGNING_IDENTITY:-}" ] || unset APPLE_SIGNING_IDENTITY
[ -n "${APPLE_CERTIFICATE:-}" ] || unset APPLE_CERTIFICATE
[ -n "${APPLE_CERTIFICATE_PASSWORD:-}" ] || unset APPLE_CERTIFICATE_PASSWORD
[ -n "${APPLE_ID:-}" ] || unset APPLE_ID
[ -n "${APPLE_PASSWORD:-}" ] || unset APPLE_PASSWORD
[ -n "${APPLE_TEAM_ID:-}" ] || unset APPLE_TEAM_ID

if [ -n "${APPLE_SIGNING_IDENTITY:-}" ]; then
  TAURI_BUNDLES="app,dmg"
else
  TAURI_BUNDLES="app"
fi

npx tauri build \
  --config src-tauri/tauri.macos.conf.json \
  --target "${TARGET}" \
  --bundles "${TAURI_BUNDLES}"

BUNDLE_ROOT="${DESKTOP_DIR}/src-tauri/target/${TARGET}/release/bundle"
if [ ! -d "${BUNDLE_ROOT}" ]; then
  BUNDLE_ROOT="${DESKTOP_DIR}/src-tauri/target/release/bundle"
fi

APP_PATH="$(find "${BUNDLE_ROOT}/macos" -maxdepth 1 -name '*.app' -print | head -n 1)"
if [ -z "${APP_PATH}" ] || [ ! -d "${APP_PATH}" ]; then
  echo "错误：未找到生成的 .app 包（目录：${BUNDLE_ROOT}/macos）。" >&2
  exit 1
fi

echo "[7/7] 签名校验与 .dmg 打包核验..."
DMG_PATH=""
if [ -z "${APPLE_SIGNING_IDENTITY:-}" ]; then
  if [ "${SKIP_SIGN}" -eq 0 ]; then
    echo "未配置 APPLE_SIGNING_IDENTITY，执行由内向外 ad-hoc 签名并封装 .dmg 以确保 Apple Silicon 兼容..."
    xattr -cr "${APP_PATH}"
    if [ -d "${APP_PATH}/Contents/Resources/python" ]; then
      while IFS= read -r -d '' macho_file; do
        if file -b "${macho_file}" | grep -q "Mach-O"; then
          codesign --force --sign - "${macho_file}"
        fi
      done < <(find "${APP_PATH}/Contents/Resources/python" -type f -print0)
    fi
    codesign --force --deep --sign - "${APP_PATH}"
    codesign --verify --deep --strict "${APP_PATH}"
  fi
  mkdir -p "${BUNDLE_ROOT}/dmg"
  DMG_PATH="${BUNDLE_ROOT}/dmg/Avalon.dmg"
  STAGE_DMG="$(mktemp -d "${TMPDIR:-/tmp}/avalon-dmg-stage.XXXXXX")"
  cp -R "${APP_PATH}" "${STAGE_DMG}/"
  ln -s /Applications "${STAGE_DMG}/Applications"
  rm -f "${DMG_PATH}"
  hdiutil create \
    -volname "Avalon" \
    -srcfolder "${STAGE_DMG}" \
    -ov \
    -format UDZO \
    "${DMG_PATH}" >/dev/null
  rm -rf "${STAGE_DMG}"
else
  if [ "${SKIP_SIGN}" -eq 0 ]; then
    codesign --verify --deep --strict "${APP_PATH}"
  fi
  DMG_PATH="$(find "${BUNDLE_ROOT}/dmg" -maxdepth 1 -name '*.dmg' -print | head -n 1)"
fi

if [ -n "${DMG_PATH}" ] && [ -f "${DMG_PATH}" ]; then
  hdiutil verify "${DMG_PATH}" >/dev/null
fi

echo ""
echo "============================================================"
echo "Avalon macOS 构建完成！"
echo "  .app: ${APP_PATH}"
if [ -n "${DMG_PATH}" ]; then
  echo "  .dmg: ${DMG_PATH}"
fi
echo "临时签名仅用于本机测试。分发前请完成 Developer ID 签名、公证并验证最终安装包。"
echo "============================================================"
