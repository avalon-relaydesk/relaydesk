"""Authentication, bounded session cache, CSRF, Host DNS-Rebinding guard, and Saber token helpers for RelayDesk."""
from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import closing
import contextvars
import hashlib
import hmac
import ipaddress
import math
import os
from pathlib import Path
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from .enrollment import AGENT, identities
from .member_registry import derive_member_metadata, enrich_identity_entry, resolve_local_node_id
from .owner import owner_id as resolve_owner_id
from .pair_registry import registered
from .store import Fault, credential_revision, is_archived
from .tailscale_auto import is_trusted_loopback_proxy_host

_REQUEST_STATE_DIR: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "avalon_request_state_dir",
    default=None,
)

SESSION_SECONDS = 8 * 60 * 60
SESSION_CACHE_TTL_SECONDS = 15.0
OWNER_SESSION_DAYS_DEFAULT = 30
OWNER_SESSION_RENEW_INTERVAL = 60 * 60
MAX_SESSIONS_PER_ACTOR = 32
MAX_SESSION_CACHE_ENTRIES = 1024
LOGIN_FAIL_WINDOW_SECONDS = 60.0
LOGIN_MAX_FAILURES = 10


def _is_loopback_hostname(host: str | None) -> bool:
    if not host:
        return False
    clean = host.strip().lower().strip("[]")
    if clean == "localhost":
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _is_private_or_loopback_ip(host: str | None) -> bool:
    if not host:
        return False
    clean = host.strip().lower().strip("[]")
    if clean == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(clean)
        if ip.is_loopback or ip.is_private:
            return True
        if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
            return True
        return False
    except ValueError:
        return False


def _normalize_netloc(scheme: str, netloc: str) -> str:
    raw = (netloc or "").strip().lower()
    if not raw:
        return ""
    try:
        parsed = urlsplit(f"{scheme}://{raw}")
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return ""
    if not host:
        return ""
    default_port = 443 if scheme == "https" else 80
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == default_port:
        return host
    return f"{host}:{port}"


def _is_tauri_origin(parsed) -> bool:
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    if parsed.path not in {"", "/"}:
        return False
    if scheme == "tauri" and host in {"localhost", "avalon"}:
        return True
    if scheme in {"http", "https"} and host == "tauri.localhost":
        return True
    return False


def _trusted_proxy_hosts() -> frozenset[str]:
    """Parse explicitly configured reverse-proxy hostnames (e.g. Tailscale MagicDNS `*.ts.net`)."""
    raw = os.environ.get("AVALON_TRUSTED_HOSTS", "")
    if not raw.strip():
        return frozenset()
    out: set[str] = set()
    for part in raw.split(","):
        item = part.strip().lower().rstrip(".")
        if not item or len(item) > 253 or "*" in item:
            continue
        if any(ch in item for ch in ("/", "\\", "@", "?", "#", ":", " ", "\t", "\r", "\n", "\x00")):
            continue
        out.add(item)
    return frozenset(out)


