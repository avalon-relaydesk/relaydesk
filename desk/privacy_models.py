"""Zero-bloat local privacy small-model manager and pluggable L2 PII detector backends (P1).

Manages on-demand downloading, SHA-256 verification, and lifecycle of lightweight Apache-2.0
Chinese/multilingual ONNX INT8 models under `<state_dir>/models/<model_id>/`, plus three
pluggable `PiiDetectorBackend` implementations:
  1. `OnnxPiiBackend`: persistent `desk/privacy_onnx_worker.py` subprocess (JSON-line stdio,
     idle timeout auto-reap, code-delimiter/quote/newline span trimming).
  2. `OllamaPiiBackend`: loopback-only `http://127.0.0.1:11434/api/chat` JSON entity extractor.
  3. `PfServePiiBackend`: `privacy-filter.cpp` `pf-serve` stdin/stdout JSON-line adapter.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import platform
import queue
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from typing import Any
from urllib import error as urlerror, parse as urlparse, request as urlrequest
import uuid

from .fs_compat import (
    atomic_replace,
    atomic_write_text,
    default_python_executable,
    ensure_private_dir,
    resolve_venv_python,
    terminate_process_tree,
    which_cross_platform,
    windows_creationflags,
)
from .privacy_engine import (
    PiiDetectorBackend,
    PiiSpan,
    PrivacyBackendError,
    normalize_entity_type,
)
from .privacy_onnx_worker import GLINER2_UNSUPPORTED_REASON, trim_span_boundaries


DEFAULT_HF_ENDPOINT = "https://huggingface.co"
ALLOWED_HF_HOSTS: frozenset[str] = frozenset({
    "huggingface.co",
    "www.huggingface.co",
    "hf-mirror.com",
    "www.hf-mirror.com",
})
_DOWNLOAD_CHUNK_BYTES = 65536
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FORBIDDEN_BACKEND_COMMAND_KEYS: frozenset[str] = frozenset({
    "worker_command",
    "python_executable",
    "pf_serve_bin",
    "pf_serve_model",
    "binary_path",
    "model_path",
    "extra_args",
    "command",
    "cmd",
})


# Preset Apache-2.0 lightweight Chinese/multilingual ONNX INT8 privacy models.
PRIVACY_MODEL_CATALOG: dict[str, dict[str, Any]] = {
    "cheezone-pii-cjk-en-small-int8": {
        "id": "cheezone-pii-cjk-en-small-int8",
        "name": "CheezOne PII CJK-EN Small (INT8)",
        "repo_id": "CheezOne/pii-detector-chinese-japanese-korean-english-small",
        "revision": "main",
        "license": "Apache-2.0",
        "size_mb": 150,
        "engine": "onnx-token-classification",
        "supported": True,
        "experimental": False,
        "unsupported_reason": "",
        "supports_custom_labels": False,
        "languages": ["zh", "en", "ja", "ko"],
        "description": "专攻中/英/日/韩 20 类 PII（姓名、住址、电话、证件、邮箱等）的轻量 ONNX INT8 模型，纯 CPU 推理低延迟。",
        "files": [
            {
                "filename": "model_quantized.onnx",
                "revision": "main",
                "remote_candidates": ["onnx/model_quantized.onnx", "model_quantized.onnx", "model.onnx"],
                "sha256": None,
                "required": True,
            },
            {
                "filename": "tokenizer.json",
                "revision": "main",
                "remote_candidates": ["tokenizer.json"],
                "sha256": None,
                "required": True,
            },
            {
                "filename": "config.json",
                "revision": "main",
                "remote_candidates": ["config.json"],
                "sha256": None,
                "required": True,
            },
        ],
    },
    "gliner2-multi-v1-int8": {
        "id": "gliner2-multi-v1-int8",
        "name": "GLiNER2 Multi v1 (INT8)",
        "repo_id": "fastino/gliner2-multi-v1",
        "revision": "main",
        "license": "Apache-2.0",
        "size_mb": 300,
        "engine": "onnx-gliner",
        "supported": False,
        "experimental": True,
        "unsupported_reason": GLINER2_UNSUPPORTED_REASON,
        "supports_custom_labels": True,
        "languages": ["zh", "en", "multi"],
        "description": "（实验暂未开放）多语言零样本标签 ONNX 模型；当前需待 GLiNER2 span decoder 集成后启用，请先使用 CheezOne 中文 ONNX 模型或 Ollama 后端。",
        "files": [
            {
                "filename": "model_quantized.onnx",
                "revision": "main",
                "remote_candidates": ["onnx/model_quantized.onnx", "model_quantized.onnx", "model.onnx"],
                "sha256": None,
                "required": True,
            },
            {
                "filename": "tokenizer.json",
                "revision": "main",
                "remote_candidates": ["tokenizer.json"],
                "sha256": None,
                "required": True,
            },
            {
                "filename": "config.json",
                "revision": "main",
                "remote_candidates": ["config.json"],
                "sha256": None,
                "required": True,
            },
        ],
    },
}


def _normalize_hostname(hostname: str | None) -> str:
    if not hostname:
        return ""
    host = hostname.strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host


def _is_loopback_host(hostname: str | None) -> bool:
    low = _normalize_hostname(hostname)
    if not low:
        return False
    if low == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(low)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped.is_loopback
        return ip.is_loopback
    except ValueError:
        return False


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_blocked_redirect_host(hostname: str | None, *, allow_loopback: bool = False) -> bool:
    host = _normalize_hostname(hostname)
    if not host:
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return not allow_loopback
    if host == "metadata.google.internal" or host.endswith((".local", ".internal", ".lan", ".corp", ".intranet")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if _is_loopback_host(host):
            return not allow_loopback
        return _is_blocked_ip(ip)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        # Unresolvable hostnames will fail at connect time; avoid false blocks in offline unit tests.
        return False
    for _fam, _stype, _proto, _canon, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            return True
        if _is_loopback_host(raw_ip):
            if not allow_loopback:
                return True
        elif _is_blocked_ip(ip):
            return True
    return False


def _validate_download_base_url(endpoint: str, *, allow_loopback_for_test: bool = False) -> str:
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValueError("hf_endpoint must be a non-empty URL")
    if any(ord(c) < 32 or ord(c) == 127 for c in endpoint):
        raise ValueError("hf_endpoint contains illegal control characters")
    cleaned = endpoint.strip().rstrip("/")
    if "\\" in cleaned or any(ord(c) <= 32 for c in cleaned):
        raise ValueError("hf_endpoint contains illegal control or backslash characters")
    parsed = urlparse.urlsplit(cleaned)
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("hf_endpoint must not contain credentials, query parameters, or fragments")
    host = _normalize_hostname(parsed.hostname)
    if not host:
        raise ValueError("hf_endpoint must specify a valid host")
    if ".." in parsed.path.split("/"):
        raise ValueError("hf_endpoint path must not contain traversal segments")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("hf_endpoint has an invalid port") from exc
    if parsed.scheme == "https" and host in ALLOWED_HF_HOSTS:
        if port not in (None, 443) or parsed.path not in {"", "/"}:
            raise ValueError("hf_endpoint on official hosts must not specify a custom port or path")
        return f"https://{host}"
    if allow_loopback_for_test and parsed.scheme in {"http", "https"} and _is_loopback_host(host):
        return cleaned
    allowed = ", ".join(sorted({"huggingface.co", "hf-mirror.com"}))
    raise ValueError(
        f"model download endpoint must use HTTPS on an official host ({allowed}); "
        f"rejected host: {host}"
    )


def _extract_header_sha256(headers: Any) -> str | None:
    if not headers:
        return None
    for hdr_name in ("X-Linked-Etag", "x-linked-etag", "ETag", "etag"):
        raw = headers.get(hdr_name)
        if not raw:
            continue
        cleaned = str(raw).strip()
        if cleaned.startswith("W/"):
            cleaned = cleaned[2:].strip()
        cleaned = cleaned.strip('"').strip("'").lower()
        if _SHA256_HEX_RE.fullmatch(cleaned):
            return cleaned
    return None


def _build_ssl_context() -> ssl.SSLContext:
    """Build HTTPS SSLContext with optional `certifi.where()` fallback for macOS Python.org installs."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    try:
        cafile = None
        import certifi  # type: ignore

        candidate = certifi.where()
        if candidate and Path(candidate).is_file():
            cafile = candidate
    except Exception:
        cafile = None
    if cafile:
        try:
            empty_store = ctx.cert_store_stats().get("x509_ca", 0) == 0
        except Exception:
            empty_store = False
        if sys.platform == "darwin" or empty_store:
            try:
                return ssl.create_default_context(cafile=cafile)
            except OSError:
                return ctx
        try:
            ctx.load_verify_locations(cafile=cafile)
        except OSError:
            pass
    return ctx


