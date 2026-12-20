"""Local 0600 managed multi-key store for the Avalon BYOK model gateway.

Stores only SHA-256 hashes and sanitized metadata in `<profile_dir>/keys.json`
via atomic replacement; plaintext API keys (`avk_<random>`) are returned once
at creation time and are never written to disk or exposed in metadata queries.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fnmatch
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any

from .fs_compat import _is_windows_retryable_oserror, atomic_write_text, ensure_private_dir
from .runtime import OwnerBusy, owner_file

KEY_PREFIX_TAG = "avk_"
DEFAULT_TOUCH_INTERVAL_SECONDS = 30.0
DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0

_SAFE_AGENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:@/-]{0,63}$")
_SAFE_ALIAS_PATTERN_RE = re.compile(r"^[a-zA-Z0-9*?_.:/-]{1,160}$")
_PATCHABLE_FIELDS = frozenset({
    "label",
    "agent_id",
    "allowed_aliases",
    "rpm_limit",
    "daily_token_limit",
    "enabled",
})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_label(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("key label must be a string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 120 or any(ord(c) < 32 for c in cleaned):
        raise ValueError("key label must be a non-empty single-line string (<= 120 chars)")
    return cleaned


def _validate_agent_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("agent_id must be a string")
    cleaned = value.strip()
    if not cleaned or not _SAFE_AGENT_RE.fullmatch(cleaned):
        raise ValueError("agent_id must be a valid identifier (1-64 safe characters)")
    return cleaned


def _validate_allowed_aliases(value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise ValueError("allowed_aliases must be a list of route aliases or null")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("allowed_aliases entries must be strings")
        alias = item.strip()
        if not alias or not _SAFE_ALIAS_PATTERN_RE.fullmatch(alias):
            raise ValueError(f"invalid route alias in allowed_aliases: {item!r}")
        if alias not in seen:
            seen.add(alias)
            cleaned.append(alias)
    return cleaned


def _validate_positive_int_or_none(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer or null")
    return value


_UNSET = object()


def _merge_last_used(record_ts: Any, usage_ts: Any) -> str | None:
    vals = [v for v in (record_ts, usage_ts) if isinstance(v, str) and v.strip()]
    if not vals:
        return None
    return max(vals)


def _sanitize_record(record: dict[str, Any], *, last_used_at: Any = _UNSET) -> dict[str, Any]:
    allowed = record.get("allowed_aliases")
    effective_last_used = record.get("last_used_at") if last_used_at is _UNSET else last_used_at
    return {
        "key_id": str(record["key_id"]),
        "label": str(record.get("label", "")),
        "agent_id": str(record.get("agent_id", "")),
        "key_prefix": str(record.get("key_prefix", "")),
        "allowed_aliases": list(allowed) if isinstance(allowed, list) else None,
        "rpm_limit": record.get("rpm_limit"),
        "daily_token_limit": record.get("daily_token_limit"),
        "enabled": bool(record.get("enabled", True)),
        "created_at": record.get("created_at"),
        "last_used_at": effective_last_used,
        "revoked_at": record.get("revoked_at"),
    }


class GatewayKeyStore:
    """Thread-safe, cross-process-safe local store for hashed gateway API keys.

    Control-plane mutations (`create_key`, `update_key`, `revoke_key`) serialize on a
    cross-process SQLite file lock (`keys.lock.sqlite`) and atomically write `keys.json`.
    Data-plane verification (`verify_key`) is strictly read-only on `keys.json` and writes
    throttled `last_used_at` timestamps exclusively to a sibling `keys-usage.json` file.
    """

    def __init__(
        self,
        keys_path: str | Path,
        *,
        touch_interval_seconds: float = DEFAULT_TOUCH_INTERVAL_SECONDS,
        lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self.path = Path(keys_path)
        self.usage_path = self.path.parent / "keys-usage.json"
        self.lock_path = self.path.parent / "keys.lock.sqlite"
        self._touch_interval = max(0.0, float(touch_interval_seconds))
        self._lock_timeout = max(0.1, float(lock_timeout_seconds))
        self._lock = threading.RLock()
        self._records: list[dict[str, Any]] = []
        self._file_sig: tuple[int, int, int] | None = None
        self._usage_map: dict[str, str] = {}
        self._usage_file_sig: tuple[int, int, int] | None = None
        self._last_touch_mono: dict[str, float] = {}

    @staticmethod
    def _file_sig_for(path: Path) -> tuple[int, int, int] | None:
        try:
            st = path.lstat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    @contextmanager
    def _cross_process_lock(self):
        ensure_private_dir(self.lock_path.parent, parents=True, exist_ok=True)
        if os.path.lexists(self.lock_path) and self.lock_path.is_symlink():
            raise ValueError("gateway keys lock file must not be a symlink")
        deadline = time.monotonic() + self._lock_timeout
        delay = 0.01
        while True:
            try:
                cm = owner_file(self.lock_path)
                cm.__enter__()
                break
            except OwnerBusy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(0.05, delay * 1.5)
        try:
            yield
        finally:
            cm.__exit__(None, None, None)

    @staticmethod
    def alias_allowed(key_meta: dict[str, Any], alias: str | None) -> bool:
        """Check whether `alias` is permitted by `key_meta['allowed_aliases']`."""
        if alias is None:
            return True
        allowed = key_meta.get("allowed_aliases")
        if allowed is None:
            return True
        if not isinstance(allowed, (list, tuple)):
            return False
        return any(fnmatch.fnmatchcase(alias, pattern) for pattern in allowed)

    def _load_locked(self, *, force: bool = False) -> None:
        # A concurrent atomic replacement can briefly deny Windows readers
        # access. Re-check the file and identity on every retry. Never authorize
        # from the previous snapshot when a changed file cannot be read.
        for attempt in range(6):
            try:
                self._read_keys_locked(force=force)
                return
            except OSError as exc:
                if attempt == 5 or not _is_windows_retryable_oserror(exc):
                    raise
                force = True
                time.sleep(min(0.08, 0.01 * 2**attempt))

    def _read_keys_locked(self, *, force: bool) -> None:
        if os.path.lexists(self.path) and self.path.is_symlink():
            raise ValueError("gateway keys file must not be a symlink")
        sig = self._file_sig_for(self.path)
        if sig is None:
            self._records = []
            self._file_sig = None
            return
        if not force and self._file_sig == sig:
            return
        raw_text = self.path.read_text(encoding="utf-8")
        if not raw_text.strip():
            self._records = []
            self._file_sig = sig
            return
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            raw_keys = parsed.get("keys", [])
        elif isinstance(parsed, list):
            raw_keys = parsed
        else:
            raise ValueError("invalid gateway keys.json format")
        if not isinstance(raw_keys, list):
            raise ValueError("gateway keys.json 'keys' must be a list")
        loaded: list[dict[str, Any]] = []
        for entry in raw_keys:
            if not isinstance(entry, dict):
                continue
            key_id = entry.get("key_id")
            digest = entry.get("sha256")
            if not isinstance(key_id, str) or not isinstance(digest, str) or len(digest) != 64:
                continue
            loaded.append(dict(entry))
        self._records = loaded
        self._file_sig = sig

    def _save_locked(self) -> None:
        if os.path.lexists(self.path) and self.path.is_symlink():
            raise ValueError("gateway keys file must not be a symlink")
        payload = json.dumps({"version": 1, "keys": self._records}, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.path, payload, encoding="utf-8", mode=0o600, create_parents=True)
        try:
            self._file_sig = self._file_sig_for(self.path)
        except OSError:
            self._file_sig = None

    def _load_usage_locked(self, *, force: bool = False) -> dict[str, str]:
        if os.path.lexists(self.usage_path) and self.usage_path.is_symlink():
            return {}
        sig = self._file_sig_for(self.usage_path)
        if sig is None:
            self._usage_map = {}
            self._usage_file_sig = None
            return {}
        if not force and self._usage_file_sig == sig:
            return dict(self._usage_map)
        try:
            raw_text = self.usage_path.read_text(encoding="utf-8")
            if not raw_text.strip():
                self._usage_map = {}
                self._usage_file_sig = sig
                return {}
            parsed = json.loads(raw_text)
        except (OSError, ValueError):
            return dict(self._usage_map)
        raw_map = parsed.get("last_used") if isinstance(parsed, dict) and isinstance(parsed.get("last_used"), dict) else (
            parsed if isinstance(parsed, dict) else {}
        )
        cleaned: dict[str, str] = {}
        for k, v in raw_map.items():
            if isinstance(k, str) and isinstance(v, str) and v.strip():
                cleaned[k] = v.strip()
        self._usage_map = cleaned
        self._usage_file_sig = sig
        return dict(cleaned)

    def _save_usage_locked(self, key_id: str, ts_iso: str) -> None:
        if os.path.lexists(self.usage_path) and self.usage_path.is_symlink():
            raise ValueError("gateway keys usage file must not be a symlink")
        merged = self._load_usage_locked(force=True)
        merged[key_id] = _merge_last_used(merged.get(key_id), ts_iso) or ts_iso
        payload = json.dumps({"version": 1, "last_used": merged}, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.usage_path, payload, encoding="utf-8", mode=0o600, create_parents=True)
        self._usage_map = merged
        try:
            self._usage_file_sig = self._file_sig_for(self.usage_path)
        except OSError:
            self._usage_file_sig = None

    def _find_locked(self, key_id: str) -> dict[str, Any]:
        if not isinstance(key_id, str) or not key_id.strip():
            raise KeyError("unknown key_id")
        for rec in self._records:
            if rec.get("key_id") == key_id:
                return rec
        raise KeyError(f"unknown key_id: {key_id}")

    def list_keys(self) -> list[dict[str, Any]]:
        """Return sanitized metadata for all keys (never plaintext or sha256)."""
        with self._lock:
            self._load_locked()
            usage = self._load_usage_locked()
            return [
                _sanitize_record(
                    rec,
                    last_used_at=_merge_last_used(rec.get("last_used_at"), usage.get(str(rec["key_id"]))),
                )
                for rec in self._records
            ]

    def get_key(self, key_id: str) -> dict[str, Any] | None:
        """Return sanitized metadata for a single key_id, or None if not found."""
        with self._lock:
            self._load_locked()
            usage = self._load_usage_locked()
            try:
                rec = self._find_locked(key_id)
            except KeyError:
                return None
            return _sanitize_record(
                rec,
                last_used_at=_merge_last_used(rec.get("last_used_at"), usage.get(str(rec["key_id"]))),
            )

    def create_key(
        self,
        label: str,
        agent_id: str,
        allowed_aliases: list[str] | None = None,
        rpm_limit: int | None = None,
        daily_token_limit: int | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Generate a high-entropy `avk_<random>` key, persist only its hash, and return `(meta, plaintext)`."""
        clean_label = _validate_label(label)
        clean_agent = _validate_agent_id(agent_id)
        clean_aliases = _validate_allowed_aliases(allowed_aliases)
        clean_rpm = _validate_positive_int_or_none("rpm_limit", rpm_limit)
        clean_daily = _validate_positive_int_or_none("daily_token_limit", daily_token_limit)

        raw_key = KEY_PREFIX_TAG + secrets.token_urlsafe(32)
        key_id = "key_" + secrets.token_hex(8)
        key_prefix = raw_key[:10]
        digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        now_iso = _utc_now_iso()

        record: dict[str, Any] = {
            "key_id": key_id,
            "label": clean_label,
            "agent_id": clean_agent,
            "key_prefix": key_prefix,
            "sha256": digest,
            "allowed_aliases": clean_aliases,
            "rpm_limit": clean_rpm,
            "daily_token_limit": clean_daily,
            "enabled": True,
            "created_at": now_iso,
            "last_used_at": None,
            "revoked_at": None,
        }
        with self._lock, self._cross_process_lock():
            self._load_locked(force=True)
            self._records.append(record)
            self._save_locked()
            return _sanitize_record(record), raw_key

    def update_key(self, key_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Update mutable policy fields for an existing key and persist atomically."""
        if not isinstance(patch, dict):
            raise ValueError("patch must be a JSON object")
        unknown = set(patch.keys()) - _PATCHABLE_FIELDS
        if unknown:
            raise ValueError("unsupported key patch fields: " + ", ".join(sorted(unknown)))

        with self._lock, self._cross_process_lock():
            self._load_locked(force=True)
            rec = self._find_locked(key_id)
            if rec.get("revoked_at") is not None and patch.get("enabled") is True:
                raise ValueError("cannot re-enable a revoked gateway key")

            updates: dict[str, Any] = {}
            if "label" in patch:
                updates["label"] = _validate_label(patch["label"])
            if "agent_id" in patch:
                updates["agent_id"] = _validate_agent_id(patch["agent_id"])
            if "allowed_aliases" in patch:
                updates["allowed_aliases"] = _validate_allowed_aliases(patch["allowed_aliases"])
            if "rpm_limit" in patch:
                updates["rpm_limit"] = _validate_positive_int_or_none("rpm_limit", patch["rpm_limit"])
            if "daily_token_limit" in patch:
                updates["daily_token_limit"] = _validate_positive_int_or_none(
                    "daily_token_limit", patch["daily_token_limit"]
                )
            if "enabled" in patch:
                if not isinstance(patch["enabled"], bool):
                    raise ValueError("enabled must be a boolean")
                updates["enabled"] = patch["enabled"]

            rec.update(updates)
            self._save_locked()
            usage = self._load_usage_locked()
            return _sanitize_record(
                rec,
                last_used_at=_merge_last_used(rec.get("last_used_at"), usage.get(str(rec["key_id"]))),
            )

    def revoke_key(self, key_id: str) -> dict[str, Any]:
        """Permanently disable and mark a key as revoked."""
        with self._lock, self._cross_process_lock():
            self._load_locked(force=True)
            rec = self._find_locked(key_id)
            rec["enabled"] = False
            if rec.get("revoked_at") is None:
                rec["revoked_at"] = _utc_now_iso()
            self._save_locked()
            usage = self._load_usage_locked()
            return _sanitize_record(
                rec,
                last_used_at=_merge_last_used(rec.get("last_used_at"), usage.get(str(rec["key_id"]))),
            )

    def verify_key(self, raw_key: str, alias: str | None = None) -> dict[str, Any] | None:
        """Verify raw key with constant-time hash comparison, active status, and optional alias allowlist.

        Strictly read-only on `keys.json` so data-plane verification can never overwrite or
        resurrect keys modified concurrently by control-plane processes.
        """
        if not isinstance(raw_key, str) or not raw_key:
            return None
        candidate_digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        with self._lock:
            self._load_locked()
            matched: dict[str, Any] | None = None
            for rec in self._records:
                stored_digest = rec.get("sha256")
                if isinstance(stored_digest, str) and hmac.compare_digest(stored_digest, candidate_digest):
                    matched = rec
            if matched is None:
                return None
            if not matched.get("enabled", False) or matched.get("revoked_at") is not None:
                return None
            if alias is not None and not self.alias_allowed(matched, alias):
                return None

            now_mono = time.monotonic()
            kid = str(matched["key_id"])
            usage = self._load_usage_locked()
            current_last_used = _merge_last_used(matched.get("last_used_at"), usage.get(kid))
            last_touch = self._last_touch_mono.get(kid)
            should_touch = (
                current_last_used is None
                or last_touch is None
                or (now_mono - last_touch) >= self._touch_interval
            )
            effective_last_used = current_last_used
            if should_touch:
                ts_iso = _utc_now_iso()
                self._last_touch_mono[kid] = now_mono
                effective_last_used = ts_iso
                try:
                    self._save_usage_locked(kid, ts_iso)
                except (OSError, ValueError):
                    # Do not fail request authentication if last_used_at persistence hits a transient I/O error.
                    pass
            return _sanitize_record(matched, last_used_at=effective_last_used)