def is_valid_host_header(
    host_header: str | None,
    *,
    bind_host: str | None = None,
    allowed_authority: str = "",
    client_ip: str | None = None,
    state_dir: str | Path | None = None,
) -> bool:
    """Validate HTTP Host header across all methods (including GET) to block DNS Rebinding.

    - Rejects missing/malformed Host headers, userinfo (`@`), paths, whitespace, and invalid ports.
    - When bound to loopback (default local hub), permits only loopback hosts (`127.0.0.1`, `::1`,
      `localhost`), an explicitly configured TLS `allowed_authority` host, an explicitly listed
      `AVALON_TRUSTED_HOSTS` hostname, or a hot-reloaded `runtime-network.json` Tailscale FQDN
      (`allow_funnel is False`) when the connection arrives from a local loopback proxy
      (e.g. `tailscale serve`).
    - When bound to a LAN/wildcard interface, permits loopback, matching `bind_host`, matching
      `allowed_authority`, RFC1918/Tailscale private IP addresses, or a hot-reloaded Tailscale
      loopback proxy Host from `127.0.0.1`/`::1`.
    """
    raw = (host_header or "").strip()
    if not raw or len(raw) > 255:
        return False
    if any(ch in raw for ch in ("/", "\\", "@", "?", "#", " ", "\t", "\r", "\n", "\x00")):
        return False
    try:
        parsed = urlsplit(f"http://{raw}")
        _ = parsed.port
    except ValueError:
        return False
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False

    # Explicit server authority (e.g. MobileRelay HTTPS host / custom LAN authority).
    auth_host = ""
    if allowed_authority:
        try:
            auth_parsed = urlsplit(
                allowed_authority if "://" in allowed_authority else f"http://{allowed_authority}"
            )
            auth_host = (auth_parsed.hostname or "").strip().lower().rstrip(".")
        except ValueError:
            auth_host = ""
    if auth_host and host == auth_host:
        return True

    eff_state = state_dir if state_dir is not None else _REQUEST_STATE_DIR.get()
    bind_clean = (bind_host or "").strip().lower().strip("[]")
    if not bind_clean or _is_loopback_hostname(bind_clean):
        if _is_loopback_hostname(host):
            return True
        if client_ip and _is_loopback_hostname(client_ip) and host in _trusted_proxy_hosts():
            return True
        if eff_state is not None and is_trusted_loopback_proxy_host(eff_state, raw, client_ip):
            return True
        return False

    # Non-loopback bind (e.g. LAN/Tailscale PairRelay or 0.0.0.0):
    if host == bind_clean or _is_loopback_hostname(host):
        return True
    if bind_clean in {"0.0.0.0", "::"} and _is_private_or_loopback_ip(host):
        return True
    if eff_state is not None and is_trusted_loopback_proxy_host(eff_state, raw, client_ip):
        return True
    return False


def check_write_origin(headers, *, host_header: str | None = None) -> bool:
    """Enforce Origin / Sec-Fetch-Site / Referer CSRF checks while supporting local Tauri desktop shells."""
    raw_host = (host_header if host_header is not None else (headers.get("Host") or "")).strip()
    host_parsed = None
    if raw_host:
        try:
            host_parsed = urlsplit(f"http://{raw_host}")
            _ = host_parsed.port
        except ValueError:
            return False
    host_is_loopback = _is_loopback_hostname(host_parsed.hostname if host_parsed else "")

    origin = (headers.get("Origin") or "").strip()
    origin_parsed = None
    if origin:
        try:
            origin_parsed = urlsplit(origin)
            _ = origin_parsed.port
        except ValueError:
            return False
    origin_is_tauri = bool(origin_parsed and host_is_loopback and _is_tauri_origin(origin_parsed))

    sec_fetch_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site:
        if sec_fetch_site not in {"same-origin", "none"} and not origin_is_tauri:
            return False

    if origin:
        if origin_is_tauri:
            return True
        scheme = (origin_parsed.scheme or "").lower()
        if scheme not in {"http", "https"} or not origin_parsed.hostname:
            return False
        if not raw_host:
            return False
        norm_origin = _normalize_netloc(scheme, origin_parsed.netloc)
        norm_host = _normalize_netloc(scheme, raw_host)
        if not norm_origin or norm_origin != norm_host:
            return False
        return True

    referer = (headers.get("Referer") or "").strip()
    if referer and not (headers.get("Authorization") or "").startswith("Bearer "):
        try:
            ref_parsed = urlsplit(referer)
            _ = ref_parsed.port
        except ValueError:
            return False
        ref_scheme = (ref_parsed.scheme or "").lower()
        if host_is_loopback and _is_tauri_origin(ref_parsed._replace(path="", query="", fragment="")):
            return True
        if ref_scheme not in {"http", "https"} or not ref_parsed.hostname or not raw_host:
            return False
        norm_ref = _normalize_netloc(ref_scheme, ref_parsed.netloc)
        norm_host = _normalize_netloc(ref_scheme, raw_host)
        if not norm_ref or norm_ref != norm_host:
            return False
    return True


