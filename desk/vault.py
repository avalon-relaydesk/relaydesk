"""Authoritative local Vault storage, controlled repository mirroring, and DLP/path guards.

Storage layout under `<state>/vault/`:
  - `blobs/sha256/<ab>/<sha256>`: immutable content-addressed blobs
  - `docs/`: general project documents
  - `handoffs/`: structured handoff documents & migrated legacy bodies
  - `attachments/`: attachment payloads
  - `.quarantine/`: quarantined staging area

Security invariants:
  - Atomic writes + restrictive private permissions via `desk.fs_compat`.
  - Strict anti-traversal, anti-absolute-path, anti-symlink (`O_NOFOLLOW` + `realpath` prefix lock),
    and forbidden executable extension + safe extension allowlist checks.
  - Fail-Closed DLP on both write and outbound read (PRIVATE_MATERIAL + private keys / tokens /
    AuthKeys / CSRF tokens / host absolute paths).
  - `local_path` and `mirror_path` are NEVER persisted in `project_memory` / `vault_blobs` or
    emitted to cross-node sync; they are computed dynamically only when `include_local_path=True`.
  - Controlled repository mirroring (Decision 4): writes `<repo>/.avalon/handoffs/<date>-<slug>.md`
    ONLY when `project` is bound in `bound_projects` with `allow_mirror=1`, `.avalon/` is verified
    ignored by `.gitignore` / `.git/info/exclude`, and resolved target stays strictly inside repo.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
import subprocess
from urllib.parse import parse_qs

from . import handoff_ledger
from .cloud_actor import canonical_id
from .fs_compat import atomic_write_bytes, ensure_private_dir, windows_creationflags
from .handoff_ledger import (
    MAX_PROJECT_MEMORY_SUMMARY_CHARS,
    PROJECT_RE,
    _row_to_project_memory,
    delete_project_memory_fts,
    ensure_schema,
    search_project_memory_rows,
    setup as setup_handoff_ledger,
    truncate_summary,
    upsert_project_memory_fts,
)
from .public_text import PRIVATE_MATERIAL
from .store import Fault, as_json, string, timestamp, uid


VAULT_SUBDIRS: tuple[str, ...] = (
    "blobs/sha256",
    "docs",
    "handoffs",
    "attachments",
    ".quarantine",
)

VAULT_DOC_KINDS: frozenset[str] = frozenset({
    "handoff",
    "doc",
    "docs",
    "attachment",
    "status",
    "decisions",
    "files",
    "diff",
    "blockers",
    "commands",
    "verification",
    "architecture",
    "constraints",
    "report",
    "spec",
    "note",
    "memory",
})

ALLOWED_VAULT_STATUSES: frozenset[str] = frozenset({
    "active",
    "superseded",
    "migrated_legacy",
    "archived",
    "all",
})

FORBIDDEN_EXECUTABLE_SUFFIXES: frozenset[str] = frozenset({
    ".exe", ".bat", ".cmd", ".ps1", ".psm1", ".psd1",
    ".sh", ".bash", ".zsh", ".ksh", ".csh",
    ".vbs", ".vbe", ".js", ".jse", ".mjs", ".cjs", ".wsf", ".wsh",
    ".msi", ".msp", ".mst", ".dll", ".so", ".dylib", ".scr", ".com", ".pif",
    ".cpl", ".hta", ".jar", ".app", ".dmg", ".pkg", ".deb", ".rpm",
    ".lnk", ".url", ".reg", ".inf",
    ".py", ".pyc", ".pyw", ".rb", ".pl", ".php", ".asp", ".aspx", ".jsp",
    ".elf", ".bin", ".run",
})

ALLOWED_VAULT_SUFFIXES: frozenset[str] = frozenset({
    ".md", ".markdown", ".txt", ".json", ".jsonl", ".yaml", ".yml",
    ".toml", ".csv", ".tsv", ".xml", ".log", ".diff", ".patch",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".pdf",
})

FORBIDDEN_EXECUTABLE_MIME_TYPES: frozenset[str] = frozenset({
    "application/x-msdownload",
    "application/x-msdos-program",
    "application/x-sh",
    "application/x-shellscript",
    "application/x-executable",
    "application/x-bat",
    "application/x-powershell",
    "application/javascript",
    "text/javascript",
    "application/x-msi",
    "application/java-archive",
    "application/x-dosexec",
})

_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset({
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
})

MAX_VAULT_DOC_BYTES = 4 * 1024 * 1024
MAX_READ_LIMIT_BYTES = 1024 * 1024
DEFAULT_READ_LIMIT_BYTES = 65536
MAX_TAGS = 24
MAX_TAG_LEN = 64
MAX_DOC_KEY_LEN = 160
MAX_TITLE_LEN = 240
_SAFE_DOC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

# Outbound / Ingress Fail-Closed DLP patterns (layered on top of desk.public_text.PRIVATE_MATERIAL).
_DLP_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(
        r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|PGP PRIVATE KEY BLOCK|CERTIFICATE)-----",
        re.IGNORECASE,
    )),
    ("cloud_or_api_token", re.compile(
        r"\b(?:ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z\-_]{30,}|AKIA[0-9A-Z]{16}"
        r"|tskey-[A-Za-z0-9_-]{12,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,})\b"
    )),
    ("bearer_or_auth_header", re.compile(
        r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"
    )),
    ("authkey_or_secret_kv", re.compile(
        r"""(?i)\b(?:auth_?key|api_?key|secret_?key|private_?key|client_?secret|app_?secret"""
        r"""|access_?token|refresh_?token|session_?token|relay_?session|x-api-key"""
        r"""|authorization|passwd|password)\b["'\s]*[:=]\s*["']?[^\s"'`<>]{6,}"""
    )),
    ("csrf_or_session_cookie", re.compile(
        r"""(?i)(?:\b(?:csrf_?token|xsrf_?token|x-csrf-token|x-xsrf-token|csrftoken|relay_session)\b"""
        r"""["'\s]*[:=]\s*["']?[^\s"'`;<>]{6,})"""
    )),
    ("host_absolute_path", re.compile(
        r"""(?:[A-Za-z]:\\[^\s"'`<>|]+"""
        r"""|[A-Za-z]:/(?:Users|Windows|Program Files|ProgramData|AppData|home|root)/[^\s"'`<>|]*"""
        r"""|(?<![A-Za-z0-9:])(?:/home/|/root/|/Users/|/media/|/etc/(?:passwd|shadow|ssh)|/var/lib/avalon)[^\s"'`<>|]*)"""
    )),
)


def _is_junction(path: Path) -> bool:
    checker = getattr(os.path, "isjunction", None)
    if callable(checker):
        try:
            return bool(checker(path))
        except OSError:
            return False
    return False


def _is_link_or_junction(path: Path) -> bool:
    try:
        return path.is_symlink() or _is_junction(path)
    except OSError:
        return False


def vault_root(state_dir: Path | str) -> Path:
    """Return the authoritative Vault root directory (`<state>/vault`)."""
    if state_dir is None or not str(state_dir).strip():
        raise Fault(500, "未配置本机状态目录，无法定位 Vault 根目录")
    return Path(state_dir) / "vault"


def ensure_vault_dirs(state_dir: Path | str) -> Path:
    """Ensure `<state>/vault` and all authoritative subdirectories exist with private permissions."""
    root = vault_root(state_dir)
    ensure_private_dir(root, parents=True, exist_ok=True)
    for rel in VAULT_SUBDIRS:
        ensure_private_dir(root / rel, parents=True, exist_ok=True)
    return root


def scan_vault_dlp(text: str) -> tuple[bool, str]:
    """Fail-Closed DLP scanner. Returns `(is_clean, reason)`.

    Checks `PRIVATE_MATERIAL` plus private keys, tokens, AuthKeys, CSRF tokens, and host absolute paths.
    Any non-string input or internal error fails closed.
    """
    if not isinstance(text, str):
        return False, "DLP 仅接受可校验文本，已按 Fail-Closed 拦截"
    try:
        if PRIVATE_MATERIAL.search(text):
            return False, "命中 PRIVATE_MATERIAL 敏感凭据/私密路径规则"
        for rule_name, pattern in _DLP_RULES:
            if pattern.search(text):
                return False, f"命中 DLP 安全规则 ({rule_name})"
        return True, ""
    except Exception:
        return False, "DLP 扫描器内部异常，已按 Fail-Closed 拦截"