class _SafeHttpsRedirectHandler(urlrequest.HTTPRedirectHandler):
    """Allow safe HTTPS redirects (HF -> CDN LFS) while blocking HTTP downgrades and SSRF targets."""

    def __init__(self, *, allow_loopback_for_test: bool = False):
        super().__init__()
        self._allow_loopback_for_test = bool(allow_loopback_for_test)
        self.captured_etag_sha256: str | None = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raw_newurl = str(newurl or "")
        if "\\" in raw_newurl or any(ord(c) <= 32 for c in raw_newurl):
            raise urlerror.URLError("refused redirect URL containing illegal characters")
        resolved = urlparse.urljoin(req.full_url, raw_newurl)
        orig = urlparse.urlsplit(req.full_url)
        dest = urlparse.urlsplit(resolved)
        if dest.username is not None or dest.password is not None:
            raise urlerror.URLError("refused redirect URL containing credentials")
        if orig.scheme == "https" and dest.scheme != "https":
            raise urlerror.URLError("refused HTTPS to non-HTTPS redirect downgrade")
        same_scheme_loopback = (
            self._allow_loopback_for_test
            and orig.scheme == "http"
            and dest.scheme == "http"
            and _is_loopback_host(dest.hostname)
        )
        if dest.scheme != "https" and not same_scheme_loopback:
            raise urlerror.URLError("refused redirect to non-HTTPS URL")
        if _is_blocked_redirect_host(dest.hostname, allow_loopback=same_scheme_loopback):
            raise urlerror.URLError(f"refused redirect to disallowed private/loopback host: {dest.hostname}")
        linked_sha = _extract_header_sha256(headers)
        if linked_sha:
            self.captured_etag_sha256 = linked_sha
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _probe_python_onnx_runtime(python_exe: Path | None) -> dict[str, bool]:
    """Check whether `onnxruntime`, `tokenizers`, and `numpy` are importable in `python_exe`."""
    if python_exe is None:
        return {
            "onnxruntime": importlib.util.find_spec("onnxruntime") is not None,
            "tokenizers": importlib.util.find_spec("tokenizers") is not None,
            "numpy": importlib.util.find_spec("numpy") is not None,
        }
    probe_code = (
        "import importlib.util, json; "
        "mods=('onnxruntime','tokenizers','numpy'); "
        "print(json.dumps({m: importlib.util.find_spec(m) is not None for m in mods}))"
    )
    try:
        res = subprocess.run(
            [os.fspath(python_exe), "-c", probe_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
            creationflags=windows_creationflags(),
        )
        if res.returncode == 0:
            data = json.loads(res.stdout.decode("utf-8", errors="replace").strip() or "{}")
            return {
                "onnxruntime": bool(data.get("onnxruntime")),
                "tokenizers": bool(data.get("tokenizers")),
                "numpy": bool(data.get("numpy")),
            }
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return {"onnxruntime": False, "tokenizers": False, "numpy": False}


# ---------------------------------------------------------------------------
# PrivacyModelManager
# ---------------------------------------------------------------------------

class PrivacyModelManager:
    """Manage on-demand local privacy ONNX models under `<state_dir>/models/<model_id>/`."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        hf_endpoint: str | None = None,
        opener: Any = None,
        catalog: dict[str, dict[str, Any]] | None = None,
        allow_loopback_for_test: bool = False,
        require_sha256: bool = False,
    ):
        if state_dir is None or not str(state_dir).strip():
            raise ValueError("PrivacyModelManager requires a valid state_dir")
        self.state_dir = Path(state_dir)
        self.models_dir = self.state_dir / "models"
        self._allow_loopback_for_test = bool(allow_loopback_for_test)
        self.require_sha256 = bool(require_sha256)
        raw_ep = hf_endpoint or os.environ.get("AVALON_HF_ENDPOINT") or os.environ.get("HF_ENDPOINT") or DEFAULT_HF_ENDPOINT
        self.hf_endpoint = _validate_download_base_url(
            raw_ep, allow_loopback_for_test=self._allow_loopback_for_test
        )
        self._opener = opener
        self._catalog: dict[str, dict[str, Any]] = dict(catalog if catalog is not None else PRIVACY_MODEL_CATALOG)

        self._lock = threading.Lock()
        self._downloads: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._runtime_cache: tuple[float, dict[str, Any]] | None = None

    def _require_spec(self, model_id: str) -> dict[str, Any]:
        if not isinstance(model_id, str) or model_id not in self._catalog:
            raise ValueError(f"unknown privacy model_id: {model_id}")
        return self._catalog[model_id]

    def model_dir(self, model_id: str) -> Path:
        self._require_spec(model_id)
        return self.models_dir / model_id

    def _read_manifest(self, model_id: str) -> dict[str, Any] | None:
        mdir = self.model_dir(model_id)
        if self.models_dir.is_symlink() or mdir.is_symlink():
            return None
        mpath = mdir / "manifest.json"
        if not mpath.is_file() or mpath.is_symlink():
            return None
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def is_installed(self, model_id: str) -> bool:
        spec = self._require_spec(model_id)
        if self.models_dir.is_symlink():
            return False
        mdir = self.model_dir(model_id)
        if mdir.is_symlink() or not mdir.is_dir():
            return False
        manifest = self._read_manifest(model_id)
        if not manifest:
            return False
        manifest_files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
        for fdesc in spec.get("files", []):
            if fdesc.get("required", True):
                fpath = mdir / fdesc["filename"]
                if fpath.is_symlink() or not fpath.is_file():
                    return False
                fmeta = manifest_files.get(fdesc["filename"])
                if isinstance(fmeta, dict):
                    pinned = fdesc.get("sha256")
                    rec_sha = str(fmeta.get("sha256") or "").strip().lower()
                    if pinned and rec_sha and rec_sha != str(pinned).strip().lower():
                        return False
                    rec_bytes = fmeta.get("bytes")
                    if isinstance(rec_bytes, int) and rec_bytes >= 0:
                        try:
                            if fpath.stat().st_size != rec_bytes:
                                return False
                        except OSError:
                            return False
        return True

    def _disk_bytes(self, model_id: str) -> int:
        mdir = self.model_dir(model_id)
        if self.models_dir.is_symlink() or mdir.is_symlink() or not mdir.is_dir():
            return 0
        total = 0
        try:
            for item in mdir.iterdir():
                if item.is_file() and not item.is_symlink():
                    total += item.stat().st_size
        except OSError:
            pass
        return total

    def check_runtime(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Detect whether ONNX + tokenizers runtime is available in `.relay/privacy-venv` or current Python."""
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._runtime_cache is not None and now - self._runtime_cache[0] < 10.0:
                return dict(self._runtime_cache[1])

        plat = sys.platform
        arch = (platform.machine() or "").strip().lower()

        venv_py = resolve_venv_python(self.state_dir, "privacy-venv")
        if venv_py is not None:
            venv_mods = _probe_python_onnx_runtime(venv_py)
            if venv_mods["onnxruntime"] and venv_mods["tokenizers"] and venv_mods["numpy"]:
                info = {
                    "runtime_available": True,
                    "onnxruntime": True,
                    "tokenizers": True,
                    "numpy": True,
                    "source": "privacy-venv",
                    "python": os.fspath(venv_py),
                    "venv_path": os.fspath(self.state_dir / "privacy-venv"),
                    "platform": plat,
                    "arch": arch,
                    "hint": "",
                }
                with self._lock:
                    self._runtime_cache = (now, info)
                return dict(info)

        cur_mods = _probe_python_onnx_runtime(None)
        cur_ok = cur_mods["onnxruntime"] and cur_mods["tokenizers"] and cur_mods["numpy"]
        if plat == "darwin" and arch in {"x86_64", "amd64", "i386"}:
            venv_hint = (
                "未检测到 onnxruntime/tokenizers/numpy 运行时。检测到 Intel Mac (macOS x86_64)："
                "onnxruntime>=1.20 已停止提供 macOS x86_64 wheel，请在 Python <=3.12 环境创建 "
                ".relay/privacy-venv 并安装 'onnxruntime<1.20' tokenizers numpy，或改用本地 Ollama L2 脱敏后端。"
            )
        else:
            venv_hint = (
                "未检测到 onnxruntime/tokenizers/numpy 运行时。请创建独立虚拟环境 "
                ".relay/privacy-venv 并安装 onnxruntime tokenizers numpy 以启用 L2 端侧脱敏小模型。"
            )
        info = {
            "runtime_available": cur_ok,
            "onnxruntime": cur_mods["onnxruntime"],
            "tokenizers": cur_mods["tokenizers"],
            "numpy": cur_mods["numpy"],
            "source": "current-python" if cur_ok else "none",
            "python": os.fspath(default_python_executable()) if cur_ok else None,
            "venv_path": os.fspath(self.state_dir / "privacy-venv"),
            "platform": plat,
            "arch": arch,
            "hint": "" if cur_ok else venv_hint,
        }
        with self._lock:
            self._runtime_cache = (now, info)
        return dict(info)

    def _entry_view(self, model_id: str) -> dict[str, Any]:
        spec = self._require_spec(model_id)
        installed = self.is_installed(model_id)
        manifest = self._read_manifest(model_id) if installed else None
        with self._lock:
            dl = dict(self._downloads.get(model_id) or {})

        status = dl.get("status")
        if status == "downloading":
            effective_status = "downloading"
        elif installed:
            effective_status = "installed"
        elif status == "error":
            effective_status = "error"
        else:
            effective_status = "not_installed"

        files_meta = dict(manifest.get("files", {})) if manifest and isinstance(manifest.get("files"), dict) else {}
        if manifest and "sha256_verified" in manifest:
            sha_verified = bool(manifest.get("sha256_verified"))
        elif files_meta:
            sha_verified = all(
                isinstance(v, dict) and bool(v.get("sha256_verified", False))
                for v in files_meta.values()
            )
        else:
            sha_verified = False

        return {
            "id": spec["id"],
            "name": spec["name"],
            "repo_id": spec["repo_id"],
            "revision": str(spec.get("revision") or "main"),
            "license": spec["license"],
            "size_mb": spec["size_mb"],
            "engine": spec["engine"],
            "supported": bool(spec.get("supported", True)),
            "experimental": bool(spec.get("experimental", False)),
            "unsupported_reason": str(spec.get("unsupported_reason", "")),
            "supports_custom_labels": bool(spec.get("supports_custom_labels", False)),
            "languages": list(spec.get("languages", [])),
            "description": spec.get("description", ""),
            "installed": installed,
            "downloaded": installed,
            "status": effective_status,
            "progress_pct": 100.0 if effective_status == "installed" else float(dl.get("progress_pct", 0.0)),
            "progress": 100.0 if effective_status == "installed" else float(dl.get("progress_pct", 0.0)),
            "bytes_downloaded": int(dl.get("bytes_downloaded", 0)),
            "bytes_total": int(dl.get("bytes_total", 0)),
            "current_file": str(dl.get("current_file", "")),
            "error": "" if effective_status == "installed" else str(dl.get("error", "")),
            "installed_at": manifest.get("installed_at") if manifest else None,
            "disk_bytes": self._disk_bytes(model_id) if installed else 0,
            "sha256_verified": sha_verified,
            "files_verified": files_meta,
        }

    def list_models(self) -> list[dict[str, Any]]:
        return [self._entry_view(mid) for mid in self._catalog]

    def get_model(self, model_id: str) -> dict[str, Any]:
        return self._entry_view(model_id)

    def get_status(self, *, force_refresh_runtime: bool = False) -> dict[str, Any]:
        rt = self.check_runtime(force_refresh=force_refresh_runtime)
        models = self.list_models()
        return {
            "ok": True,
            "runtime_available": rt["runtime_available"],
            "runtime": rt,
            "hf_endpoint": self.hf_endpoint,
            "models": models,
            "installed_models": [m["id"] for m in models if m["installed"]],
        }

    def _build_opener(
        self,
        redirect_handler: _SafeHttpsRedirectHandler | None = None,
        *,
        bypass_proxy: bool = False,
    ):
        if self._opener is not None:
            return self._opener
        handler = redirect_handler or _SafeHttpsRedirectHandler(
            allow_loopback_for_test=self._allow_loopback_for_test
        )
        handlers: list[Any] = [
            urlrequest.HTTPSHandler(context=_build_ssl_context()),
            handler,
        ]
        if bypass_proxy:
            handlers.insert(0, urlrequest.ProxyHandler({}))
        return urlrequest.build_opener(*handlers)

    def _download_worker(
        self,
        model_id: str,
        endpoint: str,
        cancel_ev: threading.Event,
        *,
        require_sha256: bool = False,
    ) -> None:
        spec = self._catalog[model_id]
        mdir = self.model_dir(model_id)
        repo_id = spec["repo_id"]
        default_rev = str(spec.get("revision") or "main").strip()
        files_spec = spec.get("files", [])
        verified_files: dict[str, dict[str, Any]] = {}
        cumulative_bytes = 0

        try:
            if self.models_dir.is_symlink() or mdir.is_symlink():
                raise ValueError("refused to download into symlink privacy models directory")
            ensure_private_dir(mdir, parents=True, exist_ok=True)
            total_files = max(1, len(files_spec))

            for file_idx, fdesc in enumerate(files_spec):
                if cancel_ev.is_set():
                    raise InterruptedError("download cancelled")
                filename = fdesc["filename"]
                if "/" in filename or "\\" in filename or ".." in filename:
                    raise ValueError(f"invalid model filename: {filename}")
                file_rev = str(fdesc.get("revision") or default_rev or "main").strip()
                if not _SAFE_REVISION_RE.fullmatch(file_rev):
                    raise ValueError(f"invalid model revision for {filename}: {file_rev}")
                candidates = fdesc.get("remote_candidates") or [filename]
                raw_expected = fdesc.get("sha256")
                expected_sha = str(raw_expected).strip().lower() if raw_expected else None
                if expected_sha is not None and not _SHA256_HEX_RE.fullmatch(expected_sha):
                    raise ValueError(f"invalid catalog sha256 digest for {filename}")
                must_verify_sha = bool(require_sha256 or fdesc.get("require_sha256", False))

                with self._lock:
                    st = self._downloads.get(model_id, {})
                    st["current_file"] = filename
                    self._downloads[model_id] = st

                last_exc: Exception | None = None
                downloaded_ok = False
                for rel_remote in candidates:
                    if cancel_ev.is_set():
                        raise InterruptedError("download cancelled")
                    if ".." in str(rel_remote).split("/"):
                        raise ValueError(f"invalid remote model path: {rel_remote}")
                    url = f"{endpoint}/{repo_id}/resolve/{file_rev}/{rel_remote}"
                    req = urlrequest.Request(
                        url,
                        headers={"User-Agent": "Avalon-RelayDesk-PrivacyModelManager/1.0"},
                    )
                    redirect_handler = _SafeHttpsRedirectHandler(
                        allow_loopback_for_test=self._allow_loopback_for_test
                    )
                    use_no_proxy = (
                        self._allow_loopback_for_test
                        and _is_loopback_host(urlparse.urlsplit(endpoint).hostname)
                    )
                    opener = self._build_opener(redirect_handler=redirect_handler, bypass_proxy=use_no_proxy)
                    part_path = mdir / f".{filename}.{uuid.uuid4().hex[:8]}.part"
                    try:
                        with closing(opener.open(req, timeout=30.0)) as resp:
                            resp_headers = getattr(resp, "headers", None)
                            raw_len = resp_headers.get("Content-Length") if resp_headers else None
                            file_total = int(raw_len) if raw_len and str(raw_len).isdigit() else 0
                            remote_etag_sha = _extract_header_sha256(resp_headers) or redirect_handler.captured_etag_sha256
                            hasher = hashlib.sha256()
                            file_bytes = 0
                            with open(part_path, "wb") as handle:
                                while True:
                                    if cancel_ev.is_set():
                                        raise InterruptedError("download cancelled")
                                    chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                                    if not chunk:
                                        break
                                    handle.write(chunk)
                                    hasher.update(chunk)
                                    file_bytes += len(chunk)
                                    file_frac = (file_bytes / file_total) if file_total > 0 else 0.5
                                    overall_pct = min(
                                        99.0,
                                        round(((file_idx + min(1.0, file_frac)) / total_files) * 100.0, 1),
                                    )
                                    with self._lock:
                                        st = self._downloads.get(model_id, {})
                                        st["bytes_downloaded"] = cumulative_bytes + file_bytes
                                        if file_total > 0:
                                            st["bytes_total"] = max(int(st.get("bytes_total", 0)), cumulative_bytes + file_total)
                                        st["progress_pct"] = overall_pct
                                        self._downloads[model_id] = st
                            if file_total > 0 and file_bytes != file_total:
                                part_path.unlink(missing_ok=True)
                                raise ValueError(
                                    f"incomplete download for {filename}: expected {file_total} bytes, got {file_bytes}"
                                )
                            digest = hasher.hexdigest()
                            file_sha_verified = False
                            verification_source = "unverified"
                            if expected_sha is not None:
                                if digest.lower() != expected_sha:
                                    part_path.unlink(missing_ok=True)
                                    raise ValueError(
                                        f"SHA-256 verification failed for {filename}: "
                                        f"expected {expected_sha[:12]}..., got {digest[:12]}..."
                                    )
                                if remote_etag_sha is not None and digest.lower() != remote_etag_sha:
                                    part_path.unlink(missing_ok=True)
                                    raise ValueError(
                                        f"Remote ETag SHA-256 mismatch for {filename}: "
                                        f"header {remote_etag_sha[:12]}..., got {digest[:12]}..."
                                    )
                                file_sha_verified = True
                                verification_source = "catalog_sha256"
                            elif remote_etag_sha is not None:
                                if digest.lower() != remote_etag_sha:
                                    part_path.unlink(missing_ok=True)
                                    raise ValueError(
                                        f"Remote ETag SHA-256 verification failed for {filename}: "
                                        f"expected {remote_etag_sha[:12]}..., got {digest[:12]}..."
                                    )
                                file_sha_verified = True
                                verification_source = "remote_etag"
                            elif must_verify_sha:
                                part_path.unlink(missing_ok=True)
                                raise ValueError(
                                    f"SHA-256 verification required for {filename}, "
                                    "but neither catalog sha256 nor remote X-Linked-Etag SHA-256 was provided"
                                )

                            target_file = mdir / filename
                            if target_file.is_symlink():
                                part_path.unlink(missing_ok=True)
                                raise ValueError(f"refused to overwrite symlink model file: {filename}")
                            atomic_replace(part_path, target_file)
                            cumulative_bytes += file_bytes
                            verified_files[filename] = {
                                "sha256": digest,
                                "sha256_verified": file_sha_verified,
                                "verification_source": verification_source,
                                "revision": file_rev,
                                "bytes": file_bytes,
                                "remote_path": rel_remote,
                            }
                            downloaded_ok = True
                            break
                    except urlerror.HTTPError as exc:
                        part_path.unlink(missing_ok=True)
                        last_exc = exc
                        if exc.code == 404 and len(candidates) > 1:
                            continue
                        raise
                    except BaseException:
                        part_path.unlink(missing_ok=True)
                        raise

                if not downloaded_ok:
                    if last_exc is not None:
                        raise last_exc
                    raise RuntimeError(f"failed to download {filename}")

            if cancel_ev.is_set():
                raise InterruptedError("download cancelled")

            all_sha_verified = bool(verified_files) and all(
                bool(meta.get("sha256_verified")) for meta in verified_files.values()
            )
            manifest = {
                "model_id": model_id,
                "repo_id": repo_id,
                "revision": default_rev,
                "license": spec["license"],
                "engine": spec["engine"],
                "supported": bool(spec.get("supported", True)),
                "experimental": bool(spec.get("experimental", False)),
                "supports_custom_labels": bool(spec.get("supports_custom_labels", False)),
                "sha256_verified": all_sha_verified,
                "installed_at": _utc_now_iso(),
                "files": verified_files,
            }
            atomic_write_text(
                mdir / "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                mode=0o600,
                create_parents=True,
            )
            with self._lock:
                self._downloads[model_id] = {
                    "status": "installed",
                    "progress_pct": 100.0,
                    "bytes_downloaded": cumulative_bytes,
                    "bytes_total": cumulative_bytes,
                    "current_file": "",
                    "error": "",
                }
        except InterruptedError:
            with self._lock:
                self._downloads.pop(model_id, None)
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {str(exc)[:240]}"
            with self._lock:
                self._downloads[model_id] = {
                    "status": "error",
                    "progress_pct": 0.0,
                    "bytes_downloaded": cumulative_bytes,
                    "bytes_total": 0,
                    "current_file": "",
                    "error": err_text,
                }
        finally:
            with self._lock:
                self._threads.pop(model_id, None)
                self._cancel_events.pop(model_id, None)

    def start_download(
        self,
        model_id: str,
        *,
        hf_endpoint: str | None = None,
        wait: bool = False,
        require_sha256: bool | None = None,
        allow_experimental: bool = False,
    ) -> dict[str, Any]:
        """Start background streaming download with progress tracking and SHA-256 verification."""
        spec = self._require_spec(model_id)
        if spec.get("supported") is False and not allow_experimental:
            raise ValueError(
                str(spec.get("unsupported_reason") or f"privacy model {model_id} is experimental and not yet supported")
            )
        endpoint = (
            _validate_download_base_url(hf_endpoint, allow_loopback_for_test=self._allow_loopback_for_test)
            if hf_endpoint
            else self.hf_endpoint
        )
        eff_require_sha = self.require_sha256 if require_sha256 is None else bool(require_sha256)

        with self._lock:
            existing = self._threads.get(model_id)
            if existing is not None and existing.is_alive():
                thread = existing
            else:
                cancel_ev = threading.Event()
                self._cancel_events[model_id] = cancel_ev
                self._downloads[model_id] = {
                    "status": "downloading",
                    "progress_pct": 0.0,
                    "bytes_downloaded": 0,
                    "bytes_total": 0,
                    "current_file": "",
                    "error": "",
                }
                thread = threading.Thread(
                    target=self._download_worker,
                    args=(model_id, endpoint, cancel_ev),
                    kwargs={"require_sha256": eff_require_sha},
                    name=f"privacy-dl-{model_id}",
                    daemon=True,
                )
                self._threads[model_id] = thread
                thread.start()

        if wait:
            thread.join(timeout=60.0)
        return self._entry_view(model_id)

    def delete_model(self, model_id: str, *, join_timeout_s: float = 5.0) -> dict[str, Any]:
        """Cancel any active download and delete `<state_dir>/models/<model_id>/` safely."""
        self._require_spec(model_id)
        with self._lock:
            ev = self._cancel_events.get(model_id)
            if ev is not None:
                ev.set()
            thread = self._threads.get(model_id)
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.01, float(join_timeout_s)))
            if thread.is_alive():
                return {
                    "ok": False,
                    "deleted": False,
                    "model_id": model_id,
                    "error": "downloading_still_cancelling",
                }

        with self._lock:
            active = self._threads.get(model_id)
            if active is not None and active.is_alive():
                return {
                    "ok": False,
                    "deleted": False,
                    "model_id": model_id,
                    "error": "downloading_still_cancelling",
                }
            self._downloads.pop(model_id, None)

        if self.models_dir.is_symlink():
            raise ValueError("refused to delete inside symlink privacy models directory")
        mdir = self.model_dir(model_id)
        if mdir.is_symlink():
            raise ValueError("refused to delete symlink privacy model directory")
        deleted = False
        if mdir.exists():
            root_real = Path(os.path.realpath(self.models_dir))
            target_real = Path(os.path.realpath(mdir))
            if target_real == root_real or not target_real.is_relative_to(root_real):
                raise ValueError("refused to delete path outside privacy models directory")
            shutil.rmtree(mdir, ignore_errors=False)
            deleted = True
        return {"ok": True, "deleted": deleted, "model_id": model_id}