def _load_saber_internal_token(state) -> str:
    """Read local Saber internal auth token strictly preferring `.relay/tokens/saber`.

    Falls back to `.relay/tokens/<owner_id>` / `.relay/tokens/owner` only when the dedicated
    Saber sidecar token file has not been provisioned yet (e.g. legacy test fixtures).
    """
    if state is None:
        return ""
    tokens_dir = Path(state) / "tokens"
    candidates: list[Path] = [tokens_dir / "saber"]
    try:
        ids = identities(Path(state))
        owner = resolve_owner_id(ids)
        if owner and owner != "saber":
            owner_tok = tokens_dir / owner
            if owner_tok not in candidates:
                candidates.append(owner_tok)
    except Exception:
        pass
    default_owner_tok = tokens_dir / "owner"
    if default_owner_tok not in candidates:
        candidates.append(default_owner_tok)
    for path in candidates:
        try:
            if path.is_file() and not path.is_symlink():
                val = path.read_text(encoding="utf-8-sig").strip()
                if val:
                    return val
        except OSError:
            continue
    return ""


def _owner_session_seconds() -> int:
    raw = os.environ.get("AVALON_OWNER_SESSION_DAYS", "").strip()
    if raw:
        try:
            days = int(raw)
        except ValueError:
            days = OWNER_SESSION_DAYS_DEFAULT
        days = max(1, min(365, days))
        return days * 24 * 60 * 60
    return OWNER_SESSION_DAYS_DEFAULT * 24 * 60 * 60


def _session_hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def sqlite_fingerprint(db_path: Path):
    """Zero-SQLite stat fingerprint across main DB and WAL file to detect out-of-band commits."""
    try:
        st = db_path.stat()
        main_sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        main_sig = None
    try:
        wal_st = Path(str(db_path) + "-wal").stat()
        wal_sig = (wal_st.st_mtime_ns, wal_st.st_size)
    except OSError:
        wal_sig = None
    return (main_sig, wal_sig)