def check_vault_dlp(text: str, *, label: str = "content", status_code: int = 400) -> None:
    """Assert `text` passes Fail-Closed DLP, raising `Fault` without echoing sensitive payload."""
    clean, reason = scan_vault_dlp(text)
    if not clean:
        raise Fault(status_code, f"DLP 安全拦截（{label}）：{reason}")


def _check_suffix_safety(name: str, *, require_allowlist: bool) -> None:
    stripped = str(name or "").rstrip(" .")
    if not stripped:
        raise Fault(400, "文件名不能为空")
    if ":" in stripped or "\x00" in stripped:
        raise Fault(400, "文件名包含非法字符")
    suffixes = [s.lower() for s in PurePosixPath(stripped).suffixes]
    final_suffix = suffixes[-1] if suffixes else ""
    for suf in suffixes:
        if suf in FORBIDDEN_EXECUTABLE_SUFFIXES:
            raise Fault(400, f"禁止可执行文件后缀：{suf}")
    if require_allowlist:
        if not final_suffix or final_suffix not in ALLOWED_VAULT_SUFFIXES:
            raise Fault(400, f"文件后缀不在 Vault 安全白名单内：{final_suffix or '(无后缀)'}")


def validate_filename(filename: str) -> str:
    """Validate a single-segment safe Vault/mirror filename (no path separators, no executable suffix)."""
    if not isinstance(filename, str):
        raise Fault(400, "文件名必须为字符串")
    raw = filename.strip()
    if not raw or len(raw) > 180:
        raise Fault(400, "文件名长度无效")
    if _CTRL_RE.search(raw) or "/" in raw or "\\" in raw or ":" in raw or ".." in raw:
        raise Fault(400, "文件名禁止包含路径穿越或分隔符")
    if raw in {".", ".."} or raw.startswith("."):
        raise Fault(400, "文件名格式无效")
    stem_upper = PurePosixPath(raw.rstrip(" .")).stem.upper()
    if stem_upper in _WINDOWS_RESERVED_NAMES:
        raise Fault(400, "文件名命中系统保留设备名")
    _check_suffix_safety(raw, require_allowlist=True)
    return raw


def validate_safe_rel_path(
    root: Path,
    rel_path: str,
    *,
    allow_no_suffix: bool = False,
) -> Path:
    """Validate and resolve a vault-relative path strictly inside `root` without symlinks or traversal."""
    if not isinstance(rel_path, str):
        raise Fault(400, "路径必须为字符串")
    raw = rel_path.strip()
    if not raw or len(raw) > 300:
        raise Fault(400, "路径为空或过长")
    if _CTRL_RE.search(raw) or "\\" in raw or ":" in raw:
        raise Fault(400, "禁止反斜杠、盘符或控制字符路径")
    if raw.startswith(("/", "~")) or os.path.isabs(raw):
        raise Fault(400, "禁止绝对路径访问")
    if PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).is_absolute():
        raise Fault(400, "禁止绝对路径访问")

    parts = raw.split("/")
    if not parts or any(p in {"", ".", ".."} for p in parts):
        raise Fault(400, "禁止路径穿越（..）或空路径段")
    for seg in parts:
        if ".." in seg:
            raise Fault(400, "禁止路径穿越（..）")
        stem_upper = PurePosixPath(seg.rstrip(" .")).stem.upper()
        if stem_upper in _WINDOWS_RESERVED_NAMES:
            raise Fault(400, "路径段命中系统保留设备名")

    _check_suffix_safety(parts[-1], require_allowlist=(not allow_no_suffix))

    if _is_link_or_junction(root):
        raise Fault(403, "Vault 根目录不可为符号链接")
    root_real = Path(os.path.realpath(root))
    cur = root
    for seg in parts:
        cur = cur / seg
        if _is_link_or_junction(cur):
            raise Fault(403, "禁止符号链接穿透")

    target_real = Path(os.path.realpath(cur))
    if target_real == root_real or not target_real.is_relative_to(root_real):
        raise Fault(403, "目标路径超出 Vault 根目录边界")
    return cur


def _safe_read_bytes(root: Path, rel_path: str, *, allow_no_suffix: bool = False) -> bytes:
    target = validate_safe_rel_path(root, rel_path, allow_no_suffix=allow_no_suffix)
    if _is_link_or_junction(target):
        raise Fault(403, "禁止读取符号链接文件")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(target), flags)
    except FileNotFoundError as exc:
        raise Fault(404, "Vault 正文文件不存在") from exc
    except OSError as exc:
        raise Fault(403, "Vault 文件读取被安全策略拒绝") from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_VAULT_DOC_BYTES + 1)
    except OSError as exc:
        raise Fault(500, "读取 Vault 文件失败") from exc
    if len(data) > MAX_VAULT_DOC_BYTES:
        raise Fault(413, "Vault 文档体积超出安全读取上限")
    return data


def _safe_write_bytes(root: Path, rel_path: str, data: bytes, *, allow_no_suffix: bool = False) -> Path:
    target = validate_safe_rel_path(root, rel_path, allow_no_suffix=allow_no_suffix)
    ensure_private_dir(target.parent, parents=True, exist_ok=True)
    # Re-verify realpath and symlink invariant after parent dir creation.
    target = validate_safe_rel_path(root, rel_path, allow_no_suffix=allow_no_suffix)
    return atomic_write_bytes(target, data, mode=0o600, create_parents=False)


def _validate_doc_key(raw_doc_key: str) -> str:
    if raw_doc_key is None or raw_doc_key == "":
        return ""
    if not isinstance(raw_doc_key, str):
        raise Fault(400, "doc_key 必须为字符串")
    key = raw_doc_key.strip()
    if not key:
        return ""
    if len(key) > MAX_DOC_KEY_LEN:
        raise Fault(400, f"doc_key 长度不能超过 {MAX_DOC_KEY_LEN}")
    if _CTRL_RE.search(key) or ".." in key or "\\" in key or ":" in key:
        raise Fault(400, "doc_key 包含非法路径或穿越字符")
    if key.startswith(("/", "~", ".")):
        raise Fault(400, "doc_key 禁止绝对路径或隐藏路径前缀")
    if "/" in key:
        raise Fault(400, "doc_key 禁止包含路径分隔符")
    _check_suffix_safety(key, require_allowlist=False)
    check_vault_dlp(key, label="doc_key")
    return key


def derive_doc_key(title: str) -> str:
    """Derive a deterministic logical `doc_key` from a document title so updates version cleanly."""
    cleaned = re.sub(r"^#+\s*", "", str(title or "").strip())
    norm = re.sub(r"\s+", " ", cleaned).strip().lower()
    if not norm:
        return "untitled"
    ascii_part = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")[:36]
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return f"{ascii_part}-{digest}" if ascii_part else f"doc-{digest}"


def safe_slug(raw: str, *, fallback: str = "doc") -> str:
    """Convert arbitrary title/doc_key into a portable, safe ASCII filename slug."""
    cleaned = re.sub(r"^#+\s*", "", str(raw or "").strip())
    # Drop known safe extension before slugifying so `.md` isn't turned into `-md`.
    base = re.sub(r"\.(?:md|markdown|txt|json|yaml|yml)$", "", cleaned, flags=re.IGNORECASE)
    ascii_part = re.sub(r"[^a-zA-Z0-9_-]+", "-", base).strip("-_").lower()[:44]
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8] if cleaned else ""
    if not ascii_part:
        slug = f"{fallback}-{digest}" if digest else fallback
    elif any(ord(ch) > 127 for ch in base):
        slug = f"{ascii_part}-{digest}"
    else:
        slug = ascii_part
    if slug.upper() in _WINDOWS_RESERVED_NAMES:
        slug = f"doc-{slug}"
    return slug[:64]


def _subdir_for_kind(kind: str) -> str:
    if kind == "handoff":
        return "handoffs"
    if kind == "attachment":
        return "attachments"
    return "docs"