# ---------------------------------------------------------------------------
# Subprocess JSON-Line Transport Helper (Windows & POSIX Safe Timeout + Idle Reap)
# ---------------------------------------------------------------------------

class _JsonLineWorkerClient:
    """Thread-safe persistent subprocess client using newline-delimited JSON with idle auto-reap."""

    def __init__(
        self,
        command: list[str],
        *,
        idle_timeout_s: float = 300.0,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
    ):
        self._command = list(command)
        self._idle_timeout_s = max(0.05, float(idle_timeout_s))
        self._cwd = os.fspath(cwd) if cwd else None
        self._env = dict(env) if env is not None else None

        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._out_queue: queue.Queue[str | None] | None = None
        self._reader: threading.Thread | None = None
        self._last_used = 0.0
        self._closed = False
        self._reaper_timer: threading.Timer | None = None

    def _schedule_idle_reap_locked(self) -> None:
        if self._reaper_timer is not None:
            self._reaper_timer.cancel()
            self._reaper_timer = None
        if self._proc is None or self._closed:
            return
        timer = threading.Timer(self._idle_timeout_s, self._idle_reap_check)
        timer.daemon = True
        timer.start()
        self._reaper_timer = timer

    def _idle_reap_check(self) -> None:
        with self._lock:
            if self._proc is None:
                return
            if time.monotonic() - self._last_used >= self._idle_timeout_s:
                self._stop_locked()
            else:
                self._schedule_idle_reap_locked()

    def _stop_locked(self) -> None:
        if self._reaper_timer is not None:
            self._reaper_timer.cancel()
            self._reaper_timer = None
        proc = self._proc
        reader = self._reader
        self._proc = None
        self._out_queue = None
        self._reader = None
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
            terminate_process_tree(proc, force=True)
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
            if reader is not None and reader.is_alive():
                reader.join(timeout=1.0)
            try:
                if proc.stdout is not None and not proc.stdout.closed:
                    proc.stdout.close()
            except OSError:
                pass

    def _ensure_started_locked(self) -> tuple[subprocess.Popen, queue.Queue[str | None]]:
        if self._closed:
            raise PrivacyBackendError("worker client is closed")
        if self._proc is not None and self._proc.poll() is None and self._out_queue is not None:
            return self._proc, self._out_queue
        self._stop_locked()
        try:
            proc = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self._cwd,
                env=self._env,
                start_new_session=(os.name != "nt"),
                creationflags=windows_creationflags(),
            )
        except OSError as exc:
            raise PrivacyBackendError(f"failed to launch worker subprocess: {exc}") from exc

        q: queue.Queue[str | None] = queue.Queue()

        def _pump():
            try:
                assert proc.stdout is not None
                for raw in proc.stdout:
                    q.put(raw.decode("utf-8", errors="replace"))
            except Exception:
                pass
            finally:
                q.put(None)

        reader = threading.Thread(target=_pump, name="privacy-worker-stdout", daemon=True)
        reader.start()
        self._proc = proc
        self._out_queue = q
        self._reader = reader
        self._last_used = time.monotonic()
        self._schedule_idle_reap_locked()
        return proc, q

    def request(self, payload: dict[str, Any], *, timeout_s: float = 2.0) -> dict[str, Any]:
        with self._lock:
            proc, q = self._ensure_started_locked()
            self._last_used = time.monotonic()
            wire = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            try:
                assert proc.stdin is not None
                proc.stdin.write(wire)
                proc.stdin.flush()
            except OSError as exc:
                self._stop_locked()
                raise PrivacyBackendError(f"failed writing to privacy worker: {exc}") from exc

            try:
                line = q.get(timeout=max(0.05, float(timeout_s)))
            except queue.Empty:
                self._stop_locked()
                raise PrivacyBackendError(f"privacy worker timed out after {timeout_s:.2f}s") from None

            if line is None:
                self._stop_locked()
                raise PrivacyBackendError("privacy worker exited unexpectedly")

            self._last_used = time.monotonic()
            self._schedule_idle_reap_locked()
            try:
                resp = json.loads(line)
            except ValueError as exc:
                self._stop_locked()
                raise PrivacyBackendError(f"invalid JSON from privacy worker: {exc}") from exc
            if not isinstance(resp, dict):
                raise PrivacyBackendError("privacy worker returned non-object JSON")
            return resp

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop_locked()


