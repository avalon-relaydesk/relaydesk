#!/usr/bin/env bash
set -euo pipefail

# Stage a pinned, SHA-256-verified astral-sh/python-build-standalone CPython 3.13 runtime
# into desktop/src-tauri/bundled-python/ for macOS Tauri v2 .app / .dmg bundling.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${DESKTOP_DIR}/.." && pwd)"

PBS_RELEASE_TAG="20261215"
PY_VERSION="3.13.18"
WEBSOCKETS_SPEC="websockets==15.0.1"

SHA256_AARCH64="d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8"
SHA256_X86_64="f42a1c210e73a27dcbecb5bafc0ef6733b5d9f2606c73fc714ecef3e3428cfc0"

OUT_DIR="${DESKTOP_DIR}/src-tauri/bundled-python"
ARCH=""

usage() {
  cat <<'EOF'
Usage: stage_macos_python.sh [--arch aarch64-apple-darwin|x86_64-apple-darwin] [--out-dir PATH]

Options:
  --arch ARCH      Target macOS architecture triple (default: auto-detected from uname -m).
                   Accepted values: aarch64-apple-darwin (or arm64/aarch64),
                                    x86_64-apple-darwin (or x64/x86_64).
  --out-dir PATH   Destination directory (default: desktop/src-tauri/bundled-python).
  -h, --help       Show this help message.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --arch)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --arch requires a value" >&2
        exit 2
      fi
      ARCH="$2"
      shift 2
      ;;
    --arch=*)
      ARCH="${1#*=}"
      shift
      ;;
    --out-dir)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --out-dir requires a value" >&2
        exit 2
      fi
      OUT_DIR="$2"
      shift 2
      ;;
    --out-dir=*)
      OUT_DIR="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "${ARCH}" ]]; then
  HOST_M="$(uname -m)"
  case "${HOST_M}" in
    arm64|aarch64) ARCH="aarch64-apple-darwin" ;;
    x86_64|amd64)  ARCH="x86_64-apple-darwin" ;;
    *)
      echo "ERROR: Unsupported host architecture '${HOST_M}'. Pass --arch explicitly." >&2
      exit 1
      ;;
  esac
fi

case "${ARCH}" in
  aarch64-apple-darwin|arm64|aarch64)
    TARGET_TRIPLE="aarch64-apple-darwin"
    EXPECTED_SHA256="${SHA256_AARCH64}"
    EXPECTED_FILE_ARCH="arm64"
    ;;
  x86_64-apple-darwin|x86_64|x64)
    TARGET_TRIPLE="x86_64-apple-darwin"
    EXPECTED_SHA256="${SHA256_X86_64}"
    EXPECTED_FILE_ARCH="x86_64"
    ;;
  *)
    echo "ERROR: Unsupported --arch '${ARCH}'. Expected aarch64-apple-darwin or x86_64-apple-darwin." >&2
    exit 2
    ;;
esac

ASSET_NAME="cpython-${PY_VERSION}+${PBS_RELEASE_TAG}-${TARGET_TRIPLE}-install_only_stripped.tar.gz"
ASSET_URL_ENCODED="cpython-${PY_VERSION}%2B${PBS_RELEASE_TAG}-${TARGET_TRIPLE}-install_only_stripped.tar.gz"
DOWNLOAD_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_RELEASE_TAG}/${ASSET_URL_ENCODED}"

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/avalon-stage-py.XXXXXX")"
cleanup() {
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

ARCHIVE_PATH="${TMP_DIR}/${ASSET_NAME}"

echo "[stage_macos_python] Downloading ${ASSET_NAME}..."
curl --fail --location --retry 3 --retry-delay 2 --silent --show-error \
  -o "${ARCHIVE_PATH}" "${DOWNLOAD_URL}"

compute_sha256() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    echo "ERROR: Neither shasum nor sha256sum is available." >&2
    exit 1
  fi
}

ACTUAL_SHA256="$(compute_sha256 "${ARCHIVE_PATH}")"
if [[ "${ACTUAL_SHA256}" != "${EXPECTED_SHA256}" ]]; then
  echo "ERROR: SHA-256 mismatch for ${ASSET_NAME}!" >&2
  echo "  Expected: ${EXPECTED_SHA256}" >&2
  echo "  Actual:   ${ACTUAL_SHA256}" >&2
  exit 1
fi
echo "[stage_macos_python] SHA-256 verified: ${ACTUAL_SHA256}"

rm -rf "${OUT_DIR}"
mkdir -p "${OUT_DIR}"

echo "[stage_macos_python] Extracting standalone Python into ${OUT_DIR}..."
tar -xzf "${ARCHIVE_PATH}" --strip-components=1 -C "${OUT_DIR}"

STAGED_PY="${OUT_DIR}/bin/python3"
if [[ ! -x "${STAGED_PY}" ]]; then
  echo "ERROR: Staged interpreter missing or not executable: ${STAGED_PY}" >&2
  exit 1
fi

if command -v file >/dev/null 2>&1; then
  FILE_DESC="$(file -bL "${STAGED_PY}")"
  echo "[stage_macos_python] Interpreter binary: ${FILE_DESC}"
  if [[ "${FILE_DESC}" != *"${EXPECTED_FILE_ARCH}"* ]]; then
    echo "ERROR: Architecture mismatch: expected '${EXPECTED_FILE_ARCH}' in '${FILE_DESC}'" >&2
    exit 1
  fi
fi

REQ_FILE="${REPO_ROOT}/requirements-binding.txt"
if [[ ! -f "${REQ_FILE}" ]]; then
  echo "ERROR: Missing requirements file: ${REQ_FILE}" >&2
  exit 1
fi

echo "[stage_macos_python] Installing dependencies from requirements-binding.txt + ${WEBSOCKETS_SPEC}..."
PYTHONDONTWRITEBYTECODE=1 "${STAGED_PY}" -m pip install \
  --only-binary=:all: \
  --no-cache-dir \
  --disable-pip-version-check \
  --no-compile \
  --upgrade \
  -r "${REQ_FILE}" \
  "${WEBSOCKETS_SPEC}"

echo "[stage_macos_python] Pruning test suites, GUI stdlib extras, and bytecode caches..."
PY_STDLIB="${OUT_DIR}/lib/python3.13"
rm -rf \
  "${PY_STDLIB}/test" \
  "${PY_STDLIB}/idlelib" \
  "${PY_STDLIB}/tkinter" \
  "${PY_STDLIB}/turtledemo" \
  "${PY_STDLIB}/ensurepip" \
  "${PY_STDLIB}/lib2to3" \
  "${OUT_DIR}/share" \
  "${OUT_DIR}/include"
find "${OUT_DIR}" -type d -name "__pycache__" -prune -exec rm -rf {} +
find "${OUT_DIR}" -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete
find "${OUT_DIR}" -type l ! -exec test -e {} \; -delete

echo "[stage_macos_python] Running import smoke check (cryptography, nacl, websockets)..."
PYTHONDONTWRITEBYTECODE=1 "${STAGED_PY}" -B -c "
import sys, cryptography, nacl, websockets
print('Python:', sys.version.split()[0], 'arch:', sys.platform)
print('cryptography:', cryptography.__version__)
print('PyNaCl:', nacl.__version__)
print('websockets:', websockets.__version__)
"

echo "[stage_macos_python] Done. Staged macOS Python (${TARGET_TRIPLE}) at ${OUT_DIR}"