def extract_title_from_content(content: str, *, fallback: str = "未命名文档") -> str:
    for line in str(content or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            heading = s.lstrip("#").strip()
            if heading:
                return heading[:MAX_TITLE_LEN]
        return s[:MAX_TITLE_LEN]
    return str(fallback or "未命名文档")[:MAX_TITLE_LEN]


def make_light_summary(
    title: str,
    content: str,
    *,
    explicit_summary: str = "",
    max_chars: int = MAX_PROJECT_MEMORY_SUMMARY_CHARS,
    max_bytes: int | None = None,
) -> str:
    """Build a compact light-index summary guaranteed within character and optional UTF-8 byte caps."""
    if explicit_summary and explicit_summary.strip():
        return truncate_summary(explicit_summary.strip(), max_chars=max_chars, max_bytes=max_bytes)
    lines: list[str] = []
    clean_title = re.sub(r"^#+\s*", "", str(title or "").strip())
    for raw_line in str(content or "").splitlines():
        line = re.sub(r"^#+\s*", "", raw_line).strip()
        if not line:
            continue
        if line == clean_title and not lines:
            continue
        lines.append(line)
        if sum(len(x) for x in lines) >= max_chars:
            break
    body_excerpt = " ".join(lines)
    if clean_title and body_excerpt:
        combined = f"{clean_title}：{body_excerpt}"
    else:
        combined = clean_title or body_excerpt or "Vault 文档索引"
    return truncate_summary(combined, max_chars=max_chars, max_bytes=max_bytes)


def _validate_project_alias(project: str) -> str:
    if not isinstance(project, str):
        raise Fault(400, "项目别名必须为字符串")
    proj = project.strip()
    if not proj or len(proj) > 80 or not PROJECT_RE.fullmatch(proj):
        raise Fault(400, "项目别名格式无效")
    if ".." in proj or "\\" in proj or ":" in proj or proj.startswith("/"):
        raise Fault(400, "项目别名包含非法路径字符")
    check_vault_dlp(proj, label="project")
    return proj


def _validate_tags(tags: list[str] | None) -> list[str]:
    if tags is None:
        return []
    if not isinstance(tags, list) or len(tags) > MAX_TAGS:
        raise Fault(400, f"tags 须为最多 {MAX_TAGS} 项的字符串列表")
    out: list[str] = []
    seen: set[str] = set()
    for idx, raw in enumerate(tags):
        if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > MAX_TAG_LEN:
            raise Fault(400, f"tags[{idx}] 须为 1-{MAX_TAG_LEN} 字非空字符串")
        tag = raw.strip()
        check_vault_dlp(tag, label=f"tags[{idx}]")
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def _validate_kind(kind: str) -> str:
    if not isinstance(kind, str) or kind.strip() not in VAULT_DOC_KINDS:
        raise Fault(400, f"kind 须属于 {sorted(VAULT_DOC_KINDS)}")
    return kind.strip()


def _validate_mime_type(mime_type: str) -> str:
    if not isinstance(mime_type, str) or not mime_type.strip():
        return "text/markdown"
    clean = mime_type.strip().lower().split(";", 1)[0].strip()
    if clean in FORBIDDEN_EXECUTABLE_MIME_TYPES:
        raise Fault(400, f"禁止可执行 MIME 类型：{clean}")
    if len(clean) > 120 or "/" not in clean or _CTRL_RE.search(clean):
        raise Fault(400, "mime_type 格式无效")
    return clean


def _require_vault_actor(store, actor: str) -> dict:
    store.check_access(actor)
    if store.is_collaborator(actor):
        raise Fault(403, "协作者无权访问 Vault 项目文档")
    return store._identity(actor)


def _require_owner(store, actor: str) -> dict:
    store.check_access(actor)
    if actor != store.owner_id:
        raise Fault(403, "仅机主可管理项目仓库绑定")
    return store._identity(actor)


def _parse_gitignore_ignores_avalon(repo_path: Path) -> tuple[bool, str]:
    """Fallback parser checking `.git/info/exclude` and `.gitignore` for `.avalon/` ignore rules."""
    files = [
        repo_path / ".git" / "info" / "exclude",
        repo_path / ".gitignore",
    ]
    positive_patterns = {
        ".avalon",
        ".avalon/",
        "/.avalon",
        "/.avalon/",
        ".avalon/*",
        ".avalon/**",
        "/.avalon/*",
        "/.avalon/**",
        "**/.avalon",
        "**/.avalon/",
        "**/.avalon/*",
        "**/.avalon/**",
        ".avalon/handoffs",
        ".avalon/handoffs/",
        "/.avalon/handoffs",
        "/.avalon/handoffs/",
        ".avalon/handoffs/*",
        ".avalon/handoffs/**",
        "/.avalon/handoffs/*",
        "/.avalon/handoffs/**",
        ".avalon/handoffs/*.md",
        "/.avalon/handoffs/*.md",
    }
    negation_patterns = {
        "!.avalon",
        "!.avalon/",
        "!/.avalon",
        "!/.avalon/",
        "!.avalon/*",
        "!.avalon/**",
        "!/.avalon/*",
        "!/.avalon/**",
        "!.avalon/handoffs",
        "!.avalon/handoffs/",
        "!/.avalon/handoffs",
        "!/.avalon/handoffs/",
        "!.avalon/handoffs/*",
        "!.avalon/handoffs/*.md",
    }
    ignored = False
    matched_source = ""
    for cfg in files:
        if not cfg.exists() or _is_link_or_junction(cfg) or not cfg.is_file():
            continue
        try:
            raw_text = cfg.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in raw_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line in positive_patterns:
                ignored = True
                matched_source = cfg.name
            elif line in negation_patterns:
                ignored = False
                matched_source = ""
    if ignored:
        return True, f"通过 {matched_source} 确认已忽略 .avalon/"
    return False, "目标仓库未在 .gitignore 或 .git/info/exclude 中忽略 .avalon/，已拒绝镜像写入"


def verify_repo_gitignore_ignores_avalon(repo_path: Path | str) -> tuple[bool, str]:
    """Verify `<repo_path>` ignores `.avalon/handoffs/_probe.md` via `git check-ignore` or `.gitignore` fallback."""
    target = Path(repo_path)
    if not target.exists() or _is_link_or_junction(target) or not target.is_dir():
        return False, "目标仓库路径不存在、非目录或为符号链接，已拒绝镜像写入"
    try:
        proc = subprocess.run(
            ["git", "-C", os.fspath(target), "check-ignore", "-q", ".avalon/handoffs/_probe.md"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
            creationflags=windows_creationflags(),
        )
        if proc.returncode == 0:
            return True, "git check-ignore 确认目标仓库已忽略 .avalon/"
        if proc.returncode == 1:
            return False, "git check-ignore 确认目标仓库未忽略 .avalon/，已安全降级仅写 Vault"
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return _parse_gitignore_ignores_avalon(target)


def _lookup_bound_project(store, project_alias: str) -> dict | None:
    setup_handoff_ledger(store)
    with closing(store._connect()) as conn:
        row = conn.execute(
            "SELECT * FROM bound_projects WHERE project_alias=?",
            (project_alias,),
        ).fetchone()
        return dict(row) if row is not None else None


def _resolve_existing_mirror_path(
    store,
    project_alias: str,
    file_path: str,
    *,
    doc_key: str = "",
    created_at: str = "",
) -> str:
    """Dynamically compute existing `<repo>/.avalon/handoffs/<name>` if bound & safe; never persisted."""
    candidates: list[str] = []
    if file_path:
        try:
            candidates.append(validate_filename(PurePosixPath(file_path).name))
        except Fault:
            pass
    if doc_key and created_at:
        safe_date = re.sub(r"[^0-9-]", "", str(created_at)[:10])
        if safe_date:
            try:
                alt = validate_filename(f"{safe_date}-{safe_slug(doc_key)}.md")
                if alt not in candidates:
                    candidates.append(alt)
            except Fault:
                pass
    if not candidates:
        return ""
    bound = _lookup_bound_project(store, project_alias)
    if not bound or not bound.get("allow_mirror"):
        return ""
    repo = Path(bound["repo_path"])
    if not repo.exists() or _is_link_or_junction(repo) or not repo.is_dir():
        return ""
    repo_real = Path(os.path.realpath(repo))
    avalon_dir = repo / ".avalon"
    handoffs_dir = avalon_dir / "handoffs"
    for node in (avalon_dir, handoffs_dir):
        if _is_link_or_junction(node):
            return ""
    for basename in candidates:
        target = handoffs_dir / basename
        if _is_link_or_junction(target) or not target.is_file():
            continue
        target_real = Path(os.path.realpath(target))
        if target_real.is_relative_to(repo_real):
            return str(target_real)
    return ""


def mirror_to_bound_repo(
    store,
    project_alias: str,
    filename: str,
    content_bytes: bytes,
) -> dict:
    """Safely mirror a Vault doc into `<repo>/.avalon/handoffs/<filename>` when bound and gitignored.

    Always returns `{"mirrored": bool, "mirror_path": str, "reason": str}` and never raises on
    unconfigured/unignored repositories (fail-safe degradation to Vault-only storage).
    """
    try:
        safe_name = validate_filename(filename)
    except Fault as exc:
        return {"mirrored": False, "mirror_path": "", "reason": f"镜像文件名未通过安全校验：{exc.message}"}

    if not isinstance(content_bytes, (bytes, bytearray)):
        return {"mirrored": False, "mirror_path": "", "reason": "镜像内容必须为字节流"}

    bound = _lookup_bound_project(store, project_alias)
    if bound is None:
        return {
            "mirrored": False,
            "mirror_path": "",
            "reason": f"项目 {project_alias} 未绑定本地仓库，已安全降级仅写入 Vault 权威库",
        }
    if not bound.get("allow_mirror"):
        return {
            "mirrored": False,
            "mirror_path": "",
            "reason": f"项目 {project_alias} 未开启受控镜像开关，仅写入 Vault 权威库",
        }

    repo = Path(bound["repo_path"])
    if not repo.exists() or _is_link_or_junction(repo) or not repo.is_dir():
        return {
            "mirrored": False,
            "mirror_path": "",
            "reason": "绑定仓库目录不存在或为符号链接，已安全降级仅写入 Vault 权威库",
        }

    ignored, ig_reason = verify_repo_gitignore_ignores_avalon(repo)
    if not ignored:
        return {"mirrored": False, "mirror_path": "", "reason": ig_reason}

    repo_real = Path(os.path.realpath(repo))
    avalon_dir = repo / ".avalon"
    handoffs_dir = avalon_dir / "handoffs"
    target = handoffs_dir / safe_name

    for node in (avalon_dir, handoffs_dir, target):
        if _is_link_or_junction(node):
            return {
                "mirrored": False,
                "mirror_path": "",
                "reason": "目标仓库 .avalon 目录或镜像文件存在符号链接越界，已拒绝镜像写入",
            }

    try:
        ensure_private_dir(handoffs_dir, parents=True, exist_ok=True)
        for node in (avalon_dir, handoffs_dir, target):
            if _is_link_or_junction(node):
                return {
                    "mirrored": False,
                    "mirror_path": "",
                    "reason": "创建镜像目录后检测到符号链接，已拒绝镜像写入",
                }
        target_real = Path(os.path.realpath(target))
        if target_real == repo_real or not target_real.is_relative_to(repo_real):
            return {
                "mirrored": False,
                "mirror_path": "",
                "reason": "镜像目标路径超出绑定仓库根目录边界，已拒绝写入",
            }
        atomic_write_bytes(target, bytes(content_bytes), mode=0o600, create_parents=False)
        return {
            "mirrored": True,
            "mirror_path": str(Path(os.path.realpath(target))),
            "reason": "已安全镜像至绑定仓库 .avalon/handoffs/",
        }
    except OSError:
        return {
            "mirrored": False,
            "mirror_path": "",
            "reason": "镜像写入目标仓库文件系统失败，已安全降级仅保留 Vault 权威副本",
        }


def persist_vault_files(
    state_dir: Path | str,
    *,
    subdir: str,
    slug: str,
    date_prefix: str,
    content_bytes: bytes,
    version: int = 1,
    sha256: str = "",
    ext: str = ".md",
) -> tuple[str, str, str]:
    """Atomically persist content-addressed blob and human-readable file under `<state>/vault/`.

    Returns `(blob_rel, file_rel, mirror_filename)`.
    """
    if subdir not in {"docs", "handoffs", "attachments"}:
        raise Fault(400, f"非法 Vault 子目录：{subdir}")
    root = ensure_vault_dirs(state_dir)
    digest = sha256 or hashlib.sha256(content_bytes).hexdigest()
    if not _SHA256_RE.fullmatch(digest):
        raise Fault(400, "无效的 SHA-256 摘要")

    clean_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    if clean_ext in FORBIDDEN_EXECUTABLE_SUFFIXES or clean_ext not in ALLOWED_VAULT_SUFFIXES:
        raise Fault(400, f"禁止的文件后缀：{clean_ext}")

    blob_rel = f"blobs/sha256/{digest[:2]}/{digest}"
    blob_target = validate_safe_rel_path(root, blob_rel, allow_no_suffix=True)
    if not blob_target.exists():
        _safe_write_bytes(root, blob_rel, content_bytes, allow_no_suffix=True)

    safe_date = re.sub(r"[^0-9-]", "", str(date_prefix or "")[:10]) or timestamp()[:10]
    mirror_filename = validate_filename(f"{safe_date}-{slug}{clean_ext}")
    candidate_name = mirror_filename if version <= 1 else validate_filename(f"{safe_date}-{slug}-v{version}{clean_ext}")
    file_rel = f"{subdir}/{candidate_name}"
    existing_target = validate_safe_rel_path(root, file_rel, allow_no_suffix=False)
    if existing_target.exists():
        try:
            existing_digest = hashlib.sha256(_safe_read_bytes(root, file_rel)).hexdigest()
        except Fault:
            existing_digest = ""
        if existing_digest != digest:
            alt_name = validate_filename(f"{safe_date}-{slug}-v{version}-{digest[:8]}{clean_ext}")
            file_rel = f"{subdir}/{alt_name}"

    _safe_write_bytes(root, file_rel, content_bytes, allow_no_suffix=False)
    return blob_rel, file_rel, mirror_filename


def _upsert_vault_blob_in_conn(
    conn,
    *,
    sha256: str,
    size_bytes: int,
    mime_type: str,
    blob_rel: str,
    origin_node_id: str,
    now: str,
) -> None:
    existing = conn.execute("SELECT sha256 FROM vault_blobs WHERE sha256=?", (sha256,)).fetchone()
    if existing is not None:
        conn.execute(
            "UPDATE vault_blobs SET ref_count = ref_count + 1, last_accessed_at=? WHERE sha256=?",
            (now, sha256),
        )
    else:
        conn.execute(
            """
            INSERT INTO vault_blobs(sha256, size_bytes, mime_type, rel_path, origin_node_id, ref_count, created_at, last_accessed_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (sha256, int(size_bytes), mime_type, blob_rel, origin_node_id, now, now),
        )


def offload_project_memory_in_conn(
    conn,
    *,
    state_dir: Path,
    scope: str,
    project: str,
    author: str,
    kind: str,
    title: str,
    content: str,
    summary: str = "",
    ref: str = "",
    doc_key: str = "",
    tags: list[str] | None = None,
    source_handoff_id: str | None = None,
    thread_id: str = "",
    origin_node_id: str = "",
    mime_type: str = "text/markdown",
    now: str = "",
) -> dict:
    """Persist large text to Vault and insert a light-index `project_memory` row inside an active SQLite tx."""
    now_ts = now or timestamp()
    content_bytes = content.encode("utf-8")
    digest = hashlib.sha256(content_bytes).hexdigest()
    size_bytes = len(content_bytes)
    clean_title = (title or extract_title_from_content(content)).strip()[:MAX_TITLE_LEN]
    eff_doc_key = doc_key or derive_doc_key(clean_title)
    eff_tags = list(tags or [])
    light_summary = make_light_summary(
        clean_title,
        content,
        explicit_summary="",
        max_chars=500,
        max_bytes=500,
    ) if not summary or len(summary) > 500 else truncate_summary(summary, max_chars=MAX_PROJECT_MEMORY_SUMMARY_CHARS)

    existing = conn.execute(
        "SELECT * FROM project_memory WHERE scope=? AND project=? AND sha256=? AND status='active' LIMIT 1",
        (scope, project, digest),
    ).fetchone()
    if existing is not None:
        conn.execute("UPDATE vault_blobs SET last_accessed_at=? WHERE sha256=?", (now_ts, digest))
        return {"row": existing, "deduplicated": True, "mirror_job": None}

    prev_rows = conn.execute(
        "SELECT id, version FROM project_memory WHERE scope=? AND project=? AND doc_key=? AND status='active'",
        (scope, project, eff_doc_key),
    ).fetchall() if eff_doc_key else []
    max_ver_row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS mv FROM project_memory WHERE scope=? AND project=? AND doc_key=?",
        (scope, project, eff_doc_key),
    ).fetchone() if eff_doc_key else None
    next_version = (int(max_ver_row["mv"]) + 1) if max_ver_row is not None else 1

    slug = safe_slug(eff_doc_key or clean_title, fallback=digest[:12])
    blob_rel, file_rel, mirror_filename = persist_vault_files(
        state_dir,
        subdir="handoffs",
        slug=slug,
        date_prefix=now_ts[:10],
        content_bytes=content_bytes,
        version=next_version,
        sha256=digest,
        ext=".md",
    )
    _upsert_vault_blob_in_conn(
        conn,
        sha256=digest,
        size_bytes=size_bytes,
        mime_type=mime_type,
        blob_rel=blob_rel,
        origin_node_id=origin_node_id,
        now=now_ts,
    )
    doc_id = uid()
    conn.execute(
        """
        INSERT INTO project_memory(
            id, scope, project, source_handoff_id, author, kind, summary, ref, created_at,
            doc_key, version, title, tags_json, file_path, mime_type, sha256, size_bytes,
            origin_node_id, thread_id, superseded_by, status, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'active', ?)
        """,
        (
            doc_id,
            scope,
            project,
            source_handoff_id,
            author,
            kind,
            light_summary,
            ref,
            now_ts,
            eff_doc_key,
            next_version,
            clean_title,
            as_json(eff_tags),
            file_rel,
            mime_type,
            digest,
            size_bytes,
            origin_node_id,
            str(thread_id or ""),
            now_ts,
        ),
    )
    for pr in prev_rows:
        conn.execute(
            "UPDATE project_memory SET status='superseded', superseded_by=?, updated_at=? WHERE id=?",
            (doc_id, now_ts, pr["id"]),
        )
        delete_project_memory_fts(conn, pr["id"])

    upsert_project_memory_fts(
        conn,
        memory_id=doc_id,
        scope=scope,
        project=project,
        title=clean_title,
        summary=light_summary,
        tags=eff_tags,
        kind=kind,
    )
    created_row = conn.execute("SELECT * FROM project_memory WHERE id=?", (doc_id,)).fetchone()
    return {
        "row": created_row,
        "deduplicated": False,
        "mirror_job": (project, mirror_filename, content_bytes),
    }


def _enrich_doc_dict(
    store,
    row,
    *,
    include_local_path: bool = False,
    mirror_path_override: str | None = None,
) -> dict:
    item = _row_to_project_memory(row)
    sha = item.get("sha256", "")
    item["blob_path"] = f"blobs/sha256/{sha[:2]}/{sha}" if _SHA256_RE.fullmatch(sha) else ""
    if include_local_path:
        state_dir = getattr(store, "state_dir", None)
        local_path = ""
        if state_dir is not None and item.get("file_path"):
            try:
                resolved = validate_safe_rel_path(vault_root(state_dir), item["file_path"], allow_no_suffix=False)
                local_path = str(Path(os.path.realpath(resolved)))
            except Fault:
                local_path = ""
        item["local_path"] = local_path
        if mirror_path_override is not None:
            item["mirror_path"] = mirror_path_override
        else:
            item["mirror_path"] = _resolve_existing_mirror_path(
                store,
                item["project"],
                item.get("file_path", ""),
                doc_key=item.get("doc_key", ""),
                created_at=item.get("created_at", ""),
            )
    return item


def write_vault_doc(
    store,
    actor: str,
    *,
    scope: str,
    project: str,
    title: str,
    content: str,
    kind: str = "handoff",
    doc_key: str = "",
    tags: list[str] | None = None,
    thread_id: str = "",
    source_handoff_id: str | None = None,
    summary: str = "",
    origin_node_id: str = "",
    include_local_path: bool = False,
    filename: str = "",
    mime_type: str = "text/markdown",
) -> dict:
    """Write a full document to `<state>/vault/`, index a light summary in `project_memory`, and optionally mirror."""
    setup_handoff_ledger(store)
    _require_vault_actor(store, actor)
    clean_scope = str(scope or "").strip()
    if not clean_scope:
        raise Fault(400, "scope 不能为空")
    store._scope(actor, clean_scope)

    clean_project = _validate_project_alias(project)
    clean_kind = _validate_kind(kind)
    clean_mime = _validate_mime_type(mime_type)
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > MAX_TITLE_LEN:
        raise Fault(400, f"title 须为 1-{MAX_TITLE_LEN} 字非空字符串")
    clean_title = title.strip()
    check_vault_dlp(clean_title, label="title")

    if not isinstance(content, str) or not content.strip():
        raise Fault(400, "content 必须为非空字符串")
    content_bytes = content.encode("utf-8")
    if len(content_bytes) > MAX_VAULT_DOC_BYTES:
        raise Fault(413, f"文档内容超过 {MAX_VAULT_DOC_BYTES // (1024 * 1024)} MiB 上限")
    check_vault_dlp(content, label="content")

    clean_doc_key = _validate_doc_key(doc_key) or derive_doc_key(clean_title)
    clean_tags = _validate_tags(tags)
    clean_origin = str(origin_node_id or "").strip()[:128]
    if clean_origin:
        check_vault_dlp(clean_origin, label="origin_node_id")

    ext = ".md"
    if filename:
        safe_fn = validate_filename(filename)
        check_vault_dlp(safe_fn, label="filename")
        ext = PurePosixPath(safe_fn).suffix.lower()

    clean_thread_id = ""
    if thread_id:
        try:
            clean_thread_id = canonical_id(str(thread_id).strip())
        except Exception as exc:
            raise Fault(400, "thread_id 须为有效 UUID") from exc

    clean_handoff_id = None
    if source_handoff_id:
        try:
            clean_handoff_id = canonical_id(str(source_handoff_id).strip())
        except Exception as exc:
            raise Fault(400, "source_handoff_id 须为有效 UUID") from exc

    if summary:
        if not isinstance(summary, str):
            raise Fault(400, "summary 必须为字符串")
        check_vault_dlp(summary, label="summary")
        light_summary = truncate_summary(summary, max_chars=MAX_PROJECT_MEMORY_SUMMARY_CHARS)
    else:
        light_summary = make_light_summary(
            clean_title,
            content,
            max_chars=MAX_PROJECT_MEMORY_SUMMARY_CHARS,
            max_bytes=480,
        )

    state_dir = getattr(store, "state_dir", None)
    if state_dir is None:
        raise Fault(500, "当前存储未配置本地状态目录，无法写入 Vault")

    digest = hashlib.sha256(content_bytes).hexdigest()
    size_bytes = len(content_bytes)
    subdir = _subdir_for_kind(clean_kind)
    now = timestamp()
    slug = safe_slug(clean_doc_key or clean_title, fallback=digest[:12])

    deduplicated = False
    mirror_filename = validate_filename(f"{now[:10]}-{slug}{ext}")

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT * FROM project_memory WHERE scope=? AND project=? AND sha256=? AND status='active' LIMIT 1",
                (clean_scope, clean_project, digest),
            ).fetchone()
            if existing is not None:
                deduplicated = True
                row = existing
                # Ensure underlying vault files exist even if previously removed or stubbed.
                root = ensure_vault_dirs(state_dir)
                blob_rel = f"blobs/sha256/{digest[:2]}/{digest}"
                if not validate_safe_rel_path(root, blob_rel, allow_no_suffix=True).exists():
                    _safe_write_bytes(root, blob_rel, content_bytes, allow_no_suffix=True)
                if row["file_path"]:
                    target_existing = validate_safe_rel_path(root, row["file_path"], allow_no_suffix=False)
                    if not target_existing.exists():
                        _safe_write_bytes(root, row["file_path"], content_bytes, allow_no_suffix=False)
                    mirror_filename = validate_filename(PurePosixPath(row["file_path"]).name)
                conn.execute("UPDATE vault_blobs SET last_accessed_at=? WHERE sha256=?", (now, digest))
                conn.execute("COMMIT")
            else:
                prev_active = conn.execute(
                    "SELECT id FROM project_memory WHERE scope=? AND project=? AND doc_key=? AND status='active'",
                    (clean_scope, clean_project, clean_doc_key),
                ).fetchall()
                max_ver_row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS mv FROM project_memory WHERE scope=? AND project=? AND doc_key=?",
                    (clean_scope, clean_project, clean_doc_key),
                ).fetchone()
                next_version = (int(max_ver_row["mv"]) + 1) if max_ver_row is not None else 1

                blob_rel, file_rel, mirror_filename = persist_vault_files(
                    state_dir,
                    subdir=subdir,
                    slug=slug,
                    date_prefix=now[:10],
                    content_bytes=content_bytes,
                    version=next_version,
                    sha256=digest,
                    ext=ext,
                )
                _upsert_vault_blob_in_conn(
                    conn,
                    sha256=digest,
                    size_bytes=size_bytes,
                    mime_type=clean_mime,
                    blob_rel=blob_rel,
                    origin_node_id=clean_origin,
                    now=now,
                )
                doc_id = uid()
                conn.execute(
                    """
                    INSERT INTO project_memory(
                        id, scope, project, source_handoff_id, author, kind, summary, ref, created_at,
                        doc_key, version, title, tags_json, file_path, mime_type, sha256, size_bytes,
                        origin_node_id, thread_id, superseded_by, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'active', ?)
                    """,
                    (
                        doc_id,
                        clean_scope,
                        clean_project,
                        clean_handoff_id,
                        actor,
                        clean_kind,
                        light_summary,
                        file_rel,
                        now,
                        clean_doc_key,
                        next_version,
                        clean_title,
                        as_json(clean_tags),
                        file_rel,
                        clean_mime,
                        digest,
                        size_bytes,
                        clean_origin,
                        clean_thread_id,
                        now,
                    ),
                )
                for prev in prev_active:
                    conn.execute(
                        "UPDATE project_memory SET status='superseded', superseded_by=?, updated_at=? WHERE id=?",
                        (doc_id, now, prev["id"]),
                    )
                    delete_project_memory_fts(conn, prev["id"])

                upsert_project_memory_fts(
                    conn,
                    memory_id=doc_id,
                    scope=clean_scope,
                    project=clean_project,
                    title=clean_title,
                    summary=light_summary,
                    tags=clean_tags,
                    kind=clean_kind,
                )
                row = conn.execute("SELECT * FROM project_memory WHERE id=?", (doc_id,)).fetchone()
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    mirror_info = mirror_to_bound_repo(store, clean_project, mirror_filename, content_bytes)
    result = _enrich_doc_dict(
        store,
        row,
        include_local_path=include_local_path,
        mirror_path_override=mirror_info["mirror_path"] if include_local_path else None,
    )
    result["deduplicated"] = deduplicated
    result["mirrored"] = bool(mirror_info["mirrored"])
    result["mirror_reason"] = str(mirror_info["reason"])
    return result


def _slice_utf8_chunk(raw_bytes: bytes, offset: int, limit_bytes: int) -> tuple[str, int, int]:
    """Slice `raw_bytes[offset:offset+limit_bytes]` on clean UTF-8 boundaries when paging."""
    total = len(raw_bytes)
    if offset >= total:
        return "", 0, total
    end = min(total, offset + limit_bytes)
    chunk = raw_bytes[offset:end]
    if end < total and chunk:
        # Back off incomplete multi-byte UTF-8 sequence at the tail so sequential paging never splits chars.
        try:
            text = chunk.decode("utf-8")
            return text, len(chunk), offset + len(chunk)
        except UnicodeDecodeError:
            for trim in range(1, min(4, len(chunk)) + 1):
                candidate = chunk[:-trim]
                if not candidate:
                    break
                try:
                    text = candidate.decode("utf-8")
                    return text, len(candidate), offset + len(candidate)
                except UnicodeDecodeError:
                    continue
    text = chunk.decode("utf-8", errors="replace")
    return text, len(chunk), offset + len(chunk)


def get_vault_doc_meta(
    store,
    actor: str,
    doc_id: str,
    *,
    include_local_path: bool = False,
) -> dict:
    """Return metadata for a single Vault document without loading full content."""
    setup_handoff_ledger(store)
    _require_vault_actor(store, actor)
    clean_id = str(doc_id or "").strip()
    if not clean_id or ".." in clean_id or "/" in clean_id or "\\" in clean_id or not _SAFE_DOC_ID_RE.fullmatch(clean_id):
        raise Fault(400, "文档 ID 格式无效")
    with closing(store._connect()) as conn:
        row = conn.execute("SELECT * FROM project_memory WHERE id=?", (clean_id,)).fetchone()
    if row is None:
        raise Fault(404, "找不到指定的 Vault 文档")
    store._scope(actor, row["scope"])
    check_vault_dlp(row["summary"] or "", label="summary", status_code=403)
    if row["title"]:
        check_vault_dlp(row["title"], label="title", status_code=403)
    return _enrich_doc_dict(store, row, include_local_path=include_local_path)


def read_vault_doc(
    store,
    actor: str,
    doc_id: str,
    *,
    offset: int = 0,
    limit_bytes: int = DEFAULT_READ_LIMIT_BYTES,
    include_local_path: bool = False,
) -> dict:
    """Read paginated document content from `<state>/vault/` with integrity & Fail-Closed outbound DLP checks."""
    setup_handoff_ledger(store)
    _require_vault_actor(store, actor)
    clean_id = str(doc_id or "").strip()
    if not clean_id or ".." in clean_id or "/" in clean_id or "\\" in clean_id or not _SAFE_DOC_ID_RE.fullmatch(clean_id):
        raise Fault(400, "文档 ID 格式无效")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise Fault(400, "offset 须为非负整数")
    if isinstance(limit_bytes, bool) or not isinstance(limit_bytes, int) or limit_bytes <= 0:
        raise Fault(400, "limit_bytes 须为正整数")
    eff_limit = min(MAX_READ_LIMIT_BYTES, limit_bytes)

    with closing(store._connect()) as conn:
        row = conn.execute("SELECT * FROM project_memory WHERE id=?", (clean_id,)).fetchone()
    if row is None:
        raise Fault(404, "找不到指定的 Vault 文档")
    store._scope(actor, row["scope"])

    file_rel = str(row["file_path"] or "").strip()
    expected_sha = str(row["sha256"] or "").strip()
    state_dir = getattr(store, "state_dir", None)

    if file_rel:
        if state_dir is None:
            raise Fault(500, "未配置本机状态目录，无法读取 Vault 文件")
        root = vault_root(state_dir)
        raw_bytes: bytes | None = None
        try:
            raw_bytes = _safe_read_bytes(root, file_rel, allow_no_suffix=False)
        except Fault as exc:
            if exc.status == 404 and _SHA256_RE.fullmatch(expected_sha):
                blob_rel = f"blobs/sha256/{expected_sha[:2]}/{expected_sha}"
                raw_bytes = _safe_read_bytes(root, blob_rel, allow_no_suffix=True)
            else:
                raise
        if expected_sha:
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != expected_sha:
                raise Fault(500, "Vault 文档 SHA-256 完整性校验失败，已拒绝读取")
    else:
        raw_bytes = str(row["summary"] or "").encode("utf-8")

    try:
        full_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Fault(403, "Vault 文档包含无法按 UTF-8 校验的内容，已按 Fail-Closed 拦截") from exc

    # Outbound Fail-Closed DLP on full content before serving any slice.
    check_vault_dlp(full_text, label="vault_doc", status_code=403)

    content_chunk, returned_bytes, next_offset = _slice_utf8_chunk(raw_bytes, offset, eff_limit)
    total_bytes = len(raw_bytes)
    has_more = next_offset < total_bytes

    result = _enrich_doc_dict(store, row, include_local_path=include_local_path)
    result.update({
        "content": content_chunk,
        "offset": offset,
        "limit_bytes": eff_limit,
        "returned_bytes": returned_bytes,
        "total_bytes": total_bytes,
        "next_offset": next_offset,
        "has_more": has_more,
        "eof": not has_more,
    })
    return result


def _visible_index(row):
    return scan_vault_dlp(row["summary"] or "")[0] and scan_vault_dlp(row["title"] or "")[0]


def _paged_rows(conn, *, actor, scopes, scope, project, status, query, limit, cursor):
    """Keyset pagination by recency. A changing corpus must not move the BM25 boundary."""
    effective = [scope] if scope else scopes
    clauses = ["pm.scope IN (" + ",".join("?" for _ in effective) + ")"]
    values = list(effective)
    if project:
        clauses.append("pm.project=?")
        values.append(project)
    # Match search_project_memory_rows' existing definition of current documents.
    if status == "active":
        clauses.append("pm.status NOT IN ('migrated_legacy','superseded')")
    elif status != "all":
        clauses.append("pm.status=?")
        values.append(status)

    fts = ""
    if query:
        fields = ("title", "summary", "tags_json", "doc_key", "project", "ref")
        clauses.append("(" + " OR ".join(f"pm.{key} LIKE ? COLLATE NOCASE" for key in fields) + ")")
        values.extend([f"%{query}%"] * len(fields))
        if handoff_ledger.has_project_memory_fts(conn):
            fts = handoff_ledger.build_memory_fts5_query(query)

    # A cursor is a document ID and a filter/position fingerprint, never an
    # access grant. Resolve it through the same visibility predicate on each call.
    def token(row):
        parts = [actor, scopes, scope, project, status, query, row["id"], row["_ts"], row["_pos"]]
        return row["id"] + ":" + hashlib.sha256(as_json(parts).encode()).hexdigest()[:24]

    def collect(use_fts):
        where = list(clauses)
        args = list(values)
        if use_fts:
            where[-1] = ("(" + where[-1] + " OR pm.id IN "
                         "(SELECT memory_id FROM project_memory_fts WHERE project_memory_fts MATCH ?))")
            args.append(fts)
        stamp = "COALESCE(NULLIF(pm.updated_at,''),pm.created_at)"
        sql = f"SELECT pm.*, {stamp} AS _ts, pm.rowid AS _pos FROM project_memory pm WHERE " + " AND ".join(where)
        anchor = None
        if cursor:
            doc_id = cursor.partition(":")[0]
            if len(cursor) <= 153 and _SAFE_DOC_ID_RE.fullmatch(doc_id):
                anchor = conn.execute(sql + " AND pm.id=?", [*args, doc_id]).fetchone()
            if not anchor or not _visible_index(anchor) or token(anchor) != cursor:
                raise Fault(400, "资料分页起点已失效，请刷新列表")
        rows = []
        batch = max(64, limit + 1)
        while True:
            boundary = f" AND ({stamp},pm.rowid)<(?,?)" if anchor else ""
            params = [*args, anchor["_ts"], anchor["_pos"]] if anchor else args
            candidates = conn.execute(sql + boundary + " ORDER BY _ts DESC, _pos DESC LIMIT ?",
                                      [*params, batch]).fetchall()
            for row in candidates:
                if not _visible_index(row):
                    continue
                if len(rows) == limit:
                    return rows, token(rows[-1])
                rows.append(row)
            if len(candidates) < batch:
                return rows, None
            anchor = candidates[-1]

    if fts:
        try:
            return collect(True)
        except sqlite3.Error:
            pass  # The optional FTS index may not be usable on this installation.
    return collect(False)


def _doc_listing(
    store,
    actor: str,
    *,
    query: str = "",
    project: str = "",
    scope: str = "",
    status: str = "active",
    limit: int = 20,
    include_local_path: bool = False,
    cursor: str | None = None,
) -> tuple[list[dict], str | None]:
    setup_handoff_ledger(store)
    identity = _require_vault_actor(store, actor)
    scopes = sorted(set(identity.get("scopes", ())))
    clean_scope = str(scope or "").strip()
    if clean_scope and clean_scope not in scopes:
        raise Fault(403, "无此项目范围权限")
    if not scopes:
        return [], None
    clean_status = str(status or "active").strip()
    if clean_status not in ALLOWED_VAULT_STATUSES:
        raise Fault(400, f"status 须属于 {sorted(ALLOWED_VAULT_STATUSES)}")
    cap = max(1, min(200, int(limit or 20)))

    filters = dict(scopes=scopes, project=str(project or "").strip() or None,
                   scope=clean_scope or None, query=str(query or "").strip(), status=clean_status, limit=cap)
    next_cursor = None
    with closing(store._connect()) as conn:
        if cursor is None:
            rows = search_project_memory_rows(conn, **filters, include_all=(clean_status == "all"))
            rows = [r for r in rows if _visible_index(r)]
        else:
            conn.execute("BEGIN")
            rows, next_cursor = _paged_rows(conn, **filters, actor=actor, cursor=cursor)
    return [_enrich_doc_dict(store, row, include_local_path=include_local_path) for row in rows], next_cursor


def list_vault_docs(
    store, actor: str, *, query: str = "", project: str = "", scope: str = "",
    status: str = "active", limit: int = 20, include_local_path: bool = False,
) -> list[dict]:
    """The original bounded, relevance-ranked MCP and programmatic interface."""
    docs, _ = _doc_listing(store, actor, query=query, project=project, scope=scope, status=status,
                           limit=limit, include_local_path=include_local_path)
    return docs


def bind_project_repo(
    store,
    actor: str,
    *,
    project_alias: str,
    repo_path: str,
    allow_mirror: bool = True,
) -> dict:
    """Owner-only: bind a logical project alias to a local repository path for controlled mirroring."""
    setup_handoff_ledger(store)
    _require_owner(store, actor)
    alias = _validate_project_alias(project_alias)
    if not isinstance(repo_path, str) or not repo_path.strip() or len(repo_path.strip()) > 512:
        raise Fault(400, "repo_path 须为有效的本地目录路径")
    raw_repo = repo_path.strip()
    if _CTRL_RE.search(raw_repo):
        raise Fault(400, "repo_path 包含非法控制字符")
    candidate = Path(raw_repo)
    if not candidate.is_absolute():
        raise Fault(400, "repo_path 必须为绝对路径")
    if not candidate.exists() or _is_link_or_junction(candidate) or not candidate.is_dir():
        raise Fault(400, "repo_path 必须是已存在的本地真实目录（不可为符号链接）")
    resolved_repo = Path(os.path.realpath(candidate))
    allow_flag = 1 if bool(allow_mirror) else 0
    now = timestamp()

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT created_at FROM bound_projects WHERE project_alias=?",
                (alias,),
            ).fetchone()
            created_at = existing["created_at"] if existing is not None else now
            conn.execute(
                """
                INSERT INTO bound_projects(project_alias, repo_path, allow_mirror, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(project_alias) DO UPDATE SET
                    repo_path=excluded.repo_path,
                    allow_mirror=excluded.allow_mirror,
                    updated_at=excluded.updated_at
                """,
                (alias, str(resolved_repo), allow_flag, created_at, now),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    ignored, ig_reason = verify_repo_gitignore_ignores_avalon(resolved_repo)
    return {
        "project_alias": alias,
        "repo_path": str(resolved_repo),
        "allow_mirror": bool(allow_flag),
        "gitignore_ignores_avalon": ignored,
        "gitignore_reason": ig_reason,
        "created_at": created_at,
        "updated_at": now,
    }


def list_bound_projects(store, actor: str) -> list[dict]:
    """Owner-only: list all locally bound project repositories and their `.gitignore` mirror readiness."""
    setup_handoff_ledger(store)
    _require_owner(store, actor)
    with closing(store._connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM bound_projects ORDER BY updated_at DESC, project_alias ASC"
        ).fetchall()
    result: list[dict] = []
    for r in rows:
        repo = Path(r["repo_path"])
        ignored, ig_reason = verify_repo_gitignore_ignores_avalon(repo)
        result.append({
            "project_alias": r["project_alias"],
            "repo_path": r["repo_path"],
            "allow_mirror": bool(r["allow_mirror"]),
            "gitignore_ignores_avalon": ignored,
            "gitignore_reason": ig_reason,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        })
    return result


def _parse_bool_flag(raw, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw != 0
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in {"1", "true", "yes", "on"}:
            return True
        if val in {"0", "false", "no", "off", ""}:
            return False
    return default


def _parse_int_param(params: dict[str, list[str]], key: str, default: int) -> int:
    raw = (params.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise Fault(400, f"查询参数 {key} 必须为整数") from exc


def handle_vault_http(
    server,
    actor: str,
    method: str,
    path: str,
    data: dict,
    query: str = "",
) -> dict:
    """Unified HTTP dispatcher for `/api/vault/*` endpoints.

    Routes:
      - `POST /api/vault/docs`
      - `GET  /api/vault/docs`
      - `GET  /api/vault/docs/{id}`
      - `GET  /api/vault/docs/{id}/content`
      - `POST /api/vault/bound-projects`  (owner-only)
      - `GET  /api/vault/bound-projects`  (owner-only)
    """
    if getattr(server, "worker_only", False):
        raise Fault(403, "Vault 接口仅面向已认证本机协作台或同范围成员")
    store = server.store
    params = parse_qs(query or "", keep_blank_values=False)
    payload = data if isinstance(data, dict) else {}
    parts = [p for p in str(path or "").strip("/").split("/") if p]

    req_local = _parse_bool_flag(
        (params.get("include_local_path") or [None])[0]
        if "include_local_path" in params
        else payload.get("include_local_path"),
        default=False,
    )
    include_local = req_local and not getattr(server, "worker_only", False)

    if parts == ["api", "vault", "docs"]:
        if method == "GET":
            if any(len(params.get(k, [])) > 1 for k in ("cursor", "paged")):
                raise Fault(400, "资料分页参数重复")
            paged = "cursor" in params or _parse_bool_flag((params.get("paged") or [""])[0])
            docs, next_cursor = _doc_listing(
                store,
                actor,
                query=(params.get("query") or params.get("q") or [""])[0],
                project=(params.get("project") or [""])[0],
                scope=(params.get("scope") or [""])[0],
                status=(params.get("status") or ["active"])[0],
                limit=_parse_int_param(params, "limit", 20),
                include_local_path=include_local,
                cursor=(params.get("cursor") or [""])[0] if paged else None,
            )
            result = {"actor": actor, "docs": docs, "items": docs, "count": len(docs)}
            if paged:
                result["next_cursor"] = next_cursor
            return result
        if method == "POST":
            allowed_keys = {
                "scope", "project", "title", "content", "kind", "doc_key", "tags",
                "thread_id", "source_handoff_id", "summary", "origin_node_id",
                "include_local_path", "filename", "mime_type",
            }
            if payload.keys() - allowed_keys:
                raise Fault(400, "Vault 文档写入请求包含未允许字段")
            ident = _require_vault_actor(store, actor)
            req_scope = str(payload.get("scope") or "").strip()
            if not req_scope:
                scopes = sorted(set(ident.get("scopes", ())))
                if not scopes:
                    raise Fault(403, "当前成员无可用项目范围")
                req_scope = scopes[0]
            return write_vault_doc(
                store,
                actor,
                scope=req_scope,
                project=payload.get("project", ""),
                title=payload.get("title", ""),
                content=payload.get("content", ""),
                kind=payload.get("kind", "handoff"),
                doc_key=payload.get("doc_key", ""),
                tags=payload.get("tags"),
                thread_id=payload.get("thread_id", ""),
                source_handoff_id=payload.get("source_handoff_id"),
                summary=payload.get("summary", ""),
                origin_node_id=payload.get("origin_node_id", ""),
                include_local_path=include_local,
                filename=payload.get("filename", ""),
                mime_type=payload.get("mime_type", "text/markdown"),
            )
        raise Fault(405, "不支持的请求方法")

    if len(parts) == 4 and parts[:3] == ["api", "vault", "docs"]:
        if method != "GET":
            raise Fault(405, "仅支持 GET 读取文档元信息")
        return get_vault_doc_meta(store, actor, parts[3], include_local_path=include_local)

    if len(parts) == 5 and parts[:3] == ["api", "vault", "docs"] and parts[4] == "content":
        if method != "GET":
            raise Fault(405, "仅支持 GET 读取文档正文")
        offset = _parse_int_param(params, "offset", 0)
        limit_bytes = _parse_int_param(
            params,
            "limit_bytes" if "limit_bytes" in params else "limit",
            DEFAULT_READ_LIMIT_BYTES,
        )
        return read_vault_doc(
            store,
            actor,
            parts[3],
            offset=offset,
            limit_bytes=limit_bytes,
            include_local_path=include_local,
        )

    if parts == ["api", "vault", "bound-projects"]:
        if method == "GET":
            projects = list_bound_projects(store, actor)
            return {"actor": actor, "projects": projects, "items": projects, "count": len(projects)}
        if method == "POST":
            allowed_bp = {"project_alias", "project", "repo_path", "allow_mirror"}
            if payload.keys() - allowed_bp:
                raise Fault(400, "绑定项目请求包含未允许字段")
            alias = payload.get("project_alias") or payload.get("project") or ""
            return bind_project_repo(
                store,
                actor,
                project_alias=alias,
                repo_path=payload.get("repo_path", ""),
                allow_mirror=_parse_bool_flag(payload.get("allow_mirror"), default=True),
            )
        raise Fault(405, "不支持的请求方法")

    raise Fault(404, "找不到该 Vault 接口路径")


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def read_vault_blob_chunk(
    store,
    actor: str,
    sha256_hex: str,
    *,
    offset: int = 0,
    length: int = 131072,
) -> dict:
    """Safely read a <= 128 KiB chunk of a Vault blob by sha256 with scope + Fail-Closed DLP checks."""
    ident = _require_vault_actor(store, actor)
    digest = str(sha256_hex or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(digest):
        raise Fault(400, "sha256 格式无效，须为 64 位小写十六进制")
    off = max(0, int(offset))
    lim = max(1, min(131072, int(length)))

    is_owner = actor == store.owner_id
    actor_scopes = set(ident.get("scopes", ()))
    with closing(store._connect()) as conn:
        blob = conn.execute(
            "SELECT sha256, rel_path, size_bytes, mime_type FROM vault_blobs WHERE sha256=?",
            (digest,),
        ).fetchone()
        if not blob:
            raise Fault(404, "找不到对应的 Vault Blob")
        if not is_owner:
            row = conn.execute(
                "SELECT scope FROM project_memory WHERE sha256=? LIMIT 1",
                (digest,),
            ).fetchone()
            if not row or row["scope"] not in actor_scopes:
                raise Fault(403, "当前成员无权拉取该 Vault Blob")
        rel_path = str(blob["rel_path"] or "")
        mime_type = str(blob["mime_type"] or "application/octet-stream")

    vroot = vault_root(store.state)
    raw = _safe_read_bytes(vroot, rel_path, allow_no_suffix=True)
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != digest:
        raise Fault(500, "Vault Blob 完整性校验失败（SHA-256 不匹配）")

    # Full-file outbound Fail-Closed DLP check before chunking (prevents split-boundary secret leaks).
    try:
        decoded_full = raw.decode("utf-8")
    except UnicodeDecodeError:
        decoded_full = raw.decode("utf-8", errors="ignore")
    ok_dlp, dlp_reason = scan_vault_dlp(decoded_full)
    if not ok_dlp:
        raise Fault(403, f"出站 DLP 策略拦截该 Vault Blob：{dlp_reason}")

    total = len(raw)
    if off > total:
        off = total
    chunk = raw[off : off + lim]
    next_off = off + len(chunk)
    return {
        "sha256": digest,
        "mime_type": mime_type,
        "offset": off,
        "length": len(chunk),
        "next_offset": next_off,
        "total_bytes": total,
        "eof": next_off >= total,
        "chunk": chunk,
    }