class RelayAuthMixin:
    """Authentication, bounded session cache, login rate limiting, and identity lifecycle for `Relay`."""

    def finish_request(self, request, client_address):
        """Bind `self.state` into per-request context so `is_valid_host_header` hot-reloads `runtime-network.json`."""
        raw_state = getattr(self, "state", None)
        eff_state = Path(raw_state) if raw_state is not None else None
        token = _REQUEST_STATE_DIR.set(eff_state)
        try:
            return super().finish_request(request, client_address)
        finally:
            _REQUEST_STATE_DIR.reset(token)

    def _put_session_cache_locked(self, session_hash: str, entry: tuple) -> None:
        if isinstance(self.sessions, OrderedDict):
            self.sessions[session_hash] = entry
            self.sessions.move_to_end(session_hash)
            while len(self.sessions) > MAX_SESSION_CACHE_ENTRIES:
                self.sessions.popitem(last=False)
        else:
            if len(self.sessions) >= MAX_SESSION_CACHE_ENTRIES:
                try:
                    oldest_key = next(iter(self.sessions))
                    self.sessions.pop(oldest_key, None)
                except StopIteration:
                    pass
            self.sessions[session_hash] = entry

    def _read_identities_mtime_ns(self):
        try:
            st = (self.state / "identities.json").stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _maybe_reload_identities_if_stale(self):
        if self.worker_only:
            return
        cur = self._read_identities_mtime_ns()
        if cur is not None and cur != self._identities_mtime_ns:
            self.reload_identities()

    def list_identities(self, *, include_archived: bool = False):
        """Return a snapshot of loaded identities enriched with origin_type, host_node_id, and connection_mode."""
        self._maybe_reload_identities_if_stale()
        local_node_id = resolve_local_node_id(server=self, state_dir=getattr(self, "state", None))
        with self.lock:
            items = list(self.identities.items())
        out = {}
        for actor, info in items:
            if not isinstance(info, dict):
                continue
            if not include_archived and is_archived(info):
                continue
            out[actor] = enrich_identity_entry(actor, info, local_node_id=local_node_id)
        return out

    def describe_identity(self, actor: str, *, include_archived: bool = False):
        """Return a single enriched identity snapshot for `actor`, or None if missing/archived."""
        return self.list_identities(include_archived=include_archived).get(str(actor or "").strip())

    def authenticate(self, token):
        if not token or len(token) > 512:
            return None
        self._maybe_reload_identities_if_stale()
        digest = hashlib.sha256(token.encode()).hexdigest()
        snapshot = self.identities
        return next(
            (
                actor
                for actor, identity in tuple(snapshot.items())
                if not is_archived(identity)
                and hmac.compare_digest(digest, identity.get("token_hash", ""))
            ),
            None,
        )

    def reload_identities(self):
        """Refresh local identities from disk atomically while retaining live paired member overlays."""
        mtime = self._read_identities_mtime_ns()
        fresh = identities(self.state)
        changed = False
        added: list[str] = []
        removed: list[str] = []
        modified: list[str] = []
        with self.lock:
            prev = self.identities
            for actor_id, info in tuple(prev.items()):
                if info.get("pairing_status") and actor_id not in fresh:
                    fresh[actor_id] = info
            if fresh != prev:
                changed = True
                prev_keys = set(prev.keys())
                fresh_keys = set(fresh.keys())
                added = sorted(fresh_keys - prev_keys)
                removed = sorted(prev_keys - fresh_keys)
                modified = sorted(k for k in (prev_keys & fresh_keys) if prev[k] != fresh[k])
            self.identities = fresh
            self.store.identities = fresh
            resolved_owner = resolve_owner_id(fresh)
            if resolved_owner:
                self.store.owner_id = resolved_owner
            self._identities_mtime_ns = mtime
        with self._sessions_lock:
            self._session_rev_version += 1
        if changed:
            bus = getattr(self, "event_bus", None)
            if bus is not None:
                bus.publish(
                    "members.updated",
                    {
                        "action": "identities_reloaded",
                        "added": added,
                        "removed": removed,
                        "modified": modified,
                    },
                    owner_only=True,
                )
        return changed

    def _sqlite_fingerprint(self, db_path: Path):
        return sqlite_fingerprint(db_path)

    def _cached_registered_pairs(self):
        """Read paired identities with stat+TTL cache so unauthenticated/hot APIs avoid scanning SQLite."""
        pairing_dir = self.state / "pairing"
        reg_file = pairing_dir / "registry.sqlite"
        if not reg_file.is_file():
            return {}
        sig = self._sqlite_fingerprint(reg_file)
        now = time.monotonic()
        with self._paired_cache_lock:
            cached_sig, cached_at, cached_data = self._paired_cache
            if cached_sig == sig and (now - cached_at) < 2.0:
                return cached_data
        fresh = registered(pairing_dir)
        with self._paired_cache_lock:
            self._paired_cache = (sig, now, fresh)
        return fresh

    def check_login_rate_limit(self, client_ip: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds) for login attempts from `client_ip`."""
        key = str(client_ip or "unknown")
        now = time.monotonic()
        cutoff = now - LOGIN_FAIL_WINDOW_SECONDS
        with self._login_lock:
            bucket = self._login_failures.get(key)
            if not bucket:
                return True, 0
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                self._login_failures.pop(key, None)
                return True, 0
            if len(bucket) >= LOGIN_MAX_FAILURES:
                retry_after = max(1, int(math.ceil(bucket[0] + LOGIN_FAIL_WINDOW_SECONDS - now)))
                return False, retry_after
            return True, 0

    def record_login_failure(self, client_ip: str) -> None:
        key = str(client_ip or "unknown")
        now = time.monotonic()
        cutoff = now - LOGIN_FAIL_WINDOW_SECONDS
        with self._login_lock:
            if len(self._login_failures) > 1024:
                self._login_failures.clear()
            bucket = self._login_failures.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            bucket.append(now)

    def clear_login_failures(self, client_ip: str) -> None:
        with self._login_lock:
            self._login_failures.pop(str(client_ip or "unknown"), None)

    def session_ttl_seconds(self, actor):
        is_owner = bool(actor and actor == self.store.owner_id and not self.worker_only)
        return _owner_session_seconds() if is_owner else SESSION_SECONDS

    def prune_expired_sessions(self, *, now=None):
        """Remove expired web_sessions rows from SQLite and in-memory cache without holding locks over I/O."""
        ts = time.time() if now is None else float(now)
        with self._sessions_lock:
            stale = [k for k, v in self.sessions.items() if not v or float(v[1]) <= ts]
            for k in stale:
                self.sessions.pop(k, None)
        removed = 0
        try:
            with closing(self.store._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (ts,))
                    if cur.rowcount is not None and cur.rowcount > 0:
                        removed = cur.rowcount
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        except sqlite3.Error:
            pass
        return removed

    def create_session(self, actor, *, secure=False):
        """Create a SQLite-persisted session storing only SHA-256(cookie), bound token_hash, and secure flag."""
        self._maybe_reload_identities_if_stale()
        with self.lock:
            ident = self.identities.get(actor) or {}
            id_mtime = self._identities_mtime_ns
        token_hash = str(ident.get("token_hash") or "")
        ttl = self.session_ttl_seconds(actor)
        session = secrets.token_urlsafe(32)
        sh = _session_hash(session)
        now = time.time()
        expires = now + ttl
        secure_flag = 1 if secure else 0
        with closing(self.store._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now,))
                conn.execute(
                    "INSERT INTO web_sessions(session_hash, actor, token_hash, created_at, expires_at, last_seen_at, secure) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (sh, actor, token_hash, now, expires, now, secure_flag),
                )
                conn.execute(
                    "DELETE FROM web_sessions WHERE actor = ? AND session_hash NOT IN ("
                    "SELECT session_hash FROM web_sessions WHERE actor = ? "
                    "ORDER BY last_seen_at DESC, created_at DESC LIMIT ?)",
                    (actor, actor, MAX_SESSIONS_PER_ACTOR),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        db_fp = self._sqlite_fingerprint(Path(self.store.db_path))
        with self._sessions_lock:
            rev_ver = self._session_rev_version
            actor_ver = self._actor_rev_version.get(actor, 0)
            self._put_session_cache_locked(
                sh,
                (
                    actor,
                    expires,
                    now,
                    token_hash,
                    bool(secure_flag),
                    time.monotonic(),
                    rev_ver,
                    actor_ver,
                    id_mtime,
                    db_fp,
                ),
            )
        return session, ttl

    def resolve_session_ex(self, raw_key):
        """Resolve a cookie session using bounded TTL+revocation-versioned cache first, then lock-free SQLite."""
        if not raw_key or not isinstance(raw_key, str):
            return None, None, False
        sh = _session_hash(raw_key)
        self._maybe_reload_identities_if_stale()
        now = time.time()
        now_mono = time.monotonic()
        with self.lock:
            identities_snap = self.identities
            id_mtime = self._identities_mtime_ns
        db_fp = self._sqlite_fingerprint(Path(self.store.db_path))

        cached = None
        with self._sessions_lock:
            entry = self.sessions.get(sh)
            if isinstance(entry, tuple) and len(entry) >= 10:
                (
                    c_actor,
                    c_expires,
                    c_last_seen,
                    c_token_hash,
                    c_secure,
                    c_cached_at,
                    c_rev_ver,
                    c_actor_ver,
                    c_id_mtime,
                    c_db_fp,
                ) = entry[:10]
                if (
                    c_rev_ver == self._session_rev_version
                    and c_actor_ver == self._actor_rev_version.get(c_actor, 0)
                    and c_id_mtime == id_mtime
                    and c_db_fp == db_fp
                    and (now_mono - c_cached_at) < SESSION_CACHE_TTL_SECONDS
                    and c_expires > now
                ):
                    if isinstance(self.sessions, OrderedDict):
                        self.sessions.move_to_end(sh)
                    cached = (c_actor, c_expires, c_last_seen, c_token_hash, c_secure)

        if cached is not None:
            c_actor, c_expires, c_last_seen, c_token_hash, c_secure = cached
            ident = identities_snap.get(c_actor)
            current_hash = str((ident or {}).get("token_hash") or "")
            valid_ident = (
                isinstance(ident, dict)
                and not is_archived(ident)
                and ident.get("role") == "user"
                and bool(c_token_hash)
                and bool(current_hash)
                and hmac.compare_digest(c_token_hash, current_hash)
            )
            is_owner = c_actor == self.store.owner_id and not self.worker_only
            needs_renewal = is_owner and (now - c_last_seen >= OWNER_SESSION_RENEW_INTERVAL)
            if valid_ident and not needs_renewal:
                return c_actor, None, bool(c_secure)

        with self._sessions_lock:
            start_rev_ver = self._session_rev_version
        with closing(self.store._connect()) as conn:
            row = conn.execute(
                "SELECT actor, token_hash, expires_at, last_seen_at, secure FROM web_sessions WHERE session_hash = ?",
                (sh,),
            ).fetchone()
            if row is None:
                with self._sessions_lock:
                    self.sessions.pop(sh, None)
                return None, None, False
            actor = str(row["actor"] or "")
            stored_hash = str(row["token_hash"] or "")
            expires_at = float(row["expires_at"] or 0.0)
            last_seen_at = float(row["last_seen_at"] or 0.0)
            is_secure = bool(row["secure"]) if "secure" in row.keys() else False
            ident = identities_snap.get(actor)
            current_hash = str((ident or {}).get("token_hash") or "")
            valid_identity = (
                isinstance(ident, dict)
                and not is_archived(ident)
                and ident.get("role") == "user"
                and bool(stored_hash)
                and bool(current_hash)
                and hmac.compare_digest(stored_hash, current_hash)
            )
            if valid_identity:
                try:
                    self.store.require_grant(conn, actor, ident)
                except Fault:
                    valid_identity = False
            if expires_at <= now or not valid_identity:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("DELETE FROM web_sessions WHERE session_hash = ?", (sh,))
                    conn.execute("COMMIT")
                except sqlite3.Error:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                with self._sessions_lock:
                    self.sessions.pop(sh, None)
                return None, None, False

            renew_ttl = None
            is_owner = actor == self.store.owner_id and not self.worker_only
            if is_owner and (now - last_seen_at >= OWNER_SESSION_RENEW_INTERVAL):
                ttl = self.session_ttl_seconds(actor)
                new_expires = now + ttl
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE web_sessions SET expires_at = ?, last_seen_at = ? WHERE session_hash = ?",
                        (new_expires, now, sh),
                    )
                    conn.execute("COMMIT")
                    expires_at = new_expires
                    last_seen_at = now
                    renew_ttl = ttl
                except sqlite3.OperationalError:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")

        post_db_fp = self._sqlite_fingerprint(Path(self.store.db_path))
        with self._sessions_lock:
            if self._session_rev_version == start_rev_ver:
                actor_ver = self._actor_rev_version.get(actor, 0)
                self._put_session_cache_locked(
                    sh,
                    (
                        actor,
                        expires_at,
                        last_seen_at,
                        stored_hash,
                        is_secure,
                        time.monotonic(),
                        start_rev_ver,
                        actor_ver,
                        id_mtime,
                        post_db_fp,
                    ),
                )
        return actor, renew_ttl, is_secure

    def resolve_session(self, raw_key):
        """Resolve a cookie session against cache/SQLite; returns `(actor, renew_ttl)`."""
        actor, renew_ttl, _ = self.resolve_session_ex(raw_key)
        return actor, renew_ttl

    def delete_session(self, raw_key):
        """Delete a single cookie session from SQLite & cache, bump revocation version, and close its SSE streams."""
        if not raw_key or not isinstance(raw_key, str):
            return False
        sh = _session_hash(raw_key)
        was_secure = False
        if getattr(self, "community", None):
            self.community.forget(sh)
        with self._sessions_lock:
            entry = self.sessions.pop(sh, None)
            if isinstance(entry, tuple) and len(entry) >= 5:
                was_secure = bool(entry[4])
            self._session_rev_version += 1
        with closing(self.store._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not was_secure:
                    row = conn.execute("SELECT secure FROM web_sessions WHERE session_hash = ?", (sh,)).fetchone()
                    if row is not None and row["secure"]:
                        was_secure = True
                conn.execute("DELETE FROM web_sessions WHERE session_hash = ?", (sh,))
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        self.event_bus.close_session(sh)
        return was_secure

    def invalidate_actor_sessions(self, actor):
        """Atomically remove all active cookie sessions for actor, bump revocation version, and close active SSE."""
        if not actor:
            return 0
        removed_mem = 0
        with self._sessions_lock:
            stale = [key for key, val in self.sessions.items() if val and val[0] == actor]
            for key in stale:
                self.sessions.pop(key, None)
                if getattr(self, "community", None):
                    self.community.forget(key)
                removed_mem += 1
            self._session_rev_version += 1
            self._actor_rev_version[actor] = self._actor_rev_version.get(actor, 0) + 1
        removed_db = 0
        with closing(self.store._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute("DELETE FROM web_sessions WHERE actor = ?", (actor,))
                removed_db = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        self.event_bus.close_actor(actor)
        return max(removed_mem, removed_db)

    def record_contact(self, actor, *, publish=True):
        now = time.monotonic()
        should_touch = False
        with self._presence_lock:
            was_stale = now - self.seen.get(actor, float("-inf")) >= 45
            self.seen[actor] = now
            if self.worker_only and actor == AGENT and now - self.last_presence_write >= 10:
                self.last_presence_write = now
                should_touch = True
        if should_touch:
            try:
                self.lan_seen_path.touch(mode=0o600)
            except OSError:
                pass
        if publish or was_stale:
            bus = getattr(self, "event_bus", None)
            if bus is not None:
                payload = {"actor": actor, "online": True}
                if was_stale:
                    payload["recovered"] = True
                bus.publish("presence.seen", payload, owner_only=True)

    record_presence = record_contact

    def _scope_coordinators(self, scope):
        if not scope:
            return set()
        active = set()
        with closing(self.store._connect()) as conn:
            for actor_id, ident in tuple(self.identities.items()):
                if not ident.get("coordinator") or scope not in ident.get("scopes", ()):
                    continue
                if (self.state / f"{actor_id}.revoked").exists():
                    continue
                try:
                    self.store.require_grant(conn, actor_id, ident)
                except Fault:
                    continue
                active.add(actor_id)
        return active

    def is_saber_revoked(self):
        if (self.state / "saber.revoked").exists():
            return True
        saber_ident = self.identities.get("saber")
        rev = credential_revision("saber", saber_ident) if saber_ident else None
        with closing(self.store._connect()) as conn:
            if rev:
                row = conn.execute(
                    "SELECT 1 FROM persona_revocations WHERE actor='saber' AND revision IN (?, '*')",
                    (rev,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM persona_revocations WHERE actor='saber'",
                ).fetchone()
        return row is not None


__all__ = [
    "LOGIN_FAIL_WINDOW_SECONDS",
    "LOGIN_MAX_FAILURES",
    "MAX_SESSIONS_PER_ACTOR",
    "MAX_SESSION_CACHE_ENTRIES",
    "OWNER_SESSION_DAYS_DEFAULT",
    "OWNER_SESSION_RENEW_INTERVAL",
    "RelayAuthMixin",
    "SESSION_CACHE_TTL_SECONDS",
    "SESSION_SECONDS",
    "_is_loopback_hostname",
    "_is_private_or_loopback_ip",
    "_is_tauri_origin",
    "_load_saber_internal_token",
    "_normalize_netloc",
    "_owner_session_seconds",
    "_session_hash",
    "check_write_origin",
    "derive_member_metadata",
    "enrich_identity_entry",
    "is_valid_host_header",
    "resolve_local_node_id",
    "sqlite_fingerprint",
]