def _parse_worker_spans(text: str, raw_spans: Any, *, source: str, rule_prefix: str) -> list[PiiSpan]:
    out: list[PiiSpan] = []
    if not isinstance(raw_spans, list):
        return out
    for item in raw_spans:
        if not isinstance(item, dict):
            continue
        start = item.get("start")
        end = item.get("end")
        if type(start) is not int or type(end) is not int:
            continue
        trimmed = trim_span_boundaries(text, start, end)
        if trimmed is None:
            continue
        ts, te = trimmed
        etype = normalize_entity_type(item.get("entity_type") or item.get("type") or item.get("label") or "PII_CUSTOM")
        raw_label = str(item.get("label") or item.get("entity_type") or "ner")
        score = float(item.get("score", item.get("confidence", 0.9)))
        out.append(PiiSpan(
            start=ts,
            end=te,
            entity_type=etype,
            rule=f"{rule_prefix}:{raw_label}",
            text=text[ts:te],
            confidence=score,
            source=source,
        ))
    return out


# ---------------------------------------------------------------------------
# Backend 1: OnnxPiiBackend (Persistent privacy_onnx_worker.py Subprocess)
# ---------------------------------------------------------------------------

class OnnxPiiBackend(PiiDetectorBackend):
    """Pluggable L2 PII backend driving persistent `desk/privacy_onnx_worker.py` subprocess."""

    def __init__(
        self,
        *,
        model_id: str = "cheezone-pii-cjk-en-small-int8",
        model_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
        python_executable: str | Path | None = None,
        worker_command: list[str] | None = None,
        threshold: float = 0.5,
        timeout_s: float = 2.0,
        idle_timeout_s: float = 300.0,
    ):
        spec = PRIVACY_MODEL_CATALOG.get(model_id)
        if spec is not None and spec.get("supported") is False:
            raise ValueError(
                str(spec.get("unsupported_reason") or GLINER2_UNSUPPORTED_REASON)
            )
        if "gliner" in str(model_id or "").strip().lower():
            raise ValueError(GLINER2_UNSUPPORTED_REASON)
        self.model_id = model_id
        self.threshold = float(threshold)
        self.timeout_s = float(timeout_s)
        self.idle_timeout_s = float(idle_timeout_s)

        if model_dir is not None:
            self.model_dir = Path(model_dir)
        elif state_dir is not None:
            self.model_dir = Path(state_dir) / "models" / model_id
        else:
            self.model_dir = None

        if worker_command is not None:
            cmd = list(worker_command)
        else:
            py_exe = Path(python_executable) if python_executable else None
            if py_exe is None and state_dir is not None:
                py_exe = resolve_venv_python(state_dir, "privacy-venv")
            if py_exe is None:
                py_exe = default_python_executable()
            worker_script = Path(__file__).resolve().with_name("privacy_onnx_worker.py")
            cmd = [os.fspath(py_exe), "-X", "utf8", os.fspath(worker_script), "--model-id", model_id]
            if self.model_dir is not None:
                cmd.extend(["--model-dir", os.fspath(self.model_dir)])

        self._client = _JsonLineWorkerClient(cmd, idle_timeout_s=self.idle_timeout_s)

    def detect(self, text: str, custom_labels: list[str] | None = None) -> list[PiiSpan]:
        if not text:
            return []
        resp = self._client.request(
            {
                "id": uuid.uuid4().hex[:12],
                "op": "detect",
                "text": text,
                "custom_labels": list(custom_labels or []),
                "threshold": self.threshold,
            },
            timeout_s=self.timeout_s,
        )
        if not resp.get("ok"):
            raise PrivacyBackendError(str(resp.get("error") or resp.get("code") or "ONNX worker returned error"))
        return _parse_worker_spans(text, resp.get("spans"), source="l2_onnx", rule_prefix="onnx")

    def health(self) -> dict[str, Any]:
        try:
            resp = self._client.request({"id": uuid.uuid4().hex[:12], "op": "health"}, timeout_s=self.timeout_s)
            return {
                "ok": bool(resp.get("ready", resp.get("ok"))),
                "backend": "onnx",
                "model_id": self.model_id,
                "code": resp.get("code", ""),
                "error": resp.get("error", ""),
                "running": self._client.is_running,
            }
        except Exception as exc:
            return {
                "ok": False,
                "backend": "onnx",
                "model_id": self.model_id,
                "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                "running": self._client.is_running,
            }

    def info(self) -> dict[str, Any]:
        spec = PRIVACY_MODEL_CATALOG.get(self.model_id, {})
        return {
            "backend": "onnx",
            "model_id": self.model_id,
            "supports_custom_labels": bool(spec.get("supports_custom_labels", False)),
            "threshold": self.threshold,
            "idle_timeout_s": self.idle_timeout_s,
        }

    def close(self) -> None:
        self._client.close()


# ---------------------------------------------------------------------------
# Backend 2: OllamaPiiBackend (Loopback-Only JSON Entity Extractor)
# ---------------------------------------------------------------------------

class OllamaPiiBackend(PiiDetectorBackend):
    """Optional L2 PII backend calling a local loopback Ollama `/api/chat` model."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen2.5:1.5b",
        timeout_s: float = 3.0,
        opener: Any = None,
    ):
        parsed = urlparse.urlsplit(base_url.strip().rstrip("/"))
        if parsed.scheme not in {"http", "https"} or not _is_loopback_host(parsed.hostname):
            raise ValueError("OllamaPiiBackend strictly requires a loopback base_url (e.g. http://127.0.0.1:11434)")
        self.base_url = base_url.strip().rstrip("/")
        self.model = str(model or "qwen2.5:1.5b").strip()
        self.timeout_s = float(timeout_s)
        self._opener = opener

    def _get_opener(self):
        if self._opener is not None:
            return self._opener
        return urlrequest.build_opener(urlrequest.ProxyHandler({}))

    def detect(self, text: str, custom_labels: list[str] | None = None) -> list[PiiSpan]:
        if not text:
            return []
        extra_labels = ", ".join(custom_labels) if custom_labels else ""
        label_hint = "PERSON, ADDRESS, PHONE, EMAIL, ID_CARD, BANK_CARD, SECRET, CUSTOM"
        if extra_labels:
            label_hint += f", and custom labels: {extra_labels}"
        system_prompt = (
            "You are a strict PII extractor. Extract sensitive entities verbatim from the user text. "
            f"Allowed types: {label_hint}. "
            'Return ONLY valid JSON: {"entities": [{"text": "<exact substring>", "type": "<TYPE>"}]}. '
            "If none, return {\"entities\": []}."
        )
        body = json.dumps({
            "model": self.model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": text},
            ],
        }, ensure_ascii=False).encode("utf-8")
        req = urlrequest.Request(
            f"{self.base_url}/api/chat",
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with closing(self._get_opener().open(req, timeout=self.timeout_s)) as resp:
                raw = json.loads(resp.read(1024 * 1024).decode("utf-8"))
        except Exception as exc:
            raise PrivacyBackendError(f"Ollama PII call failed: {type(exc).__name__}: {exc}") from exc

        content = ""
        if isinstance(raw, dict):
            msg = raw.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                content = msg["content"]
            elif isinstance(raw.get("response"), str):
                content = raw["response"]
        if not content:
            return []
        try:
            parsed = json.loads(content)
        except ValueError as exc:
            raise PrivacyBackendError(f"Ollama returned non-JSON entity output: {exc}") from exc

        entities = parsed.get("entities") if isinstance(parsed, dict) else None
        if not isinstance(entities, list):
            return []

        spans: list[PiiSpan] = []
        seen_ranges: set[tuple[int, int]] = set()
        for item in entities:
            if not isinstance(item, dict):
                continue
            ent_text = item.get("text")
            ent_type = item.get("type") or item.get("label") or "PII_CUSTOM"
            if not isinstance(ent_text, str) or len(ent_text.strip()) < 2:
                continue
            needle = ent_text.strip()
            search_from = 0
            while True:
                idx = text.find(needle, search_from)
                if idx == -1:
                    break
                trimmed = trim_span_boundaries(text, idx, idx + len(needle))
                if trimmed is not None and trimmed not in seen_ranges:
                    seen_ranges.add(trimmed)
                    ts, te = trimmed
                    spans.append(PiiSpan(
                        start=ts,
                        end=te,
                        entity_type=normalize_entity_type(str(ent_type)),
                        rule=f"ollama:{ent_type}",
                        text=text[ts:te],
                        confidence=0.85,
                        source="l2_ollama",
                    ))
                search_from = idx + len(needle)
        spans.sort(key=lambda sp: sp.start)
        return spans

    def health(self) -> dict[str, Any]:
        req = urlrequest.Request(f"{self.base_url}/api/tags", method="GET")
        try:
            with closing(self._get_opener().open(req, timeout=min(self.timeout_s, 1.5))) as resp:
                data = json.loads(resp.read(256 * 1024).decode("utf-8"))
            models = [m.get("name", "") for m in (data.get("models") or []) if isinstance(m, dict)]
            has_model = any(m == self.model or m.startswith(self.model + ":") for m in models)
            return {
                "ok": True,
                "backend": "ollama",
                "base_url": self.base_url,
                "model": self.model,
                "model_available": has_model,
            }
        except Exception as exc:
            return {
                "ok": False,
                "backend": "ollama",
                "base_url": self.base_url,
                "model": self.model,
                "error": f"{type(exc).__name__}: {str(exc)[:160]}",
            }

    def info(self) -> dict[str, Any]:
        return {
            "backend": "ollama",
            "model_id": self.model,
            "base_url": self.base_url,
            "supports_custom_labels": True,
        }


# ---------------------------------------------------------------------------
# Backend 3: PfServePiiBackend (`privacy-filter.cpp` `pf-serve` Adapter)
# ---------------------------------------------------------------------------

class PfServePiiBackend(PiiDetectorBackend):
    """Adapter for `privacy-filter.cpp` (`pf-serve`) stdin/stdout JSON-line sidecar protocol."""

    def __init__(
        self,
        *,
        binary_path: str | Path = "pf-serve",
        model_path: str | Path | None = None,
        extra_args: list[str] | None = None,
        worker_command: list[str] | None = None,
        timeout_s: float = 2.0,
        idle_timeout_s: float = 300.0,
    ):
        self.binary_path = str(binary_path or "pf-serve")
        self.model_path = Path(model_path) if model_path else None
        self.timeout_s = float(timeout_s)
        self.idle_timeout_s = float(idle_timeout_s)

        self._custom_worker_command = worker_command is not None
        if worker_command is not None:
            cmd = list(worker_command)
        else:
            cmd = [self.binary_path]
            if self.model_path is not None:
                cmd.extend(["--model", os.fspath(self.model_path)])
            if extra_args:
                cmd.extend(str(a) for a in extra_args)
        self._command = cmd
        self._client = _JsonLineWorkerClient(cmd, idle_timeout_s=self.idle_timeout_s)

    def _resolve_executable(self) -> str | None:
        exe = self._command[0]
        if Path(exe).is_file():
            return exe
        return which_cross_platform(exe)

    def _binary_available(self) -> bool:
        return self._resolve_executable() is not None

    def detect(self, text: str, custom_labels: list[str] | None = None) -> list[PiiSpan]:
        if not text:
            return []
        resolved_exe = self._resolve_executable()
        if resolved_exe is None:
            raise PrivacyBackendError(f"pf-serve binary not found: {self._command[0]}")
        if not self._custom_worker_command and resolved_exe != self._command[0]:
            with self._client._lock:
                self._command[0] = resolved_exe
                if not (self._client._proc is not None and self._client._proc.poll() is None):
                    self._client._command[0] = resolved_exe
        payload: dict[str, Any] = {"text": text}
        if custom_labels:
            payload["labels"] = list(custom_labels)
        resp = self._client.request(payload, timeout_s=self.timeout_s)
        if resp.get("ok") is False or resp.get("error"):
            raise PrivacyBackendError(str(resp.get("error") or "pf-serve returned error"))
        raw_spans = resp.get("spans")
        if raw_spans is None:
            raw_spans = resp.get("entities")
        if raw_spans is None:
            raw_spans = resp.get("detections")
        return _parse_worker_spans(text, raw_spans, source="l2_pf_serve", rule_prefix="pf_serve")

    def health(self) -> dict[str, Any]:
        avail = self._binary_available()
        model_ok = self.model_path is None or self.model_path.is_file()
        return {
            "ok": avail and model_ok,
            "backend": "pf_serve",
            "binary_available": avail,
            "model_available": model_ok,
            "running": self._client.is_running,
        }

    def info(self) -> dict[str, Any]:
        return {
            "backend": "pf_serve",
            "model_id": self.model_path.name if self.model_path else "pf-serve",
            "supports_custom_labels": False,
            "idle_timeout_s": self.idle_timeout_s,
        }

    def close(self) -> None:
        self._client.close()


# ---------------------------------------------------------------------------
# Backend Factory
# ---------------------------------------------------------------------------

def create_pii_backend(
    backend: str | PiiDetectorBackend | None,
    options: dict[str, Any] | None = None,
    *,
    state_dir: str | Path | None = None,
    allow_command_overrides: bool = False,
) -> PiiDetectorBackend | None:
    """Instantiate a configured L2 `PiiDetectorBackend` (or pass through an existing instance)."""
    if backend is None:
        return None
    if isinstance(backend, PiiDetectorBackend):
        return backend
    if not isinstance(backend, str):
        raise ValueError("l2_backend must be a backend name string or PiiDetectorBackend instance")
    kind = backend.strip().lower()
    if kind in {"", "none", "off", "disabled"}:
        return None

    opts = dict(options or {})
    if not allow_command_overrides:
        for forbidden_key in _FORBIDDEN_BACKEND_COMMAND_KEYS:
            if forbidden_key in opts and opts[forbidden_key] is not None:
                raise ValueError(
                    f"privacy L2 backend config forbids untrusted command option: {forbidden_key}"
                )

    timeout_s = float(opts.get("l2_timeout_s", opts.get("timeout_s", 2.0)))
    idle_timeout_s = float(opts.get("idle_timeout_s", 300.0))

    if kind == "onnx":
        model_id = str(opts.get("l2_model_id") or opts.get("model_id") or "cheezone-pii-cjk-en-small-int8")
        return OnnxPiiBackend(
            model_id=model_id,
            model_dir=opts.get("model_dir"),
            state_dir=state_dir,
            python_executable=opts.get("python_executable") if allow_command_overrides else None,
            worker_command=opts.get("worker_command") if allow_command_overrides else None,
            threshold=float(opts.get("threshold", 0.5)),
            timeout_s=timeout_s,
            idle_timeout_s=idle_timeout_s,
        )
    if kind == "ollama":
        return OllamaPiiBackend(
            base_url=str(opts.get("ollama_url") or opts.get("base_url") or "http://127.0.0.1:11434"),
            model=str(opts.get("ollama_model") or opts.get("model") or "qwen2.5:1.5b"),
            timeout_s=timeout_s,
        )
    if kind in {"pf_serve", "pf-serve"}:
        return PfServePiiBackend(
            binary_path=(opts.get("pf_serve_bin") or opts.get("binary_path") or "pf-serve") if allow_command_overrides else "pf-serve",
            model_path=(opts.get("pf_serve_model") or opts.get("model_path")) if allow_command_overrides else None,
            extra_args=opts.get("extra_args") if allow_command_overrides else None,
            worker_command=opts.get("worker_command") if allow_command_overrides else None,
            timeout_s=timeout_s,
            idle_timeout_s=idle_timeout_s,
        )
    raise ValueError(f"unsupported privacy l2_backend: {backend}")
