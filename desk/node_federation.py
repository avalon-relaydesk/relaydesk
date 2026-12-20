"""5-Form Multi-Saber Federation Store, Hub APIs, and Zero-Inbound Outbound Spoke Daemon.

Architecture:
- Each Avalon node runs its own local Relay (:8765), local Saber ADK (:8779), and isolated
  local `saber.sqlite` memory with one of the 5 Saber forms:
    knight   (圣光骑士) · scholar (智慧学者) · traveler (星海旅人)
    explorer (未来探索者) · poet (梦境诗人)
- Hub-and-Spoke zero-public-exposure federation:
  Spoke nodes (e.g. Windows PCs) open ZERO inbound ports. They connect outbound over
  Tailscale (`100.64.0.0/10`) or LAN private-CA HTTPS (`:8767`) using their paired device
  credentials, pushing heartbeat/roster via `POST /api/pair/nodes/sync` and returning
  Ed25519-signed replies via `POST /api/pair/nodes/a2a-reply`.
- All SQLite access uses `desk.sqlite_compat.configure_connection(..., set_journal=True)`
  to remain 100% ntfs3-safe (`DELETE` journal mode).
"""
from __future__ import annotations

import argparse
import base64
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
from http.client import HTTPException
import ipaddress
import json
import math
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from urllib import error as urlerror, request as urlrequest
from urllib.parse import parse_qs, urlsplit
import uuid

from . import binding_proof, e2ee
from .enrollment import CGNAT_V4, PRIVATE_V4
from .federation_cards import (
    MAX_AGENT_CARD_BYTES,
    UNIFIED_AGENT_CARD_PROTOCOL,
    _AGENT_CARD_SIG_KEYS,
    _canonical_reply_bytes,
    _extract_agent_card_sig_and_pub,
    _extract_agent_card_sig_meta,
    _load_or_create_reply_signing_key,
    _sanitize_agent_card,
    _strip_agent_card_signature_fields,
    build_signed_local_agent_card,
    canonical_agent_card_bytes,
    extract_card_skill_tags,
    select_best_node_for_skills,
    sign_agent_card,
    sign_node_reply,
    verify_agent_card,
    verify_node_reply_signature,
)
from .federation_endpoints import (
    FORBIDDEN_LOOPBACK_PORTS,
    _FAKE_IP_BENCHMARK_NET,
    _IF_TYPE_ETHERNET,
    _IF_TYPE_LOOPBACK,
    _IF_TYPE_TUNNEL,
    _IF_TYPE_WIFI,
    _VIRTUAL_IFACE_PATTERNS,
    _b64url_decode_nopad,
    _b64url_encode_nopad,
    _compute_broadcast_ipv4,
    _find_tailscale_cli,
    _is_safe_direct_probe_host,
    _linux_ioctl_ipv4_addresses,
    _linux_ioctl_ipv4_interfaces,
    _tailscale_guide_hint,
    _udp_route_probe_ipv4,
    _windows_adapter_ipv4_interfaces,
    classify_interface_virtual,
    classify_ipv4,
    decode_pair_key,
    default_peer_port,
    default_probe_endpoint,
    encode_pair_key,
    enumerate_candidate_endpoints,
    enumerate_local_ipv4_addresses,
    enumerate_local_network_interfaces,
    enumerate_physical_lan_interfaces,
    parse_tailscale_status_json,
    probe_and_upgrade_peers,
    probe_network_readiness,
    probe_tailscale_status,
    select_best_transport,
    validate_external_host_ssrf,
)
from .federation_policy import (
    DEFAULT_MAX_FEDERATED_NODES,
    DEFAULT_PEER_PORT,
    DEFAULT_TRUST_TIER,
    EXTERNAL_PEER_DEFAULT_KINDS,
    EXTERNAL_PEER_MAX_KINDS,
    FORM_ID_RE,
    LAN_PROBE_TIMEOUT,
    MAX_FEDERATED_NODES,
    MAX_FEDERATED_NODES_CAP,
    MAX_FEDERATION_HOPS,
    MAX_PAIR_KEY_CHARS,
    MAX_WAIT_SECONDS,
    NODE_ID_RE,
    NODE_IDLE_SECONDS,
    NODE_ONLINE_SECONDS,
    NodeIdentity,
    OWNER_SELF_DEFAULT_KINDS,
    PAIR_KEY_PREFIX,
    PAIR_PENDING_FILE,
    SABER_FORMS,
    TAILSCALE_PROBE_TIMEOUT,
    TRANSPORT_E2EE_RELAY,
    TRANSPORT_LAN_DIRECT,
    TRANSPORT_TAILSCALE_DIRECT,
    TRUST_TIER_EXTERNAL_PEER,
    TRUST_TIER_OWNER_SELF,
    VALID_FEDERATION_KINDS,
    VALID_FORMS,
    VALID_TRANSPORTS,
    VALID_TRUST_TIERS,
    VALID_VISUAL_PRESETS,
    VISUAL_PRESETS,
    _clean_short,
    _load_state_persona,
    _parse_float_strict,
    _parse_int_strict,
    _sanitize_a2a_url,
    _sanitize_local_agents,
    _sanitize_persona_meta,
    compute_effective_caller_tier,
    compute_node_status,
    default_allowed_kinds_for_tier,
    default_local_node_id,
    default_os_family,
    effective_allowed_kinds,
    get_max_federated_nodes,
    is_kind_allowed_for_node,
    normalize_allowed_kinds,
    normalize_federation_hop_metadata,
    normalize_form_id,
    normalize_node_id,
    normalize_trust_tier,
    normalize_visual_preset,
    read_local_saber_token,
    resolve_form_metadata,
)
from .fs_compat import (
    atomic_replace,
    ensure_private_dir,
    ensure_private_file_permissions,
    private_tempdir,
    windows_creationflags,
)
from .member_registry import (
    CLOUD_ACTOR_IDS,
    CLOUD_HOST_NODE_ID,
    CONNECTION_MODES,
    DisambiguationFault,
    MEMBER_ID_RE,
    MemberRegistry,
    ORIGIN_TYPES,
    _is_polluted_local_agent,
    _sanitize_reported_local_agents,
    build_roster,
    collect_purified_local_agents_from_state,
    derive_member_metadata,
    is_cloud_member_hint,
    normalize_connection_mode,
    resolve_local_node_id,
    resolve_target_address,
)
from .public_text import PRIVATE_MATERIAL
from .sqlite_compat import configure_connection
from .store import Fault, is_archived, timestamp
from .worker import NoRedirect

FEDERATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS federated_nodes (
    node_id TEXT PRIMARY KEY,
    form_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL,
    hostname TEXT NOT NULL,
    os_family TEXT NOT NULL,
    saber_a2a_url TEXT NOT NULL DEFAULT '',
    local_agents TEXT NOT NULL DEFAULT '[]',
    paired_actor TEXT NOT NULL DEFAULT '',
    last_seen REAL NOT NULL,
    updated_at TEXT NOT NULL,
    peer_ed25519_pub TEXT NOT NULL DEFAULT '',
    peer_x25519_pub TEXT NOT NULL DEFAULT '',
    sas_fingerprint TEXT NOT NULL DEFAULT '',
    candidate_endpoints_json TEXT NOT NULL DEFAULT '[]',
    rendezvous_url TEXT NOT NULL DEFAULT '',
    active_transport TEXT NOT NULL DEFAULT '',
    last_probe_at TEXT NOT NULL DEFAULT '',
    role_title TEXT NOT NULL DEFAULT '',
    visual_preset TEXT NOT NULL DEFAULT '',
    persona_meta_json TEXT NOT NULL DEFAULT '{}',
    trust_tier TEXT NOT NULL DEFAULT 'external_peer',
    allowed_kinds_json TEXT NOT NULL DEFAULT '',
    revoked_at TEXT NOT NULL DEFAULT '',
    agent_card_json TEXT NOT NULL DEFAULT '{}',
    agent_card_verified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS node_envelopes (
    envelope_id TEXT PRIMARY KEY,
    target_node_id TEXT NOT NULL,
    target_actor TEXT NOT NULL DEFAULT '',
    sender_actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    reply_payload TEXT,
    device_public_key TEXT,
    device_signature TEXT,
    relay_public_key TEXT,
    relay_signature TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS node_envelopes_target_status
    ON node_envelopes(target_node_id, status, created_at);
CREATE TABLE IF NOT EXISTS federation_policy_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id TEXT NOT NULL,
    envelope_id TEXT NOT NULL DEFAULT '',
    msg_type TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    trust_tier TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    source_transport TEXT NOT NULL DEFAULT '',
    peer_ip TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS federation_policy_audit_node
    ON federation_policy_audit(node_id, created_at);
"""

FEDERATED_NODES_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("peer_ed25519_pub", "TEXT NOT NULL DEFAULT ''"),
    ("peer_x25519_pub", "TEXT NOT NULL DEFAULT ''"),
    ("sas_fingerprint", "TEXT NOT NULL DEFAULT ''"),
    ("candidate_endpoints_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("rendezvous_url", "TEXT NOT NULL DEFAULT ''"),
    ("active_transport", "TEXT NOT NULL DEFAULT ''"),
    ("last_probe_at", "TEXT NOT NULL DEFAULT ''"),
    ("role_title", "TEXT NOT NULL DEFAULT ''"),
    ("visual_preset", "TEXT NOT NULL DEFAULT ''"),
    ("persona_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("trust_tier", "TEXT NOT NULL DEFAULT 'external_peer'"),
    ("allowed_kinds_json", "TEXT NOT NULL DEFAULT ''"),
    ("revoked_at", "TEXT NOT NULL DEFAULT ''"),
    ("agent_card_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("agent_card_verified", "INTEGER NOT NULL DEFAULT 0"),
)

_WAITER_LOCK = threading.Lock()
_NODE_WAITERS: dict[tuple[str, str], threading.Condition] = {}
_ENVELOPE_WAITERS: dict[tuple[str, str], threading.Condition] = {}
_ENVELOPE_WAITER_COUNTS: dict[tuple[str, str], int] = {}


def _get_condition(registry: dict[tuple[str, str], threading.Condition], db_key: str, item_key: str) -> threading.Condition:
    key = (db_key, item_key)
    with _WAITER_LOCK:
        cond = registry.get(key)
        if cond is None:
            cond = threading.Condition()
            registry[key] = cond
        return cond


def _acquire_envelope_condition(db_key: str, envelope_id: str) -> threading.Condition:
    key = (db_key, envelope_id)
    with _WAITER_LOCK:
        cond = _ENVELOPE_WAITERS.get(key)
        if cond is None:
            cond = threading.Condition()
            _ENVELOPE_WAITERS[key] = cond
        _ENVELOPE_WAITER_COUNTS[key] = _ENVELOPE_WAITER_COUNTS.get(key, 0) + 1
        return cond


def _release_envelope_condition(db_key: str, envelope_id: str) -> None:
    key = (db_key, envelope_id)
    with _WAITER_LOCK:
        remaining = _ENVELOPE_WAITER_COUNTS.get(key, 0) - 1
        if remaining <= 0:
            _ENVELOPE_WAITER_COUNTS.pop(key, None)
            _ENVELOPE_WAITERS.pop(key, None)
        else:
            _ENVELOPE_WAITER_COUNTS[key] = remaining


def _notify_condition(registry: dict[tuple[str, str], threading.Condition], db_key: str, item_key: str) -> None:
    key = (db_key, item_key)
    with _WAITER_LOCK:
        cond = registry.get(key)
    if cond is not None:
        with cond:
            cond.notify_all()


def _notify_sync_trust_change(state_dir: Path | None, node_id: str, *, trust_tier: str = "", revoked: bool = False) -> None:
    if state_dir is None:
        return
    sync_db = Path(state_dir) / "sync.sqlite"
    if not sync_db.is_file():
        return
    try:
        from .sync_engine import SyncEngine

        engine = SyncEngine(Path(state_dir))
        engine.handle_peer_trust_change(node_id, trust_tier=trust_tier, revoked=revoked)
    except Exception:
        pass


class NodeFederationStore:
    """ntfs3-safe SQLite store managing federated Avalon nodes and Hub<->Spoke envelopes."""

    def __init__(self, db_path: str | Path, *, state_dir: str | Path | None = None, max_nodes: int | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_key = str(self.db_path.resolve(strict=False))
        self.state_dir = Path(state_dir) if state_dir is not None else self.db_path.parent
        if max_nodes is not None:
            try:
                parsed_max = _parse_int_strict(max_nodes, field="max_nodes")
            except ValueError as exc:
                raise ValueError("max_nodes must be a finite integer") from exc
            self._explicit_max_nodes = max(1, min(parsed_max, MAX_FEDERATED_NODES_CAP))
        else:
            self._explicit_max_nodes = None
        ensure_private_dir(self.db_path.parent, parents=True, exist_ok=True)
        with closing(self._connect(set_journal=True)) as conn:
            conn.executescript(FEDERATION_SCHEMA)
            self._migrate_federated_nodes(conn)

    def effective_max_nodes(self) -> int:
        if self._explicit_max_nodes is not None:
            return self._explicit_max_nodes
        return get_max_federated_nodes()

    def _migrate_federated_nodes(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {row[1] for row in conn.execute("PRAGMA table_info(federated_nodes)").fetchall()}
            for col_name, col_def in FEDERATED_NODES_MIGRATIONS:
                if col_name not in existing:
                    try:
                        conn.execute(f"ALTER TABLE federated_nodes ADD COLUMN {col_name} {col_def}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column name" not in str(exc).lower():
                            raise
            # Smooth idempotent v3.4 -> v3.5 upgrade for unmodified owner_self default allowlists:
            # strictly skips empty `[]` or any manually narrowed/custom allowlist (preserves SEC-P0-01).
            legacy_v34_owner_defaults = frozenset({
                "ping",
                "heartbeat",
                "saber_command",
                "a2a_jsonrpc",
                "roundtable",
                "handoff",
            })
            legacy_rows = conn.execute(
                "SELECT node_id, allowed_kinds_json FROM federated_nodes "
                "WHERE trust_tier=? AND revoked_at='' AND allowed_kinds_json<>''",
                (TRUST_TIER_OWNER_SELF,),
            ).fetchall()
            for r in legacy_rows:
                try:
                    loaded = json.loads(r["allowed_kinds_json"] or "")
                except ValueError:
                    continue
                if isinstance(loaded, list) and frozenset(str(x).strip().lower() for x in loaded) == legacy_v34_owner_defaults:
                    conn.execute(
                        "UPDATE federated_nodes SET allowed_kinds_json=? WHERE node_id=?",
                        (json.dumps(list(OWNER_SELF_DEFAULT_KINDS), ensure_ascii=False), r["node_id"]),
                    )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def _connect(self, *, set_journal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        configure_connection(conn, self.db_path, timeout_ms=10000, set_journal=set_journal)
        return conn

    def _row_to_node(self, row: sqlite3.Row, *, now: float | None = None) -> NodeIdentity:
        keys = set(row.keys())
        try:
            agents = json.loads(row["local_agents"] or "[]")
        except ValueError:
            agents = []
        try:
            endpoints = json.loads((row["candidate_endpoints_json"] if "candidate_endpoints_json" in keys else "[]") or "[]")
        except ValueError:
            endpoints = []
        try:
            persona_meta = json.loads((row["persona_meta_json"] if "persona_meta_json" in keys else "{}") or "{}")
        except ValueError:
            persona_meta = {}
        raw_tier = (row["trust_tier"] or "") if "trust_tier" in keys else ""
        eff_tier = (
            raw_tier.strip().lower()
            if raw_tier.strip().lower() in VALID_TRUST_TIERS
            else (TRUST_TIER_OWNER_SELF if row["role"] == "hub" else DEFAULT_TRUST_TIER)
        )
        raw_allowed_str = (
            str(row["allowed_kinds_json"] or "").strip() if "allowed_kinds_json" in keys else ""
        )
        parsed_allowed: list[str] | None
        if not raw_allowed_str:
            # Blank column = legacy/unset row -> fall back to tier default.
            parsed_allowed = None
        else:
            try:
                loaded_allowed = json.loads(raw_allowed_str)
                parsed_allowed = loaded_allowed if isinstance(loaded_allowed, list) else None
            except ValueError:
                parsed_allowed = None
        eff_allowed = effective_allowed_kinds(eff_tier, parsed_allowed)
        revoked_at = (row["revoked_at"] or "") if "revoked_at" in keys else ""
        try:
            agent_card = json.loads((row["agent_card_json"] if "agent_card_json" in keys else "{}") or "{}")
        except ValueError:
            agent_card = {}
        agent_card_verified = bool(row["agent_card_verified"]) if "agent_card_verified" in keys else False
        return NodeIdentity(
            node_id=row["node_id"],
            form_id=row["form_id"],
            display_name=row["display_name"],
            role=row["role"],
            hostname=row["hostname"],
            os_family=row["os_family"],
            saber_a2a_url=row["saber_a2a_url"] or "",
            local_agents=agents if isinstance(agents, list) else [],
            last_seen=float(row["last_seen"] or 0.0),
            status=compute_node_status(float(row["last_seen"] or 0.0), now=now, is_local=(row["role"] == "hub")),
            paired_actor=row["paired_actor"] or "",
            updated_at=row["updated_at"] or "",
            peer_ed25519_pub=(row["peer_ed25519_pub"] or "") if "peer_ed25519_pub" in keys else "",
            peer_x25519_pub=(row["peer_x25519_pub"] or "") if "peer_x25519_pub" in keys else "",
            sas_fingerprint=(row["sas_fingerprint"] or "") if "sas_fingerprint" in keys else "",
            candidate_endpoints=endpoints if isinstance(endpoints, list) else [],
            rendezvous_url=(row["rendezvous_url"] or "") if "rendezvous_url" in keys else "",
            active_transport=(row["active_transport"] or "") if "active_transport" in keys else "",
            last_probe_at=(row["last_probe_at"] or "") if "last_probe_at" in keys else "",
            role_title=(row["role_title"] or "") if "role_title" in keys else "",
            visual_preset=(row["visual_preset"] or "") if "visual_preset" in keys else "",
            persona_meta=persona_meta if isinstance(persona_meta, dict) else {},
            trust_tier=eff_tier,
            allowed_kinds=eff_allowed,
            revoked_at=revoked_at,
            agent_card=agent_card if isinstance(agent_card, dict) else {},
            agent_card_verified=agent_card_verified,
        )

    def upsert_node(
        self,
        *,
        node_id: str,
        form_id: str,
        display_name: str,
        role: str = "spoke",
        hostname: str = "",
        os_family: str = "",
        saber_a2a_url: str = "",
        local_agents: list[dict[str, Any]] | None = None,
        paired_actor: str = "",
        peer_ed25519_pub: str = "",
        peer_x25519_pub: str = "",
        sas_fingerprint: str = "",
        candidate_endpoints: list[dict[str, Any]] | None = None,
        rendezvous_url: str = "",
        active_transport: str = "",
        last_probe_at: str = "",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        trust_tier: str | None = None,
        allowed_kinds: list[str] | None = None,
        revoked_at: str | None = None,
        clear_revoked: bool = False,
        from_pair_sync: bool = False,
        agent_card: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> NodeIdentity:
        clean_id = normalize_node_id(node_id)
        clean_form = normalize_form_id(form_id)
        clean_role = "hub" if role == "hub" else "spoke"
        clean_meta = _sanitize_persona_meta(persona_meta)
        clean_role_title = _clean_short(role_title or clean_meta.get("role_title") or "", "", limit=80)
        if clean_role_title and PRIVATE_MATERIAL.search(clean_role_title):
            raise Fault(400, "role_title 不得包含密钥、本机路径或私有凭据")
        clean_preset = normalize_visual_preset(
            visual_preset or clean_meta.get("visual_preset"),
            fallback=(clean_form if clean_form in VALID_FORMS else ""),
        )
        form_meta = resolve_form_metadata(
            clean_form,
            display_name=str(display_name or ""),
            role_title=clean_role_title,
            visual_preset=clean_preset,
            persona_meta=clean_meta,
            state_dir=self.state_dir,
        )
        clean_name = _clean_short(display_name, f"{form_meta['name']} ({clean_id})", limit=80)
        if PRIVATE_MATERIAL.search(clean_name):
            raise Fault(400, "display_name 不得包含密钥、本机路径或私有凭据")
        clean_host = _clean_short(hostname, clean_id, limit=64)
        clean_os = _clean_short(os_family, default_os_family(), limit=24).lower()
        clean_url = _sanitize_a2a_url(saber_a2a_url)
        has_explicit_agents = local_agents is not None
        clean_agents = _sanitize_reported_local_agents(local_agents or [], host_node_id=clean_id)
        clean_ed_pub = str(peer_ed25519_pub or "").strip().lower()
        clean_x_pub = str(peer_x25519_pub or "").strip().lower()
        clean_sas = str(sas_fingerprint or "").strip()[:64]
        clean_rv_url = str(rendezvous_url or "").strip().rstrip("/")[:512]
        clean_transport = str(active_transport or "").strip().lower()
        if clean_transport not in VALID_TRANSPORTS:
            raise Fault(400, f"无效的传输路径类型：{active_transport!r}")
        clean_probe_at = str(last_probe_at or "").strip()[:64]
        if isinstance(candidate_endpoints, list):
            from .peer_transport import _sanitize_endpoints_list

            sanitized_eps = _sanitize_endpoints_list(candidate_endpoints, allow_loopback=True)
            eps_json = json.dumps(sanitized_eps, ensure_ascii=False)
        else:
            eps_json = ""
        meta_json = json.dumps(clean_meta, ensure_ascii=False) if clean_meta else "{}"
        clean_card = _sanitize_agent_card(agent_card) if agent_card is not None else None
        explicit_tier = normalize_trust_tier(trust_tier) if trust_tier is not None else None
        ts_epoch = time.time() if now is None else float(now)
        ts_iso = timestamp(ts_epoch)
        cap = self.effective_max_nodes()

        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT node_id, paired_actor, role, peer_ed25519_pub, trust_tier, allowed_kinds_json, revoked_at, "
                "agent_card_json, agent_card_verified, local_agents "
                "FROM federated_nodes WHERE node_id=?",
                (clean_id,),
            ).fetchone()
            if existing is not None:
                if clean_role == "spoke" and existing["role"] == "hub":
                    raise Fault(403, "远端节点不得覆盖中枢 Hub 节点标识")
                if from_pair_sync:
                    if not paired_actor:
                        raise Fault(403, "缺少有效的配对设备身份")
                    if existing["revoked_at"]:
                        raise Fault(403, f"节点 {clean_id} 已被吊销，拒绝同步")
                    if existing["peer_ed25519_pub"]:
                        raise Fault(403, f"节点 {clean_id} 为 E2EE 直连节点，禁止通过配对同步接口覆写")
                    if not existing["paired_actor"] or existing["paired_actor"] != paired_actor:
                        raise Fault(403, f"节点 {clean_id} 归其他已配对设备或中枢所有")
                elif clean_role == "spoke" and paired_actor:
                    # Non-sync direct callers passing a paired_actor must also strictly match ownership
                    # and must never hijack empty-paired_actor E2EE nodes.
                    if existing["peer_ed25519_pub"] and not clean_ed_pub:
                        raise Fault(403, f"节点 {clean_id} 为 E2EE 节点，禁止通过配对身份覆写")
                    if existing["paired_actor"] != paired_actor:
                        raise Fault(403, f"节点 {clean_id} 归其他已配对设备所有")
                cur_tier = str(existing["trust_tier"] or "").strip().lower()
                if cur_tier not in VALID_TRUST_TIERS:
                    cur_tier = TRUST_TIER_OWNER_SELF if clean_role == "hub" else DEFAULT_TRUST_TIER
                final_tier = explicit_tier if explicit_tier is not None else cur_tier
                if allowed_kinds is not None:
                    norm_kinds = normalize_allowed_kinds(allowed_kinds, trust_tier=final_tier)
                    final_kinds_json = json.dumps(norm_kinds, ensure_ascii=False)
                elif explicit_tier is not None:
                    final_kinds_json = json.dumps(default_allowed_kinds_for_tier(final_tier), ensure_ascii=False)
                else:
                    final_kinds_json = str(
                        existing["allowed_kinds_json"] if existing["allowed_kinds_json"] is not None else ""
                    )
                if clear_revoked:
                    final_revoked_at = ""
                elif revoked_at is not None:
                    final_revoked_at = str(revoked_at).strip()[:64]
                else:
                    final_revoked_at = str(existing["revoked_at"] or "")
                eff_ed_pub = clean_ed_pub or str(existing["peer_ed25519_pub"] or "").strip().lower()
                if clean_card is not None:
                    card_ok, _ = verify_agent_card(
                        clean_card,
                        expected_ed25519_pub=eff_ed_pub or None,
                        expected_node_id=clean_id,
                    )
                    if bool(existing["agent_card_verified"]) and not card_ok:
                        # Never downgrade/overwrite an already verified AgentCard with an unverified one.
                        final_card_json = str(existing["agent_card_json"] or "{}")
                        final_card_verified = 1
                    else:
                        final_card_json = json.dumps(clean_card, ensure_ascii=False)
                        final_card_verified = 1 if card_ok else 0
                else:
                    final_card_json = str(existing["agent_card_json"] or "{}")
                    final_card_verified = int(existing["agent_card_verified"] or 0)
            else:
                if from_pair_sync:
                    if not paired_actor:
                        raise Fault(403, "缺少有效的配对设备身份")
                    other_bound = conn.execute(
                        "SELECT node_id FROM federated_nodes WHERE paired_actor=? AND role='spoke' LIMIT 1",
                        (paired_actor,),
                    ).fetchone()
                    if other_bound is not None and other_bound["node_id"] != clean_id:
                        raise Fault(
                            403,
                            f"配对设备 {paired_actor} 已绑定节点 {other_bound['node_id']}，禁止重复注册其他节点标识",
                        )
                count_row = conn.execute("SELECT COUNT(*) FROM federated_nodes").fetchone()
                total_nodes = int(count_row[0]) if count_row else 0
                # Reserve 1 slot for the local Hub if no Hub row is explicitly stored yet.
                hub_row = conn.execute("SELECT 1 FROM federated_nodes WHERE role='hub' LIMIT 1").fetchone()
                effective_total = total_nodes + (0 if (hub_row or clean_role == "hub") else 1)
                if effective_total >= cap:
                    raise Fault(
                        409,
                        f"阿瓦隆联邦节点数已达上限（最多 {cap} 台节点）",
                    )
                final_tier = (
                    explicit_tier
                    if explicit_tier is not None
                    else (TRUST_TIER_OWNER_SELF if clean_role == "hub" else DEFAULT_TRUST_TIER)
                )
                final_kinds = (
                    normalize_allowed_kinds(allowed_kinds, trust_tier=final_tier)
                    if allowed_kinds is not None
                    else default_allowed_kinds_for_tier(final_tier)
                )
                final_kinds_json = json.dumps(final_kinds, ensure_ascii=False)
                final_revoked_at = "" if clear_revoked else str(revoked_at or "").strip()[:64]
                if clean_card is not None:
                    card_ok, _ = verify_agent_card(
                        clean_card,
                        expected_ed25519_pub=clean_ed_pub or None,
                        expected_node_id=clean_id,
                    )
                    final_card_json = json.dumps(clean_card, ensure_ascii=False)
                    final_card_verified = 1 if card_ok else 0
                else:
                    final_card_json = "{}"
                    final_card_verified = 0

            if has_explicit_agents:
                final_agents_json = json.dumps(clean_agents, ensure_ascii=False)
            elif existing is not None:
                try:
                    prev_agents = json.loads(existing["local_agents"] or "[]")
                except ValueError:
                    prev_agents = []
                final_agents_json = json.dumps(
                    _sanitize_reported_local_agents(prev_agents, host_node_id=clean_id),
                    ensure_ascii=False,
                )
            else:
                final_agents_json = "[]"

            conn.execute(
                """
                INSERT INTO federated_nodes(
                    node_id, form_id, display_name, role, hostname, os_family,
                    saber_a2a_url, local_agents, paired_actor, last_seen, updated_at,
                    peer_ed25519_pub, peer_x25519_pub, sas_fingerprint,
                    candidate_endpoints_json, rendezvous_url, active_transport, last_probe_at,
                    role_title, visual_preset, persona_meta_json,
                    trust_tier, allowed_kinds_json, revoked_at,
                    agent_card_json, agent_card_verified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    form_id=excluded.form_id,
                    display_name=excluded.display_name,
                    role=excluded.role,
                    hostname=excluded.hostname,
                    os_family=excluded.os_family,
                    saber_a2a_url=CASE WHEN excluded.saber_a2a_url<>'' THEN excluded.saber_a2a_url ELSE federated_nodes.saber_a2a_url END,
                    local_agents=excluded.local_agents,
                    paired_actor=CASE WHEN excluded.paired_actor<>'' THEN excluded.paired_actor ELSE federated_nodes.paired_actor END,
                    last_seen=excluded.last_seen,
                    updated_at=excluded.updated_at,
                    peer_ed25519_pub=CASE WHEN excluded.peer_ed25519_pub<>'' THEN excluded.peer_ed25519_pub ELSE federated_nodes.peer_ed25519_pub END,
                    peer_x25519_pub=CASE WHEN excluded.peer_x25519_pub<>'' THEN excluded.peer_x25519_pub ELSE federated_nodes.peer_x25519_pub END,
                    sas_fingerprint=CASE WHEN excluded.sas_fingerprint<>'' THEN excluded.sas_fingerprint ELSE federated_nodes.sas_fingerprint END,
                    candidate_endpoints_json=CASE WHEN excluded.candidate_endpoints_json NOT IN ('', '[]') THEN excluded.candidate_endpoints_json ELSE federated_nodes.candidate_endpoints_json END,
                    rendezvous_url=CASE WHEN excluded.rendezvous_url<>'' THEN excluded.rendezvous_url ELSE federated_nodes.rendezvous_url END,
                    active_transport=CASE WHEN excluded.active_transport<>'' THEN excluded.active_transport ELSE federated_nodes.active_transport END,
                    last_probe_at=CASE WHEN excluded.last_probe_at<>'' THEN excluded.last_probe_at ELSE federated_nodes.last_probe_at END,
                    role_title=CASE WHEN excluded.role_title<>'' THEN excluded.role_title ELSE federated_nodes.role_title END,
                    visual_preset=CASE WHEN excluded.visual_preset<>'' THEN excluded.visual_preset ELSE federated_nodes.visual_preset END,
                    persona_meta_json=CASE WHEN excluded.persona_meta_json NOT IN ('', '{}') THEN excluded.persona_meta_json ELSE federated_nodes.persona_meta_json END,
                    trust_tier=excluded.trust_tier,
                    allowed_kinds_json=excluded.allowed_kinds_json,
                    revoked_at=excluded.revoked_at,
                    agent_card_json=excluded.agent_card_json,
                    agent_card_verified=excluded.agent_card_verified
                """,
                (
                    clean_id,
                    clean_form,
                    clean_name,
                    clean_role,
                    clean_host,
                    clean_os,
                    clean_url,
                    final_agents_json,
                    paired_actor,
                    ts_epoch,
                    ts_iso,
                    clean_ed_pub,
                    clean_x_pub,
                    clean_sas,
                    eps_json or "[]",
                    clean_rv_url,
                    clean_transport,
                    clean_probe_at,
                    clean_role_title,
                    clean_preset,
                    meta_json,
                    final_tier,
                    final_kinds_json,
                    final_revoked_at,
                    final_card_json,
                    final_card_verified,
                ),
            )
            row = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
        assert row is not None
        return self._row_to_node(row, now=ts_epoch)

    def update_node_trust(
        self,
        node_id: str,
        *,
        trust_tier: str | None = None,
        allowed_kinds: list[str] | None = None,
    ) -> NodeIdentity | None:
        clean_id = normalize_node_id(node_id)
        explicit_tier = normalize_trust_tier(trust_tier) if trust_tier is not None else None
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
            if existing is None:
                return None
            if existing["role"] == "hub":
                raise Fault(400, "不能修改本机中枢节点的信任级别")
            if existing["revoked_at"]:
                raise Fault(409, "该节点已吊销，请重新配对后再调整信任策略")
            cur_tier = str(existing["trust_tier"] or "").strip().lower()
            if cur_tier not in VALID_TRUST_TIERS:
                cur_tier = DEFAULT_TRUST_TIER
            new_tier = explicit_tier if explicit_tier is not None else cur_tier
            if allowed_kinds is not None:
                new_kinds = normalize_allowed_kinds(allowed_kinds, trust_tier=new_tier)
            elif explicit_tier is not None:
                new_kinds = default_allowed_kinds_for_tier(new_tier)
            else:
                raw_existing_str = str(existing["allowed_kinds_json"] or "").strip()
                if not raw_existing_str:
                    raw_existing: list[str] | None = None
                else:
                    try:
                        loaded = json.loads(raw_existing_str)
                        raw_existing = loaded if isinstance(loaded, list) else None
                    except ValueError:
                        raw_existing = None
                new_kinds = effective_allowed_kinds(new_tier, raw_existing)
            conn.execute(
                """
                UPDATE federated_nodes
                SET trust_tier=?, allowed_kinds_json=?, updated_at=?
                WHERE node_id=?
                """,
                (new_tier, json.dumps(new_kinds, ensure_ascii=False), timestamp(), clean_id),
            )
            row = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
        if row is not None:
            _notify_sync_trust_change(self.state_dir, clean_id, trust_tier=new_tier, revoked=False)
        return self._row_to_node(row) if row is not None else None

    def revoke_node(self, node_id: str) -> NodeIdentity | None:
        clean_id = normalize_node_id(node_id)
        now_iso = timestamp()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
            if existing is None:
                return None
            if existing["role"] == "hub":
                raise Fault(400, "不能吊销本机中枢节点")
            conn.execute(
                "UPDATE federated_nodes SET revoked_at=?, updated_at=? WHERE node_id=?",
                (now_iso, now_iso, clean_id),
            )
            row = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
        if row is not None:
            _notify_sync_trust_change(self.state_dir, clean_id, trust_tier="", revoked=True)
        return self._row_to_node(row) if row is not None else None

    def delete_node(self, node_id: str) -> bool:
        clean_id = normalize_node_id(node_id)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT role FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
            if existing is None:
                return False
            if existing["role"] == "hub":
                raise Fault(400, "不能删除本机中枢节点")
            cur = conn.execute("DELETE FROM federated_nodes WHERE node_id=?", (clean_id,))
            deleted = cur.rowcount > 0
        if deleted:
            _notify_sync_trust_change(self.state_dir, clean_id, trust_tier="", revoked=True)
        return deleted

    def save_node_agent_card(
        self,
        node_id: str,
        agent_card: dict[str, Any],
        *,
        require_valid_signature: bool = False,
    ) -> NodeIdentity | None:
        """Validate (Ed25519 signature + privacy check) and persist a node's AgentCard metadata."""
        clean_id = normalize_node_id(node_id)
        clean_card = _sanitize_agent_card(agent_card)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
            if existing is None:
                return None
            if existing["revoked_at"]:
                raise Fault(403, f"节点 {clean_id} 已被吊销，拒绝更新 AgentCard")
            expected_pub = str(existing["peer_ed25519_pub"] or "").strip().lower() or None
            verified, reason = verify_agent_card(
                clean_card,
                expected_ed25519_pub=expected_pub,
                expected_node_id=clean_id,
            )
            if require_valid_signature and not verified:
                raise Fault(403, f"节点 {clean_id} 的 AgentCard Ed25519 验签失败（{reason}）")
            conn.execute(
                """
                UPDATE federated_nodes
                SET agent_card_json=?, agent_card_verified=?, updated_at=?
                WHERE node_id=?
                """,
                (json.dumps(clean_card, ensure_ascii=False), 1 if verified else 0, timestamp(), clean_id),
            )
            row = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
        return self._row_to_node(row) if row is not None else None

    def get_node_agent_card(self, node_id: str) -> dict[str, Any] | None:
        node = self.get_node(node_id)
        if node is None:
            return None
        return {
            "node_id": node.node_id,
            "agent_card": dict(node.agent_card),
            "verified": bool(node.agent_card_verified),
        }

    def record_policy_audit(
        self,
        *,
        node_id: str,
        decision: str,
        envelope_id: str = "",
        msg_type: str = "",
        kind: str = "",
        trust_tier: str = "",
        reason: str = "",
        source_transport: str = "",
        peer_ip: str = "",
    ) -> dict[str, Any]:
        now_iso = timestamp()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT INTO federation_policy_audit(
                    node_id, envelope_id, msg_type, kind, trust_tier,
                    decision, reason, source_transport, peer_ip, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(node_id or "").strip().lower()[:64],
                    str(envelope_id or "").strip()[:64],
                    str(msg_type or "").strip().lower()[:32],
                    str(kind or "").strip().lower()[:32],
                    str(trust_tier or "").strip().lower()[:32],
                    str(decision or "rejected").strip().lower()[:32],
                    str(reason or "").strip()[:300],
                    str(source_transport or "").strip()[:32],
                    str(peer_ip or "").strip()[:64],
                    now_iso,
                ),
            )
            audit_id = int(cur.lastrowid or 0)
        return {
            "id": audit_id,
            "node_id": str(node_id or "").strip().lower(),
            "envelope_id": envelope_id,
            "msg_type": msg_type,
            "kind": kind,
            "trust_tier": trust_tier,
            "decision": decision,
            "reason": reason,
            "source_transport": source_transport,
            "peer_ip": peer_ip,
            "created_at": now_iso,
        }

    def list_policy_audit(self, *, node_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        eff_limit = max(1, min(int(limit), 200))
        with closing(self._connect()) as conn:
            if node_id:
                rows = conn.execute(
                    "SELECT * FROM federation_policy_audit WHERE node_id=? ORDER BY id DESC LIMIT ?",
                    (str(node_id).strip().lower(), eff_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM federation_policy_audit ORDER BY id DESC LIMIT ?",
                    (eff_limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def update_node_transport(
        self,
        node_id: str,
        active_transport: str,
        *,
        candidate_endpoints: list[dict[str, Any]] | None = None,
        last_probe_at: str | None = None,
        rendezvous_url: str | None = None,
    ) -> NodeIdentity | None:
        clean_id = normalize_node_id(node_id)
        clean_transport = str(active_transport or "").strip().lower()
        if clean_transport not in VALID_TRANSPORTS:
            raise Fault(400, f"无效的传输路径类型：{active_transport!r}")
        probe_ts = last_probe_at or timestamp()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
            if existing is None:
                return None
            new_eps = (
                json.dumps(candidate_endpoints, ensure_ascii=False)
                if candidate_endpoints is not None
                else existing["candidate_endpoints_json"]
            )
            new_rv = (
                str(rendezvous_url).strip().rstrip("/")
                if rendezvous_url is not None
                else existing["rendezvous_url"]
            )
            conn.execute(
                """
                UPDATE federated_nodes
                SET active_transport=?, candidate_endpoints_json=?, rendezvous_url=?, last_probe_at=?, updated_at=?
                WHERE node_id=?
                """,
                (clean_transport, new_eps, new_rv, probe_ts, timestamp(), clean_id),
            )
            row = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (clean_id,)).fetchone()
        return self._row_to_node(row) if row is not None else None

    def get_node(self, node_id: str, *, now: float | None = None) -> NodeIdentity | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM federated_nodes WHERE node_id=?", (str(node_id),)).fetchone()
        return self._row_to_node(row, now=now) if row is not None else None

    def list_nodes(self, *, now: float | None = None) -> list[NodeIdentity]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM federated_nodes ORDER BY CASE WHEN role='hub' THEN 0 ELSE 1 END, node_id"
            ).fetchall()
        return [self._row_to_node(r, now=now) for r in rows]

    def enqueue_envelope(
        self,
        *,
        target_node_id: str,
        sender_actor: str,
        kind: str,
        payload: dict[str, Any],
        target_actor: str = "",
    ) -> dict[str, Any]:
        env_id = f"env-{uuid.uuid4().hex[:16]}"
        now_iso = timestamp()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            node = conn.execute(
                "SELECT node_id, paired_actor FROM federated_nodes WHERE node_id=?",
                (target_node_id,),
            ).fetchone()
            if node is None:
                raise Fault(404, f"找不到目标联邦节点：{target_node_id}")
            eff_actor = target_actor or (node["paired_actor"] or "")
            conn.execute(
                """
                INSERT INTO node_envelopes(
                    envelope_id, target_node_id, target_actor, sender_actor,
                    kind, payload, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    env_id,
                    target_node_id,
                    eff_actor,
                    sender_actor,
                    kind,
                    json.dumps(payload, ensure_ascii=False),
                    now_iso,
                    now_iso,
                ),
            )
        _notify_condition(_NODE_WAITERS, self.db_key, target_node_id)
        return {
            "envelope_id": env_id,
            "target_node_id": target_node_id,
            "target_actor": eff_actor,
            "sender_actor": sender_actor,
            "kind": kind,
            "payload": payload,
            "status": "pending",
            "created_at": now_iso,
        }

    def claim_pending_envelopes(self, node_id: str, *, limit: int = 8) -> list[dict[str, Any]]:
        now_iso = timestamp()
        claimed: list[dict[str, Any]] = []
        with closing(self._connect()) as conn:
            # Lock-free read probe before acquiring BEGIN IMMEDIATE on idle polls.
            has_pending = conn.execute(
                "SELECT 1 FROM node_envelopes WHERE target_node_id=? AND status='pending' LIMIT 1",
                (node_id,),
            ).fetchone()
            if has_pending is None:
                return []
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    """
                    SELECT envelope_id, target_node_id, target_actor, sender_actor, kind, payload, created_at
                    FROM node_envelopes
                    WHERE target_node_id=? AND status='pending'
                    ORDER BY created_at ASC
                    LIMIT ?
                    """,
                    (node_id, max(1, min(int(limit), 32))),
                ).fetchall()
                for row in rows:
                    conn.execute(
                        "UPDATE node_envelopes SET status='dispatched', updated_at=? WHERE envelope_id=?",
                        (now_iso, row["envelope_id"]),
                    )
                    try:
                        parsed_payload = json.loads(row["payload"])
                    except ValueError:
                        parsed_payload = {}
                    claimed.append({
                        "envelope_id": row["envelope_id"],
                        "target_node_id": row["target_node_id"],
                        "sender_actor": row["sender_actor"],
                        "kind": row["kind"],
                        "payload": parsed_payload,
                        "created_at": row["created_at"],
                    })
        return claimed

    def wait_for_envelopes(self, node_id: str, *, wait_seconds: float = 0.0, limit: int = 8) -> list[dict[str, Any]]:
        items = self.claim_pending_envelopes(node_id, limit=limit)
        try:
            wait_s = min(_parse_float_strict(wait_seconds, field="wait_seconds"), 25.0)
        except ValueError:
            wait_s = 0.0
        if items or wait_s <= 0:
            return items
        deadline = time.monotonic() + wait_s
        cond = _get_condition(_NODE_WAITERS, self.db_key, node_id)
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            with cond:
                cond.wait(timeout=min(remaining, 0.5))
            items = self.claim_pending_envelopes(node_id, limit=limit)
            if items:
                return items
        return []

    def record_reply(
        self,
        *,
        envelope_id: str,
        node_id: str,
        paired_actor: str,
        status: str,
        reply_payload: dict[str, Any],
        device_public_key: str | None = None,
        device_signature: str | None = None,
        require_signature: bool = False,
        from_pair_sync: bool = False,
    ) -> dict[str, Any]:
        raw_status = str(status or "replied").strip().lower()
        if raw_status in {"ok", "replied", "completed", "succeeded"}:
            clean_status = "replied"
        elif raw_status == "rejected":
            clean_status = "rejected"
        else:
            clean_status = "failed"
        now_iso = timestamp()

        if bool(device_public_key) != bool(device_signature):
            raise Fault(400, "远端节点 Ed25519 回执签名字段不完整")
        device_sig_verified = False
        if device_public_key and device_signature:
            device_sig_verified = verify_node_reply_signature(
                device_public_key, device_signature, envelope_id, node_id, clean_status, reply_payload
            )
            if not device_sig_verified:
                raise Fault(400, "远端节点 Ed25519 回执验签失败")

        relay_sig_info = sign_node_reply(
            self.state_dir,
            envelope_id,
            node_id,
            clean_status,
            reply_payload,
            key_name=binding_proof.RELAY_SIGNING_KEY_NAME,
        )

        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM node_envelopes WHERE envelope_id=?",
                (envelope_id,),
            ).fetchone()
            if row is None:
                raise Fault(404, f"找不到跨节点指令信封：{envelope_id}")
            if row["target_node_id"] != node_id:
                raise Fault(403, "信封目标节点不匹配")
            node_row = conn.execute(
                "SELECT node_id, paired_actor, peer_ed25519_pub, revoked_at FROM federated_nodes WHERE node_id=?",
                (node_id,),
            ).fetchone()
            if node_row is None:
                raise Fault(404, f"找不到目标联邦节点：{node_id}")
            if node_row["revoked_at"]:
                raise Fault(403, f"节点 {node_id} 已被吊销，拒绝接收回执")
            if from_pair_sync:
                if (
                    not paired_actor
                    or node_row["peer_ed25519_pub"]
                    or not node_row["paired_actor"]
                    or node_row["paired_actor"] != paired_actor
                ):
                    raise Fault(403, "当前配对设备无权回传该节点信封")
                if row["target_actor"] and row["target_actor"] != paired_actor:
                    raise Fault(403, "当前配对设备无权回传该信封")
            else:
                if row["target_actor"] and paired_actor and row["target_actor"] != paired_actor:
                    raise Fault(403, "当前配对设备无权回传该信封")
            if row["status"] in {"replied", "failed", "rejected"}:
                raise Fault(409, f"跨节点指令信封 {envelope_id} 已完成回执，拒绝重复覆写")

            expected_pub = str(node_row["peer_ed25519_pub"] or "").strip().lower()
            must_sign = bool(require_signature or from_pair_sync or expected_pub)
            if must_sign and e2ee.crypto_available():
                if not (device_public_key and device_signature):
                    raise Fault(400, "远端节点回执缺少必填的 Ed25519 公钥或签名")
            if expected_pub and device_public_key:
                if str(device_public_key).strip().lower() != expected_pub:
                    raise Fault(403, "远端节点回执公钥与已登记节点身份不匹配")

            conn.execute(
                """
                UPDATE node_envelopes
                SET status=?, reply_payload=?, device_public_key=?, device_signature=?,
                    relay_public_key=?, relay_signature=?, updated_at=?
                WHERE envelope_id=?
                """,
                (
                    clean_status,
                    json.dumps(reply_payload, ensure_ascii=False),
                    device_public_key,
                    device_signature,
                    relay_sig_info["public_key"],
                    relay_sig_info["signature"],
                    now_iso,
                    envelope_id,
                ),
            )

        _notify_condition(_ENVELOPE_WAITERS, self.db_key, envelope_id)
        return {
            "ok": True,
            "envelope_id": envelope_id,
            "node_id": node_id,
            "status": clean_status,
            "receipt": {
                "protocol": "avalon.federation.reply.v1",
                "envelope_id": envelope_id,
                "node_id": node_id,
                "device_signature_verified": device_sig_verified,
                "device_public_key": device_public_key,
                "device_signature": device_signature,
                "relay_public_key": relay_sig_info["public_key"],
                "relay_signature": relay_sig_info["signature"],
                "at": now_iso,
            },
        }

    def get_envelope(self, envelope_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM node_envelopes WHERE envelope_id=?",
                (envelope_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload"])
        except ValueError:
            payload = {}
        reply = None
        if row["reply_payload"]:
            try:
                reply = json.loads(row["reply_payload"])
            except ValueError:
                reply = {"raw": row["reply_payload"]}
        return {
            "envelope_id": row["envelope_id"],
            "target_node_id": row["target_node_id"],
            "sender_actor": row["sender_actor"],
            "kind": row["kind"],
            "payload": payload,
            "status": row["status"],
            "reply": reply,
            "receipt": {
                "protocol": "avalon.federation.reply.v1",
                "envelope_id": row["envelope_id"],
                "node_id": row["target_node_id"],
                "device_public_key": row["device_public_key"],
                "device_signature": row["device_signature"],
                "relay_public_key": row["relay_public_key"],
                "relay_signature": row["relay_signature"],
                "at": row["updated_at"],
            }
            if row["status"] in {"replied", "failed", "rejected"}
            else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def wait_for_reply(self, envelope_id: str, *, wait_seconds: float = 20.0) -> dict[str, Any]:
        env = self.get_envelope(envelope_id)
        if env is None:
            raise Fault(404, f"找不到跨节点指令信封：{envelope_id}")
        try:
            wait_s = min(_parse_float_strict(wait_seconds, field="wait_seconds"), MAX_WAIT_SECONDS)
        except ValueError:
            wait_s = 0.0
        if env["status"] in {"replied", "failed", "rejected"} or wait_s <= 0:
            return env
        deadline = time.monotonic() + wait_s
        cond = _acquire_envelope_condition(self.db_key, envelope_id)
        try:
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                with cond:
                    cond.wait(timeout=min(remaining, 0.5))
                env = self.get_envelope(envelope_id)
                if env and env["status"] in {"replied", "failed", "rejected"}:
                    return env
            return self.get_envelope(envelope_id) or env
        finally:
            _release_envelope_condition(self.db_key, envelope_id)



def build_local_hub_identity(server: Any) -> NodeIdentity:
    """Construct the local node's NodeIdentity from env vars and live Relay roster."""
    raw_form = str(getattr(server, "saber_form", None) or os.environ.get("AVALON_SABER_FORM", "knight")).strip().lower()
    try:
        form_id = normalize_form_id(raw_form, default="knight")
    except Fault:
        form_id = "knight"
    node_id = str(getattr(server, "node_id", None) or os.environ.get("AVALON_NODE_ID", "")).strip().lower()
    if not node_id or not NODE_ID_RE.fullmatch(node_id):
        node_id = default_local_node_id(form_id)
    state = getattr(server, "state", None)
    raw_role_title = str(getattr(server, "role_title", None) or os.environ.get("AVALON_ROLE_TITLE", "")).strip()
    raw_visual_preset = str(getattr(server, "visual_preset", None) or os.environ.get("AVALON_VISUAL_PRESET", "")).strip()
    form_meta = resolve_form_metadata(
        form_id,
        role_title=raw_role_title,
        visual_preset=raw_visual_preset,
        state_dir=state,
    )
    display_name = (
        str(getattr(server, "node_name", None) or os.environ.get("AVALON_NODE_NAME", "")).strip()
        or f"{form_meta['name']} · 本机中枢"
    )
    saber_port = getattr(server, "saber_port", None) or int(os.environ.get("AVALON_SABER_PORT", "8779") or 8779)

    local_agents: list[dict[str, Any]] = []
    owner_id = getattr(getattr(server, "store", None), "owner_id", "owner")
    raw_identities: dict[str, Any] = {}
    if hasattr(server, "identities") and isinstance(server.identities, dict):
        srv_lock = getattr(server, "lock", None)
        if srv_lock is not None:
            with srv_lock:
                raw_identities = {k: dict(v) for k, v in server.identities.items() if isinstance(v, dict)}
        else:
            raw_identities = {k: dict(v) for k, v in server.identities.items() if isinstance(v, dict)}
    reg_map: dict[str, dict[str, Any]] = {}
    reg = getattr(server, "member_registry", None)
    if reg is not None:
        try:
            reg_map = reg.by_id(identities_map=raw_identities, local_node_id=node_id)
        except Exception:
            reg_map = {}
    try:
        members = server.members(owner_id)
    except Exception:
        members = []
    seen_local: set[str] = set()
    for m in members:
        if not isinstance(m, dict) or m.get("role") != "agent":
            continue
        aid = str(m.get("id") or "").strip().lower()
        if not aid or aid in seen_local:
            continue
        raw_ident = raw_identities.get(aid) if isinstance(raw_identities.get(aid), dict) else {}
        reg_row = reg_map.get(aid)
        merged = {**raw_ident, **m}
        if _is_polluted_local_agent(aid, merged, local_node_id=node_id, row=reg_row):
            continue
        meta = derive_member_metadata(aid, merged, row=reg_row, local_node_id=node_id)
        if meta["origin_type"] != "local" or meta["host_node_id"] != node_id:
            continue
        seen_local.add(aid)
        is_online = bool(m.get("online", m.get("recent", False)))
        local_agents.append({
            "id": aid,
            "name": str(m.get("display_name") or m.get("name") or aid),
            "adapter": str(m.get("adapter") or raw_ident.get("adapter") or ""),
            "online": is_online,
            "source": "local",
            "origin_type": "local",
            "host_node_id": node_id,
            "connection_mode": meta["connection_mode"],
        })

    rv_url = ""
    if state is not None:
        try:
            from .edge_client import read_edge_config

            rv_url = str(read_edge_config(state).get("rendezvous_url") or "")
        except Exception:
            rv_url = ""

    persona_meta = {
        "display_name": display_name,
        "role_title": form_meta["role_title"],
        "visual_preset": form_meta["visual_preset"],
        "en": form_meta["en"],
        "form_id": form_id,
    }
    ident = NodeIdentity(
        node_id=node_id,
        form_id=form_id,
        display_name=display_name,
        role="hub",
        hostname=socket.gethostname()[:64],
        os_family=default_os_family(),
        saber_a2a_url=f"http://127.0.0.1:{saber_port}",
        local_agents=local_agents,
        last_seen=time.time(),
        status="online",
        paired_actor="",
        updated_at=timestamp(),
        rendezvous_url=rv_url,
        active_transport="local",
        last_probe_at="",
        role_title=form_meta["role_title"],
        visual_preset=form_meta["visual_preset"],
        persona_meta=persona_meta,
        trust_tier=TRUST_TIER_OWNER_SELF,
        allowed_kinds=list(OWNER_SELF_DEFAULT_KINDS),
        revoked_at="",
    )
    if state is not None and e2ee.crypto_available():
        try:
            cache_key = (
                str(Path(state)),
                ident.node_id,
                ident.form_id,
                ident.display_name,
                ident.role_title,
                tuple(str(a.get("id") or "") for a in (local_agents or []) if isinstance(a, dict)),
            )
            cached = getattr(server, "_cached_signed_agent_card", None)
            if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == cache_key and isinstance(cached[1], dict):
                ident.agent_card = dict(cached[1])
                ident.agent_card_verified = True
            else:
                signed_card = build_signed_local_agent_card(ident, state_dir=Path(state))
                ident.agent_card = signed_card
                ident.agent_card_verified = bool(isinstance(signed_card.get("signature"), dict))
                try:
                    setattr(server, "_cached_signed_agent_card", (cache_key, dict(signed_card)))
                except Exception:
                    pass
        except Exception:
            pass
    return ident


def handle_pair_node_request(store: NodeFederationStore, grant: dict[str, Any], method: str, path: str, data: dict[str, Any]) -> dict[str, Any]:
    """Handle paired Spoke `/api/pair/nodes/sync` and `/api/pair/nodes/a2a-reply` requests."""
    if method != "POST":
        raise Fault(405, "联邦节点同步端点仅支持 POST")
    actor = str(grant.get("actor") or "").strip()
    if not actor:
        raise Fault(403, "缺少有效的配对设备身份")

    if path == "/api/pair/nodes/sync":
        node_id = normalize_node_id(data.get("node_id") or actor)
        form_id = normalize_form_id(data.get("form_id"), default="traveler")
        raw_meta = data.get("persona_meta") if isinstance(data.get("persona_meta"), dict) else {}
        role_title = str(data.get("role_title") or raw_meta.get("role_title") or "").strip()
        visual_preset = str(data.get("visual_preset") or raw_meta.get("visual_preset") or "").strip()
        form_meta = resolve_form_metadata(
            form_id,
            display_name=str(data.get("display_name") or ""),
            role_title=role_title,
            visual_preset=visual_preset,
            persona_meta=raw_meta,
            state_dir=store.state_dir,
        )
        node = store.upsert_node(
            node_id=node_id,
            form_id=form_id,
            display_name=data.get("display_name") or f"{form_meta['name']} ({actor})",
            role="spoke",
            hostname=data.get("hostname") or node_id,
            os_family=data.get("os_family") or "windows",
            saber_a2a_url=data.get("saber_a2a_url") or "",
            local_agents=data.get("local_agents") if "local_agents" in data else None,
            paired_actor=actor,
            role_title=role_title,
            visual_preset=visual_preset,
            persona_meta=raw_meta,
            from_pair_sync=True,
        )
        raw_wait = data.get("wait_seconds", 0)
        if raw_wait is None:
            wait_s = 0.0
        else:
            try:
                wait_s = max(0.0, min(_parse_float_strict(raw_wait, field="wait_seconds"), 25.0))
            except ValueError:
                raise Fault(400, "wait_seconds 须为有效数字") from None
        envelopes = store.wait_for_envelopes(node.node_id, wait_seconds=wait_s)
        nodes_summary = [
            {
                "node_id": n.node_id,
                "form_id": n.form_id,
                "display_name": n.display_name,
                "role": n.role,
                "status": n.status,
                "role_title": n.role_title,
                "visual_preset": n.visual_preset or (n.form_id if n.form_id in VALID_FORMS else "knight"),
                "persona_meta": n.persona_meta,
                "local_agent_count": len(n.local_agents),
            }
            for n in store.list_nodes()
        ]
        return {
            "ok": True,
            "node": node.to_dict(),
            "pending_envelopes": envelopes,
            "nodes": nodes_summary,
        }

    if path == "/api/pair/nodes/a2a-reply":
        envelope_id = str(data.get("envelope_id") or "").strip()
        if not envelope_id:
            raise Fault(400, "缺少 envelope_id")
        node_id = normalize_node_id(data.get("node_id") or actor)
        status = str(data.get("status") or "replied").strip()
        reply_payload = data.get("reply")
        if not isinstance(reply_payload, dict):
            reply_payload = {"text": str(reply_payload or "")}
        return store.record_reply(
            envelope_id=envelope_id,
            node_id=node_id,
            paired_actor=actor,
            status=status,
            reply_payload=reply_payload,
            device_public_key=data.get("device_public_key"),
            device_signature=data.get("device_signature"),
            require_signature=True,
            from_pair_sync=True,
        )

    raise Fault(404, "未知的联邦节点同步路由")


def handle_owner_nodes_request(
    server: Any,
    actor: str,
    method: str,
    path: str,
    data: dict[str, Any],
    *,
    local_saber_caller: Any = None,
) -> dict[str, Any]:
    """Handle owner & coordinator Saber `/api/nodes` and `/api/nodes/<id>/command` routes."""
    server.store.check_access(actor)
    is_owner = actor == server.store.owner_id and not server.worker_only
    is_coord = bool(server.identities.get(actor, {}).get("coordinator")) and not server.worker_only
    if not (is_owner or is_coord):
        raise Fault(403, "联邦节点视图仅面向本机机主或统筹指挥官")

    fed_store = getattr(server, "node_federation", None)
    if fed_store is None:
        fed_store = NodeFederationStore(server.state / "central.sqlite", state_dir=server.state)
        server.node_federation = fed_store

    local_node = build_local_hub_identity(server)

    if path == "/api/nodes":
        if method != "GET":
            raise Fault(405, "查询联邦节点列表仅支持 GET")
        spokes = [n for n in fed_store.list_nodes() if n.node_id != local_node.node_id]
        all_nodes = [local_node.to_dict(), *[n.to_dict() for n in spokes]]
        forms_out: list[dict[str, Any]] = list(SABER_FORMS.values())
        seen_forms = set(SABER_FORMS.keys())
        reg = getattr(server, "member_registry", None)
        if reg is not None:
            for m in reg.list_members(include_archived=False, identities_map=getattr(server, "identities", None)):
                fid = str(m.get("form_id") or m.get("id") or "")
                if fid and fid not in seen_forms and m.get("is_custom"):
                    seen_forms.add(fid)
                    forms_out.append({
                        "id": fid,
                        "name": m.get("display_name") or fid,
                        "en": f"Custom ({str(m.get('visual_preset') or 'knight').title()})",
                        "role_summary": m.get("role_title") or "",
                        "persona_focus": m.get("persona_prompt") or "",
                        "visual_preset": m.get("visual_preset") or "knight",
                        "is_custom": True,
                    })
        for n in all_nodes:
            if n["form_id"] not in seen_forms:
                seen_forms.add(n["form_id"])
                forms_out.append({
                    "id": n["form_id"],
                    "name": n.get("form_name") or n["form_id"],
                    "en": n.get("form_en") or "",
                    "role_summary": n.get("role_title") or n.get("form_role") or "",
                    "visual_preset": n.get("visual_preset") or "knight",
                    "is_custom": True,
                })
        return {
            "ok": True,
            "max_nodes": fed_store.effective_max_nodes(),
            "local_node": local_node.to_dict(),
            "nodes": all_nodes,
            "forms": forms_out,
        }

    if path == "/api/nodes/network":
        if method != "GET":
            raise Fault(405, "查询节点网络就绪状态仅支持 GET")
        if (
            server.worker_only
            or actor != server.store.owner_id
            or server.identities.get(actor, {}).get("role") != "user"
        ):
            raise Fault(403, "节点网络就绪状态仅限本机机主查看")
        return probe_network_readiness(server)

    parts = [p for p in path.strip("/").split("/") if p]

    def _require_local_owner() -> None:
        if (
            server.worker_only
            or actor != server.store.owner_id
            or server.identities.get(actor, {}).get("role") != "user"
        ):
            raise Fault(403, "节点信任策略管理与解绑仅限本机机主操作")

    if len(parts) == 3 and parts[:2] == ["api", "nodes"]:
        if method != "DELETE":
            raise Fault(405, "解绑联邦节点仅支持 DELETE")
        _require_local_owner()
        target_node_id = normalize_node_id(parts[2])
        if target_node_id == local_node.node_id:
            raise Fault(400, "不能解绑本机中枢节点")
        existing = fed_store.get_node(target_node_id)
        if existing is None:
            raise Fault(404, f"找不到目标联邦节点：{target_node_id}")
        removed = fed_store.delete_node(target_node_id)
        from .peer_transport import delete_last_good_endpoint, delete_peer_session_locked

        state_dir = Path(server.state)
        session_removed = delete_peer_session_locked(state_dir, target_node_id)
        delete_last_good_endpoint(state_dir, target_node_id)
        transport = getattr(server, "node_transport", None)
        if transport is not None and hasattr(transport, "forget_peer"):
            transport.forget_peer(target_node_id)
        if hasattr(server, "event_bus"):
            server.event_bus.publish(
                "nodes.updated",
                {
                    "action": "node_removed",
                    "node_id": target_node_id,
                    "removed": bool(removed),
                },
                owner_only=True,
            )
        return {
            "ok": True,
            "node_id": target_node_id,
            "removed": bool(removed),
            "session_removed": bool(session_removed),
        }

    if len(parts) == 4 and parts[:2] == ["api", "nodes"] and parts[3] == "trust":
        if method != "PATCH":
            raise Fault(405, "修改节点信任级别仅支持 PATCH")
        _require_local_owner()
        allowed_fields = {"trust_tier", "allowed_kinds"}
        if data.keys() - allowed_fields:
            raise Fault(400, "信任配置请求包含未允许字段")
        if "trust_tier" not in data and "allowed_kinds" not in data:
            raise Fault(400, "请至少提供 trust_tier 或 allowed_kinds")
        target_node_id = normalize_node_id(parts[2])
        if target_node_id == local_node.node_id:
            raise Fault(400, "不能修改本机中枢节点的信任级别")
        req_tier = normalize_trust_tier(data["trust_tier"]) if ("trust_tier" in data and data["trust_tier"] is not None) else None
        req_kinds = data["allowed_kinds"] if ("allowed_kinds" in data and data["allowed_kinds"] is not None) else None
        updated = fed_store.update_node_trust(
            target_node_id,
            trust_tier=req_tier,
            allowed_kinds=req_kinds,
        )
        if updated is None:
            raise Fault(404, f"找不到目标联邦节点：{target_node_id}")
        if hasattr(server, "event_bus"):
            server.event_bus.publish(
                "nodes.updated",
                {
                    "action": "trust_updated",
                    "node_id": updated.node_id,
                    "trust_tier": updated.trust_tier,
                    "allowed_kinds": updated.allowed_kinds,
                },
                owner_only=True,
            )
        return {
            "ok": True,
            "node": updated.to_dict(),
        }

    if len(parts) == 4 and parts[:2] == ["api", "nodes"] and parts[3] == "command":
        if method != "POST":
            raise Fault(405, "跨节点指令仅支持 POST")
        raw_target_seg = str(parts[2] or "").strip().lower()
        if raw_target_seg == "auto":
            req_skills = data.get("required_skills") or data.get("skills") or []
            if isinstance(req_skills, str):
                req_skills = [s.strip() for s in req_skills.split(",") if s.strip()]
            require_verified = bool(data.get("require_verified_card", False))
            candidates = [local_node, *[n for n in fed_store.list_nodes() if n.role != "hub"]]
            chosen = select_best_node_for_skills(
                candidates,
                required_skills=req_skills if isinstance(req_skills, list) else [],
                require_verified_card=require_verified,
                owner_only=True,
                exclude_node_ids=[str(x) for x in (data.get("visited_nodes") or []) if isinstance(x, str)],
            )
            if chosen is None:
                raise Fault(404, "没有匹配技能与签名 AgentCard 要求的可用联邦节点")
            target_node_id = chosen.node_id
        else:
            target_node_id = normalize_node_id(parts[2])
        req_kind = str(data.get("kind") or "").strip().lower()
        if req_kind and req_kind not in {"ping", "saber_command", "a2a_jsonrpc"}:
            raise Fault(400, f"不支持的跨节点指令类型：{req_kind!r}")
        prompt = str(data.get("prompt") or "").strip()
        a2a_payload = data.get("a2a_payload")
        if req_kind == "ping":
            prompt = prompt or "ping"
        elif not prompt and not isinstance(a2a_payload, dict):
            raise Fault(400, "prompt 或 a2a_payload 不能为空")
        scope = str(data.get("scope") or "demo").strip() or "demo"
        raw_wait = data.get("wait_seconds", 20.0)
        if raw_wait is None:
            wait_seconds = 20.0
        else:
            try:
                wait_seconds = max(0.0, min(_parse_float_strict(raw_wait, field="wait_seconds"), MAX_WAIT_SECONDS))
            except ValueError:
                raise Fault(400, "wait_seconds 须为有效数字") from None

        t0 = time.monotonic()

        # Local Hub shortcut: dispatch directly to local Saber sidecar (or instant local ping).
        if target_node_id == local_node.node_id:
            if req_kind == "ping":
                return {
                    "ok": True,
                    "node_id": local_node.node_id,
                    "form_id": local_node.form_id,
                    "routed": "local",
                    "active_transport": "local",
                    "status": "replied",
                    "latency_ms": int(round((time.monotonic() - t0) * 1000)),
                    "verified_signature": True,
                    "reply": {
                        "pong": True,
                        "node_id": local_node.node_id,
                        "form_id": local_node.form_id,
                        "display_name": local_node.display_name,
                        "echo": prompt,
                        "transport": "local",
                        "at": timestamp(),
                    },
                }
            if local_saber_caller is None:
                raise Fault(503, "本机 Saber Sidecar 调用器不可用")
            revoked_fn = getattr(server, "is_saber_revoked", None)
            if callable(revoked_fn) and revoked_fn():
                raise Fault(403, "本机 Saber 授权已撤回，禁止执行指令")
            local_hop = normalize_federation_hop_metadata(
                data,
                from_node_id=local_node.node_id,
                peer_trust_tier=TRUST_TIER_OWNER_SELF,
                increment_hop=False,
            )
            resp = local_saber_caller({
                "prompt": prompt,
                "scope": scope,
                "hop_count": local_hop["hop_count"],
                "visited_nodes": local_hop["visited_nodes"],
                "caller_tier": local_hop["caller_tier"],
                "caller_node_id": local_hop["caller_node_id"],
            })
            return {
                "ok": True,
                "node_id": local_node.node_id,
                "form_id": local_node.form_id,
                "routed": "local",
                "active_transport": "local",
                "status": "replied",
                "latency_ms": int(round((time.monotonic() - t0) * 1000)),
                "verified_signature": True,
                "reply": resp,
            }

        target = fed_store.get_node(target_node_id)
        if target is None:
            raise Fault(404, f"找不到目标 Saber 节点：{target_node_id}")
        if target.revoked_at:
            raise Fault(403, f"目标联邦节点 {target_node_id} 已被吊销，请重新配对")

        if req_kind == "ping":
            kind = "ping"
        elif isinstance(a2a_payload, dict):
            kind = "a2a_jsonrpc"
        else:
            kind = "saber_command"

        # NEW-P0-04: Preserve and validate hop_count, visited_nodes, caller_tier across cross-node delegation!
        raw_visited_in = data.get("visited_nodes")
        if isinstance(raw_visited_in, str):
            pre_visited = [v.strip().lower() for v in raw_visited_in.split(",") if v.strip()]
        elif isinstance(raw_visited_in, (list, tuple, set)):
            pre_visited = [str(v or "").strip().lower() for v in raw_visited_in if str(v or "").strip()]
        else:
            pre_visited = []

        hop_meta = normalize_federation_hop_metadata(
            data,
            from_node_id=local_node.node_id,
            peer_trust_tier=TRUST_TIER_OWNER_SELF,
            increment_hop=False,
        )
        eff_hop = max(1, hop_meta["hop_count"]) if kind != "ping" else hop_meta["hop_count"]
        if kind != "ping":
            if target_node_id in pre_visited:
                raise Fault(
                    400,
                    f"检测到跨机联邦调用环路（federation_cycle_detected）：目标节点 {target_node_id} 已在访问链路 {pre_visited} 中",
                )
            if eff_hop > MAX_FEDERATION_HOPS:
                raise Fault(
                    400,
                    f"跨机委派跳数超过上限（hop_count={eff_hop} > {MAX_FEDERATION_HOPS}，hop_limit_exceeded），已熔断防环",
                )

        if isinstance(a2a_payload, dict):
            payload = dict(a2a_payload)
            a2a_params = dict(payload.get("params")) if isinstance(payload.get("params"), dict) else {}
            a2a_meta = dict(a2a_params.get("metadata")) if isinstance(a2a_params.get("metadata"), dict) else {}
            a2a_meta.setdefault("hop_count", eff_hop)
            a2a_meta.setdefault("visited_nodes", list(hop_meta["visited_nodes"]))
            a2a_meta.setdefault("caller_tier", hop_meta["caller_tier"])
            a2a_meta.setdefault("caller_node_id", local_node.node_id)
            a2a_params["metadata"] = a2a_meta
            payload["params"] = a2a_params
        else:
            payload = {
                "prompt": prompt,
                "scope": scope,
                "from_node": local_node.node_id,
                "from_actor": actor,
                "hop_count": eff_hop,
                "visited_nodes": list(hop_meta["visited_nodes"]),
                "caller_tier": hop_meta["caller_tier"],
                "caller_node_id": local_node.node_id,
            }
        enqueued = fed_store.enqueue_envelope(
            target_node_id=target_node_id,
            sender_actor=actor,
            kind=kind,
            payload=payload,
            target_actor=target.paired_actor,
        )

        # Unified E2EE Data Plane: route over NodeTransport (LAN -> Tailscale -> E2EE Blind Relay) when paired!
        e2ee_sess = e2ee.load_e2ee_session(Path(server.state), target_node_id)
        if e2ee_sess is not None:
            from .peer_transport import NodeTransport

            transport = getattr(server, "node_transport", None)
            if transport is None:
                transport = NodeTransport(server)
                server.node_transport = transport
            cmd_read_timeout = (
                max(2.5, min(wait_seconds, 10.0))
                if kind == "ping"
                else max(5.0, min(wait_seconds + 2.0, 60.0))
            )
            delivery = transport.send_envelope(
                target_node_id,
                {
                    "type": "node_command",
                    "envelope_id": enqueued["envelope_id"],
                    "kind": kind,
                    "from_node": local_node.node_id,
                    "sender_actor": actor,
                    "hop_count": eff_hop,
                    "visited_nodes": list(hop_meta["visited_nodes"]),
                    "caller_tier": hop_meta["caller_tier"],
                    "caller_node_id": local_node.node_id,
                    "payload": payload,
                    "sent_at": timestamp(),
                },
                read_timeout=cmd_read_timeout,
            )
            active_transport = str(delivery.get("active_transport") or target.active_transport or TRANSPORT_E2EE_RELAY)
            if delivery.get("inline_replied"):
                remaining_wait = 0.0
            else:
                remaining_wait = max(0.0, wait_seconds - (time.monotonic() - t0))
            final = fed_store.wait_for_reply(enqueued["envelope_id"], wait_seconds=remaining_wait)
            latency_ms = int(round((time.monotonic() - t0) * 1000))
            receipt = final.get("receipt") if isinstance(final.get("receipt"), dict) else None
            verified_sig = False
            if receipt and receipt.get("device_public_key") and receipt.get("device_signature"):
                expected_pub = (target.peer_ed25519_pub or e2ee_sess.peer_ed25519_pub or "").strip().lower()
                pub_ok = (not expected_pub) or (str(receipt["device_public_key"]).strip().lower() == expected_pub)
                verified_sig = pub_ok and verify_node_reply_signature(
                    receipt["device_public_key"],
                    receipt["device_signature"],
                    final["envelope_id"],
                    target_node_id,
                    final["status"],
                    final.get("reply") if isinstance(final.get("reply"), dict) else {},
                )
            if hasattr(server, "event_bus"):
                server.event_bus.publish(
                    "nodes.updated",
                    {
                        "node_id": target_node_id,
                        "envelope_id": enqueued["envelope_id"],
                        "status": final["status"],
                        "active_transport": active_transport,
                    },
                    owner_only=True,
                )
            final_status = final["status"]
            resp_ok = True
            error_msg = ""
            policy_denied = False
            if kind == "ping" and final_status == "pending":
                final_status = "timeout"
                resp_ok = False
                error_msg = "对端未在时限内响应连通性自检"
            elif final_status in {"failed", "rejected"}:
                resp_ok = False
                if isinstance(final.get("reply"), dict):
                    error_msg = str(final["reply"].get("error") or "")
                    policy_denied = bool(final["reply"].get("policy_denied"))
            out: dict[str, Any] = {
                "ok": resp_ok,
                "node_id": target_node_id,
                "form_id": target.form_id,
                "routed": active_transport,
                "active_transport": active_transport,
                "envelope_id": final["envelope_id"],
                "status": final_status,
                "latency_ms": latency_ms,
                "verified_signature": verified_sig,
                "reply": final.get("reply"),
                "receipt": receipt,
            }
            if policy_denied:
                out["policy_denied"] = True
            if error_msg:
                out["error"] = error_msg
            return out

        # Fail-closed for E2EE-paired peers missing local session: never silently downgrade to plaintext hub-proxy!
        if target.peer_ed25519_pub:
            raise Fault(503, f"目标 E2EE 节点 {target_node_id} 缺少本地加密会话，拒绝降级为明文中转")

        # Legacy SpokeFederationClient Hub-proxy fallback (only for non-E2EE Hub-Spoke nodes).
        final = fed_store.wait_for_reply(enqueued["envelope_id"], wait_seconds=wait_seconds)
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        receipt = final.get("receipt") if isinstance(final.get("receipt"), dict) else None
        verified_sig = bool(
            receipt
            and receipt.get("device_public_key")
            and receipt.get("device_signature")
            and verify_node_reply_signature(
                receipt["device_public_key"],
                receipt["device_signature"],
                final["envelope_id"],
                target_node_id,
                final["status"],
                final.get("reply") if isinstance(final.get("reply"), dict) else {},
            )
        )
        if hasattr(server, "event_bus"):
            server.event_bus.publish(
                "nodes.updated",
                {"node_id": target_node_id, "envelope_id": enqueued["envelope_id"], "status": final["status"]},
                owner_only=True,
            )
        return {
            "ok": True,
            "node_id": target_node_id,
            "form_id": target.form_id,
            "routed": "hub-proxy",
            "active_transport": target.active_transport or "hub-proxy",
            "envelope_id": final["envelope_id"],
            "status": final["status"],
            "latency_ms": latency_ms,
            "verified_signature": verified_sig,
            "reply": final.get("reply"),
            "receipt": receipt,
        }

    raise Fault(404, "找不到该联邦节点接口")


# ---------------------------------------------------------------------------
# Owner-Only Rendezvous 6-Digit / 8-Char E2EE Pairing Endpoints
# ---------------------------------------------------------------------------

def _read_pending_pair_sessions(state_dir: Path) -> dict[str, dict[str, Any]]:
    path = state_dir / PAIR_PENDING_FILE
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_pending_pair_sessions(state_dir: Path, sessions: dict[str, dict[str, Any]]) -> None:
    path = state_dir / PAIR_PENDING_FILE
    if path.is_symlink():
        raise Fault(400, "配对暂存文件不能是符号链接")
    ensure_private_dir(state_dir, parents=True, exist_ok=True)
    # Prune sessions expired over 10 minutes ago.
    now_epoch = time.time()
    pruned: dict[str, dict[str, Any]] = {}
    for code_key, entry in sessions.items():
        if not isinstance(entry, dict):
            continue
        exp_val = entry.get("expires_at")
        try:
            if exp_val and e2ee.parse_expires_at(exp_val) < now_epoch - 600:
                continue
        except e2ee.E2EEError:
            pass
        pruned[code_key] = entry
    raw = (json.dumps(pruned, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=state_dir, prefix=".pair-pending-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        atomic_replace(tmp_name, path)
        ensure_private_file_permissions(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _public_peer_summary(peer: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(peer, dict) or not peer.get("node_id"):
        return None
    out = {
        "node_id": str(peer.get("node_id") or ""),
        "display_name": str(peer.get("display_name") or peer.get("node_id") or ""),
        "form": str(peer.get("form") or peer.get("form_id") or "traveler"),
        "ed25519_pub": str(peer.get("ed25519_pub") or ""),
        "endpoints": peer.get("endpoints") if isinstance(peer.get("endpoints"), list) else [],
    }
    if peer.get("role_title"):
        out["role_title"] = str(peer["role_title"])
    if peer.get("visual_preset"):
        out["visual_preset"] = str(peer["visual_preset"])
    if isinstance(peer.get("persona_meta"), dict) and peer["persona_meta"]:
        out["persona_meta"] = dict(peer["persona_meta"])
    return out


def _verify_peer_offer_and_compute_sas(
    *,
    code: str,
    local_ed25519_pub: str,
    local_x25519_pub: str,
    peer: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    try:
        verified = e2ee.verify_signed_key_offer(
            {
                "node_id": peer.get("node_id"),
                "room_code": code,
                "ed25519_pub": peer.get("ed25519_pub"),
                "x25519_pub": peer.get("x25519_pub"),
                "expires_at": peer.get("offer_expires_at"),
                "signature": peer.get("offer_signature"),
            },
            expected_room_code=code,
        )
    except e2ee.E2EEError as exc:
        raise Fault(403, f"远端节点 X25519 密钥签名校验失败：{exc}") from None
    local_sas = e2ee.compute_sas_fingerprint(
        local_ed25519_pub,
        verified["ed25519_pub"],
        local_x25519_pub,
        verified["x25519_pub"],
    )
    return verified, local_sas


def handle_pair_rendezvous_request(
    server: Any,
    actor: str,
    method: str,
    path: str,
    data: dict[str, Any],
    query: str = "",
) -> dict[str, Any]:
    """Handle owner-only `/api/nodes/pair/{start,join,status,confirm}` routes (direct LAN/Tailscale + hybrid + Rendezvous)."""
    server.store.check_access(actor)
    if (
        server.worker_only
        or actor != server.store.owner_id
        or server.identities.get(actor, {}).get("role") != "user"
    ):
        raise Fault(403, "节点 Rendezvous 配对仅限本机机主操作")

    from .edge_client import (
        RendezvousClient,
        RendezvousHTTPError,
        read_edge_config,
        validate_rendezvous_url,
    )
    from .peer_transport import (
        LAN_DIRECT_TIMEOUT,
        PeerHTTPError,
        TAILSCALE_DIRECT_TIMEOUT,
        classify_peer_ip,
        discover_lan_pairing_peers,
        peer_signed_post,
        save_peer_session_locked,
    )

    state = Path(server.state)
    fed_store = getattr(server, "node_federation", None)
    if fed_store is None:
        fed_store = NodeFederationStore(state / "central.sqlite", state_dir=state)
        server.node_federation = fed_store

    local_node = build_local_hub_identity(server)
    saved_edge_cfg = read_edge_config(state)
    ca_file = getattr(server, "rendezvous_ca_file", None)

    def _allow_loopback() -> bool:
        if getattr(server, "allow_loopback_peers", False):
            return True
        override_eps = getattr(server, "candidate_endpoints_override", None)
        if isinstance(override_eps, list):
            for ep in override_eps:
                if not isinstance(ep, dict):
                    continue
                h = str(ep.get("host") or "").strip()
                if not h and ep.get("url"):
                    h = str(urlsplit(str(ep.get("url") or "")).hostname or "").strip()
                if h in {"127.0.0.1", "::1"}:
                    return True
        return False

    def _parse_optional_rv(raw_val: Any) -> str:
        if raw_val is None or not str(raw_val).strip():
            return ""
        try:
            return validate_rendezvous_url(
                str(raw_val),
                allow_insecure_http=False,
                allow_loopback=True,
            )
        except ValueError as exc:
            raise Fault(400, str(exc)) from None

    def _saved_rv_url() -> str:
        if not saved_edge_cfg.get("enabled"):
            return ""
        if saved_edge_cfg.get("relay_profile") == "direct_only":
            return ""
        return str(saved_edge_cfg.get("rendezvous_url") or saved_edge_cfg.get("relay_url") or "").strip()

    def _local_endpoints() -> list[dict[str, Any]]:
        override = getattr(server, "candidate_endpoints_override", None)
        if isinstance(override, list):
            return list(override)
        peer_srv = getattr(server, "peer_server", None)
        eff_port = peer_srv.server_port if (peer_srv is not None and peer_srv.server_port > 0) else default_peer_port()
        eps = enumerate_candidate_endpoints(port=eff_port, scheme="http")
        if _allow_loopback() and peer_srv is not None and peer_srv.server_port > 0:
            if not any(ep.get("host") == "127.0.0.1" for ep in eps):
                eps.append({
                    "kind": "lan",
                    "host": "127.0.0.1",
                    "port": peer_srv.server_port,
                    "url": f"http://127.0.0.1:{peer_srv.server_port}",
                })
        return eps

    def _peer_server_running():
        peer_srv = getattr(server, "peer_server", None)
        return peer_srv if (peer_srv is not None and getattr(peer_srv, "running", False)) else None

    if path == "/api/nodes/pair/start":
        if method != "POST":
            raise Fault(405, "创建配对码仅支持 POST")
        chosen_trust_tier = normalize_trust_tier(data.get("trust_tier"), default=DEFAULT_TRUST_TIER)
        explicit_rv = _parse_optional_rv(data.get("rendezvous_url"))
        effective_rv = explicit_rv or _saved_rv_url()
        raw_relay_only = data.get("relay_only", False)
        if type(raw_relay_only) is not bool:
            raise Fault(400, "relay_only 须为布尔值")
        relay_only = raw_relay_only
        code_format = str(data.get("code_format") or "6digit").strip().lower()
        if code_format not in e2ee.ROOM_CODE_FORMATS:
            raise Fault(400, "code_format 仅支持 6digit 或 8char")
        try:
            ttl_val = _parse_int_strict(data.get("ttl_seconds", 300), field="ttl_seconds")
        except ValueError:
            raise Fault(400, "ttl_seconds 须为有效整数") from None
        ttl_seconds = max(15, min(ttl_val, 300))

        peer_srv = None if relay_only else _peer_server_running()
        if peer_srv is None and not relay_only and not effective_rv and not getattr(server, "_disable_lan_peer", False):
            ensure_fn = getattr(server, "ensure_peer_server", None)
            if callable(ensure_fn):
                peer_srv = ensure_fn()

        if relay_only and not effective_rv:
            raise Fault(400, "已启用 relay_only 但未配置 Rendezvous 服务器地址")
        if peer_srv is None and not effective_rv:
            raise Fault(400, "本机私网对等端口未启用且未配置 Rendezvous 服务器地址")

        try:
            ed_priv = e2ee.load_or_create_identity_key(state, create=True)
            ed_pub = e2ee.identity_public_hex(ed_priv)
        except e2ee.E2EEError as exc:
            raise Fault(400, str(exc)) from None

        local_eps = _local_endpoints()
        now_ts = time.time()
        expires_epoch = int(now_ts) + ttl_seconds
        expires_at = timestamp(expires_epoch)

        code = ""
        x_priv = None
        offer: dict[str, Any] = {}
        local_room_open = False
        rv_room_open = False
        active_rv = ""
        relay_warning = ""
        can_fallback_direct = (peer_srv is not None) and (not relay_only)
        fallback_warning_msg = "盲中继当前不可达，已自动生成局域网/Tailscale 直连钥匙"

        # Allocate code + signed X25519 offer (retrying up to 3x on RV room collision).
        for attempt in range(3):
            code = e2ee.generate_room_code(code_format)
            x_priv, offer = e2ee.create_signed_key_offer(
                ed_priv,
                node_id=local_node.node_id,
                room_code=code,
                expires_at=expires_epoch,
            )
            if effective_rv:
                rv_create_timeout = 2.0 if can_fallback_direct else 10.0
                try:
                    client = RendezvousClient(
                        rendezvous_url=effective_rv,
                        node_id=local_node.node_id,
                        ed25519_priv=ed_priv,
                        state_dir=state,
                        ca_file=ca_file,
                    )
                    _, rv_res = client.pair_create(
                        code=code,
                        code_format=code_format,
                        ttl_seconds=ttl_seconds,
                        display_name=local_node.display_name,
                        form_id=local_node.form_id,
                        role_title=local_node.role_title,
                        visual_preset=local_node.visual_preset,
                        persona_meta=local_node.persona_meta,
                        endpoints=local_eps,
                        x25519_priv=x_priv,
                        offer_expires_at=expires_epoch,
                        timeout=rv_create_timeout,
                    )
                    code = str(rv_res.get("code") or code)
                    if rv_res.get("expires_at"):
                        expires_at = str(rv_res["expires_at"])
                    if rv_res.get("expires_epoch"):
                        expires_epoch = int(rv_res["expires_epoch"])
                    rv_room_open = True
                    active_rv = effective_rv
                    break
                except RendezvousHTTPError as exc:
                    if exc.status == 409 and attempt < 2:
                        continue
                    if can_fallback_direct and (exc.status >= 500 or not explicit_rv):
                        rv_room_open = False
                        active_rv = ""
                        relay_warning = fallback_warning_msg
                        break
                    raise Fault(exc.status, exc.message) from None
                except e2ee.E2EEError as exc:
                    raise Fault(400, str(exc)) from None
                except (OSError, HTTPException) as exc:
                    if can_fallback_direct:
                        rv_room_open = False
                        active_rv = ""
                        relay_warning = fallback_warning_msg
                        break
                    raise Fault(502, f"无法连接 Rendezvous 服务器：{type(exc).__name__}") from None
            else:
                break

        local_card_sha = ""
        if isinstance(local_node.agent_card, dict) and local_node.agent_card:
            try:
                local_card_sha = hashlib.sha256(canonical_agent_card_bytes(local_node.agent_card)).hexdigest()
            except Exception:
                local_card_sha = ""
        assert x_priv is not None
        if peer_srv is not None:
            peer_srv.rooms.create_room(
                code=code,
                code_format=code_format,
                creator_node_id=local_node.node_id,
                creator_ed25519_pub=ed_pub,
                creator_x25519_pub=offer["x25519_pub"],
                offer_signature=offer["signature"],
                offer_expires_at=expires_epoch,
                expires_epoch=float(expires_epoch),
                display_name=local_node.display_name,
                form_id=local_node.form_id,
                role_title=local_node.role_title,
                visual_preset=local_node.visual_preset,
                persona_meta=local_node.persona_meta,
                endpoints=local_eps,
                agent_card=local_node.agent_card if isinstance(local_node.agent_card, dict) else None,
                now=now_ts,
            )
            local_room_open = True

        mode = "hybrid" if (local_room_open and rv_room_open) else ("direct" if local_room_open else "relay")
        pair_key = encode_pair_key(
            code=code,
            node_id=local_node.node_id,
            display_name=local_node.display_name,
            ed25519_pub=ed_pub,
            eps=local_eps,
            rv=active_rv,
            exp=expires_epoch,
            agent_card_sha256=local_card_sha,
        )
        x_pub = offer["x25519_pub"]
        pending = _read_pending_pair_sessions(state)
        pending[code] = {
            "role": "creator",
            "mode": mode,
            "active_channel": "",
            "code": code,
            "code_format": code_format,
            "pair_key": pair_key,
            "rendezvous_url": active_rv,
            "node_id": local_node.node_id,
            "ed25519_pub": ed_pub,
            "x25519_priv_hex": e2ee.x25519_private_hex(x_priv),
            "x25519_pub": x_pub,
            "expires_at": expires_at,
            "ttl_seconds": ttl_seconds,
            "trust_tier": chosen_trust_tier,
            "peer": None,
            "sas_fingerprint": None,
        }
        _write_pending_pair_sessions(state, pending)
        resp_body: dict[str, Any] = {
            "ok": True,
            "code": code,
            "code_format": code_format,
            "pair_key": pair_key,
            "mode": mode,
            "trust_tier": chosen_trust_tier,
            "expires_at": expires_at,
            "ttl_seconds": ttl_seconds,
            "node_id": local_node.node_id,
            "candidate_endpoints": local_eps,
            "rendezvous_url": active_rv,
            "status": "waiting_peer",
        }
        if relay_warning:
            resp_body["relay_warning"] = relay_warning
        return resp_body

    if path == "/api/nodes/pair/join":
        if method != "POST":
            raise Fault(405, "加入配对仅支持 POST")
        chosen_trust_tier = normalize_trust_tier(data.get("trust_tier"), default=DEFAULT_TRUST_TIER)
        raw_input = str(data.get("input") or data.get("code") or "").strip()
        if not raw_input:
            raise Fault(400, "缺少配对钥匙或配对码")
        explicit_rv = _parse_optional_rv(data.get("rendezvous_url"))
        allow_loopback = _allow_loopback()

        try:
            ed_priv = e2ee.load_or_create_identity_key(state, create=True)
            ed_pub = e2ee.identity_public_hex(ed_priv)
        except e2ee.E2EEError as exc:
            raise Fault(400, str(exc)) from None

        local_eps = _local_endpoints()
        is_pair_key = raw_input.lower().startswith("avalon-pair://")
        expected_peer_node_id: str | None = None
        expected_peer_ed25519_pub: str | None = None
        key_eps: list[dict[str, Any]] = []
        key_rv = ""

        if is_pair_key:
            decoded = decode_pair_key(raw_input, allow_loopback=allow_loopback)
            norm_code = decoded["code"]
            expected_peer_node_id = decoded["node_id"]
            expected_peer_ed25519_pub = decoded["ed25519_pub"]
            key_eps = decoded["eps"]
            key_rv = decoded["rv"]
        else:
            try:
                norm_code = e2ee.normalize_room_code(raw_input)
            except e2ee.E2EEError as exc:
                raise Fault(400, str(exc)) from None
            if not e2ee.is_valid_room_code(norm_code):
                raise Fault(400, "配对码格式无效（须为 6 位数字、8 位安全字符或 avalon-pair:// 完整钥匙）")

        offer_exp = int(time.time()) + 300
        x_priv, offer = e2ee.create_signed_key_offer(
            ed_priv,
            node_id=local_node.node_id,
            room_code=norm_code,
            expires_at=offer_exp,
        )
        join_body: dict[str, Any] = {
            "code": norm_code,
            "display_name": local_node.display_name,
            "form": local_node.form_id,
            "endpoints": local_eps,
            "offer": offer,
        }
        if local_node.role_title:
            join_body["role_title"] = local_node.role_title
        if local_node.visual_preset:
            join_body["visual_preset"] = local_node.visual_preset
        if isinstance(local_node.persona_meta, dict) and local_node.persona_meta:
            join_body["persona_meta"] = local_node.persona_meta
        if isinstance(local_node.agent_card, dict) and local_node.agent_card:
            join_body["agent_card"] = local_node.agent_card

        join_res: dict[str, Any] | None = None
        transport_used = ""
        direct_peer_url = ""
        eff_rv_used = ""
        peer_rejection: tuple[int, str] | None = None

        def _try_direct_candidates(candidates: list[dict[str, Any]]) -> bool:
            nonlocal join_res, transport_used, direct_peer_url, peer_rejection
            from .peer_transport import LAN_FAST_CONNECT_TIMEOUT, sort_peer_endpoints

            local_lan_ips = [item["ip"] for item in enumerate_local_ipv4_addresses() if item.get("kind") == "lan"]
            lan_list = sort_peer_endpoints(
                [ep for ep in candidates if ep.get("kind") == "lan"],
                local_lan_ips=local_lan_ips,
                allow_loopback=allow_loopback,
            )
            ts_list = [ep for ep in candidates if ep.get("kind") == "tailscale"]
            for tier_eps, tier_name, timeout_s in (
                (lan_list, TRANSPORT_LAN_DIRECT, LAN_DIRECT_TIMEOUT),
                (ts_list, TRANSPORT_TAILSCALE_DIRECT, TAILSCALE_DIRECT_TIMEOUT),
            ):
                fast_conn = (
                    min(timeout_s, LAN_FAST_CONNECT_TIMEOUT)
                    if (tier_name == TRANSPORT_LAN_DIRECT and len(tier_eps) > 1)
                    else timeout_s
                )
                for ep in tier_eps:
                    ep_url = str(ep.get("url") or "").strip()
                    if not ep_url:
                        continue
                    try:
                        resp = peer_signed_post(
                            ep_url,
                            "/peer/pair/join",
                            join_body,
                            node_id=local_node.node_id,
                            ed25519_priv=ed_priv,
                            connect_timeout=fast_conn,
                            read_timeout=max(2.5, timeout_s),
                            allow_loopback=allow_loopback,
                            ca_file=ca_file,
                        )
                    except PeerHTTPError as exc:
                        if exc.status in {409, 410, 429, 400, 403}:
                            peer_rejection = (exc.status, exc.message)
                            if is_pair_key and exc.status in {409, 410, 429}:
                                return False
                        continue
                    except Exception:
                        continue
                    peer_obj = resp.get("peer") or resp.get("creator")
                    if not isinstance(peer_obj, dict):
                        continue
                    if expected_peer_node_id and str(peer_obj.get("node_id") or "").strip().lower() != expected_peer_node_id:
                        raise Fault(403, "直连对端节点标识与配对钥匙不一致，已中止配对")
                    if expected_peer_ed25519_pub and str(peer_obj.get("ed25519_pub") or "").strip().lower() != expected_peer_ed25519_pub:
                        raise Fault(403, "直连对端 Ed25519 公钥与配对钥匙不一致（疑似中间人攻击），已中止配对")
                    _, local_sas = _verify_peer_offer_and_compute_sas(
                        code=norm_code,
                        local_ed25519_pub=ed_pub,
                        local_x25519_pub=offer["x25519_pub"],
                        peer=peer_obj,
                    )
                    resp["sas_fingerprint"] = local_sas
                    join_res = resp
                    transport_used = tier_name
                    direct_peer_url = ep_url
                    return True
            return False

        if is_pair_key:
            _try_direct_candidates(key_eps)
        else:
            # Short code: try UDP LAN discovery first when discovery is active or explicitly configured.
            udp_svc = getattr(server, "lan_discovery", None)
            disc_port_override = getattr(server, "lan_discovery_port_override", None)
            if (udp_svc is not None and getattr(udp_svc, "running", False)) or disc_port_override:
                disc_port = int(disc_port_override) if disc_port_override else int(getattr(udp_svc, "bound_port", 8769) or 8769)
                lan_ips = [item["ip"] for item in enumerate_local_ipv4_addresses() if item.get("kind") == "lan"]
                discovered = discover_lan_pairing_peers(
                    local_node_id=local_node.node_id,
                    local_lan_ips=lan_ips,
                    discovery_port=disc_port,
                    timeout=1.2,
                    include_loopback=allow_loopback,
                    only_pair_open=True,
                )
                if discovered:
                    _try_direct_candidates(discovered)

        # Fallback to Rendezvous blind relay if direct LAN/Tailscale did not connect.
        if join_res is None:
            from .edge_client import EDGE_CONFIG_FILE

            has_explicit_direct_only = (
                (state / EDGE_CONFIG_FILE).is_file()
                and saved_edge_cfg.get("relay_profile") == "direct_only"
            )
            if has_explicit_direct_only and not explicit_rv:
                if key_rv:
                    raise Fault(403, "当前已启用仅直连模式（direct_only），拒绝自动回退至配对钥匙中的外网盲中继")
                eff_rv = ""
            else:
                eff_rv = explicit_rv or key_rv or _saved_rv_url()
            if eff_rv:
                try:
                    client = RendezvousClient(
                        rendezvous_url=eff_rv,
                        node_id=local_node.node_id,
                        ed25519_priv=ed_priv,
                        state_dir=state,
                        ca_file=ca_file,
                    )
                    x_priv, rv_join_res = client.pair_join(
                        code=norm_code,
                        display_name=local_node.display_name,
                        form_id=local_node.form_id,
                        role_title=local_node.role_title,
                        visual_preset=local_node.visual_preset,
                        persona_meta=local_node.persona_meta,
                        endpoints=local_eps,
                    )
                except RendezvousHTTPError as exc:
                    raise Fault(exc.status, exc.message) from None
                except e2ee.SignatureError as exc:
                    raise Fault(403, f"远端节点 X25519 密钥验签失败：{exc}") from None
                except e2ee.E2EEError as exc:
                    raise Fault(400, str(exc)) from None
                except OSError as exc:
                    raise Fault(502, f"无法连接 Rendezvous 服务器：{type(exc).__name__}") from None

                peer_obj = rv_join_res.get("peer") or rv_join_res.get("creator") or {}
                if expected_peer_node_id and str(peer_obj.get("node_id") or "").strip().lower() != expected_peer_node_id:
                    raise Fault(403, "中继返回的对端节点标识与配对钥匙不一致，已中止配对")
                if expected_peer_ed25519_pub and str(peer_obj.get("ed25519_pub") or "").strip().lower() != expected_peer_ed25519_pub:
                    raise Fault(403, "中继返回的对端 Ed25519 公钥与配对钥匙不一致，已中止配对")
                join_res = rv_join_res
                transport_used = TRANSPORT_E2EE_RELAY
                eff_rv_used = eff_rv
            elif peer_rejection is not None:
                raise Fault(peer_rejection[0], peer_rejection[1])
            elif is_pair_key:
                raise Fault(502, "无法直连配对钥匙中的局域网/Tailscale 地址，且未配置可用的跨外网中继服务器")
            else:
                raise Fault(404, "局域网内未发现该配对码对应的待配对设备；跨网段请粘贴完整配对钥匙或配置盲中继")

        assert join_res is not None
        peer_full = join_res.get("peer") or join_res.get("creator") or {}
        x_pub = x_priv.public_key().public_bytes(
            e2ee.serialization.Encoding.Raw,
            e2ee.serialization.PublicFormat.Raw,
        ).hex()
        sas = str(join_res.get("sas_fingerprint") or "")
        join_mode = "direct" if direct_peer_url else "relay"
        pending = _read_pending_pair_sessions(state)
        pending[norm_code] = {
            "role": "joiner",
            "mode": join_mode,
            "active_channel": join_mode,
            "direct_peer_url": direct_peer_url,
            "transport_used": transport_used,
            "code": norm_code,
            "rendezvous_url": eff_rv_used,
            "node_id": local_node.node_id,
            "ed25519_pub": ed_pub,
            "x25519_priv_hex": e2ee.x25519_private_hex(x_priv),
            "x25519_pub": x_pub,
            "expires_at": join_res.get("expires_at"),
            "trust_tier": chosen_trust_tier,
            "peer": peer_full,
            "sas_fingerprint": sas,
        }
        _write_pending_pair_sessions(state, pending)
        return {
            "ok": True,
            "code": norm_code,
            "status": "peer_joined",
            "trust_tier": chosen_trust_tier,
            "transport_used": transport_used,
            "sas_fingerprint": sas,
            "peer": _public_peer_summary(peer_full),
            "rendezvous_url": eff_rv_used,
        }

    if path == "/api/nodes/pair/status":
        if method != "GET":
            raise Fault(405, "查询配对状态仅支持 GET")
        params = parse_qs(query, keep_blank_values=False)
        raw_code = (params.get("code") or [""])[0].strip()
        if not raw_code:
            raise Fault(400, "缺少配对码参数 code")
        try:
            norm_code = e2ee.normalize_room_code(raw_code)
        except e2ee.E2EEError as exc:
            raise Fault(400, str(exc)) from None
        pending = _read_pending_pair_sessions(state)
        session_entry = pending.get(norm_code)
        explicit_rv = _parse_optional_rv((params.get("rendezvous_url") or [None])[0])
        if session_entry is not None:
            rv_url = explicit_rv or str(session_entry.get("rendezvous_url") or "")
        else:
            rv_url = explicit_rv or _saved_rv_url()
        direct_peer_url = str((session_entry or {}).get("direct_peer_url") or "").strip()
        role = str((session_entry or {}).get("role") or "")
        ed_priv = e2ee.load_or_create_identity_key(state, create=True)
        ed_pub = e2ee.identity_public_hex(ed_priv)

        res: dict[str, Any] | None = None
        if role == "joiner" and direct_peer_url:
            try:
                res = peer_signed_post(
                    direct_peer_url,
                    "/peer/pair/status",
                    {"code": norm_code, "confirm": False},
                    node_id=local_node.node_id,
                    ed25519_priv=ed_priv,
                    timeout=5.0,
                    allow_loopback=_allow_loopback(),
                    ca_file=ca_file,
                )
            except PeerHTTPError as exc:
                raise Fault(exc.status, exc.message) from None
            except OSError as exc:
                raise Fault(502, f"无法连接直连对端查询配对状态：{type(exc).__name__}") from None
        else:
            peer_srv = _peer_server_running()
            local_st = peer_srv.rooms.get_creator_room_status(norm_code) if peer_srv is not None else None
            if local_st is not None and local_st.get("peer"):
                res = local_st
                if session_entry is not None:
                    session_entry["active_channel"] = "direct"
            elif rv_url:
                try:
                    client = RendezvousClient(
                        rendezvous_url=rv_url,
                        node_id=local_node.node_id,
                        ed25519_priv=ed_priv,
                        state_dir=state,
                        ca_file=ca_file,
                    )
                    rv_st = client.pair_status(norm_code, timeout=2.0 if local_st is not None else 10.0)
                    if rv_st.get("peer") or local_st is None:
                        res = rv_st
                        if session_entry is not None and rv_st.get("peer"):
                            session_entry["active_channel"] = "relay"
                    else:
                        res = local_st
                except RendezvousHTTPError as exc:
                    if local_st is not None:
                        res = local_st
                    else:
                        raise Fault(exc.status, exc.message) from None
                except (OSError, HTTPException) as exc:
                    if local_st is not None:
                        res = local_st
                    else:
                        raise Fault(502, f"无法连接 Rendezvous 服务器：{type(exc).__name__}") from None
            elif local_st is not None:
                res = local_st
            else:
                raise Fault(404, "找不到该配对码对应的活跃配对房间")

        assert res is not None
        peer_full = res.get("peer")
        sas = res.get("sas_fingerprint")
        if isinstance(peer_full, dict) and peer_full.get("x25519_pub") and session_entry:
            _, local_sas = _verify_peer_offer_and_compute_sas(
                code=norm_code,
                local_ed25519_pub=ed_pub,
                local_x25519_pub=str(session_entry["x25519_pub"]),
                peer=peer_full,
            )
            sas = local_sas
            session_entry["peer"] = peer_full
            session_entry["sas_fingerprint"] = local_sas
            pending[norm_code] = session_entry
            _write_pending_pair_sessions(state, pending)

        pub_peer = _public_peer_summary(peer_full)
        existing_transport = ""
        if pub_peer and pub_peer.get("node_id"):
            saved_node = fed_store.get_node(pub_peer["node_id"])
            if saved_node is not None:
                existing_transport = saved_node.active_transport
        if not existing_transport and session_entry:
            existing_transport = str(session_entry.get("transport_used") or "")

        return {
            "ok": True,
            "code": norm_code,
            "status": res.get("status"),
            "trust_tier": normalize_trust_tier((session_entry or {}).get("trust_tier"), default=DEFAULT_TRUST_TIER),
            "sas_fingerprint": sas,
            "creator_confirmed": bool(res.get("creator_confirmed")),
            "joiner_confirmed": bool(res.get("joiner_confirmed")),
            "peer": pub_peer,
            "active_transport": existing_transport,
            "expires_at": res.get("expires_at"),
        }

    if path == "/api/nodes/pair/confirm":
        if method != "POST":
            raise Fault(405, "确认配对仅支持 POST")
        raw_code = str(data.get("code") or "").strip()
        if not raw_code:
            raise Fault(400, "缺少配对码 code")
        try:
            norm_code = e2ee.normalize_room_code(raw_code)
        except e2ee.E2EEError as exc:
            raise Fault(400, str(exc)) from None
        pending = _read_pending_pair_sessions(state)
        session_entry = pending.get(norm_code)
        if not isinstance(session_entry, dict) or not session_entry.get("x25519_priv_hex"):
            raise Fault(404, "本机找不到该配对码对应的临时 X25519 会话，请重新发起配对")
        pending_tier = normalize_trust_tier(session_entry.get("trust_tier"), default=DEFAULT_TRUST_TIER)
        chosen_trust_tier = (
            normalize_trust_tier(data.get("trust_tier"), default=pending_tier)
            if "trust_tier" in data and data.get("trust_tier") is not None and str(data.get("trust_tier")).strip() != ""
            else pending_tier
        )
        chosen_allowed_kinds = (
            normalize_allowed_kinds(data.get("allowed_kinds"), trust_tier=chosen_trust_tier)
            if "allowed_kinds" in data and data.get("allowed_kinds") is not None
            else default_allowed_kinds_for_tier(chosen_trust_tier)
        )
        explicit_rv = _parse_optional_rv(data.get("rendezvous_url"))
        rv_url = explicit_rv or str(session_entry.get("rendezvous_url") or "") or _saved_rv_url()
        direct_peer_url = str(session_entry.get("direct_peer_url") or "").strip()
        role = str(session_entry.get("role") or "")
        expected_sas = str(data.get("sas_fingerprint") or "").strip() or None
        allow_loopback = _allow_loopback()

        ed_priv = e2ee.load_or_create_identity_key(state, create=True)
        ed_pub = e2ee.identity_public_hex(ed_priv)

        res: dict[str, Any]
        channel = "relay"
        rv_client: RendezvousClient | None = None

        if role == "joiner" and direct_peer_url:
            channel = "direct"
            try:
                res = peer_signed_post(
                    direct_peer_url,
                    "/peer/pair/status",
                    {
                        "code": norm_code,
                        "confirm": True,
                        **({"sas_fingerprint": expected_sas} if expected_sas else {}),
                    },
                    node_id=local_node.node_id,
                    ed25519_priv=ed_priv,
                    timeout=8.0,
                    allow_loopback=allow_loopback,
                    ca_file=ca_file,
                )
            except PeerHTTPError as exc:
                raise Fault(exc.status, exc.message) from None
            except OSError as exc:
                raise Fault(502, f"无法连接直连对端完成确认：{type(exc).__name__}") from None
        else:
            peer_srv = _peer_server_running()
            local_st = peer_srv.rooms.get_creator_room_status(norm_code) if peer_srv is not None else None
            if peer_srv is not None and local_st is not None and local_st.get("peer"):
                channel = "direct"
                st_code, res = peer_srv.rooms.confirm_as_creator(norm_code, sas_fingerprint=expected_sas)
                if st_code != 200:
                    raise Fault(st_code, str(res.get("error") or "确认配对失败"))
            elif rv_url:
                channel = "relay"
                try:
                    rv_client = RendezvousClient(
                        rendezvous_url=rv_url,
                        node_id=local_node.node_id,
                        ed25519_priv=ed_priv,
                        state_dir=state,
                        ca_file=ca_file,
                    )
                    res = rv_client.pair_confirm(norm_code, sas_fingerprint=expected_sas)
                except RendezvousHTTPError as exc:
                    raise Fault(exc.status, exc.message) from None
                except OSError as exc:
                    raise Fault(502, f"无法连接 Rendezvous 服务器：{type(exc).__name__}") from None
            else:
                raise Fault(409, "对方尚未加入配对房间，无法完成确认")

        peer_full = res.get("peer") or session_entry.get("peer")
        if not isinstance(peer_full, dict) or not peer_full.get("x25519_pub"):
            raise Fault(409, "对方尚未加入配对房间，无法完成确认")

        verified_peer, local_sas = _verify_peer_offer_and_compute_sas(
            code=norm_code,
            local_ed25519_pub=ed_pub,
            local_x25519_pub=str(session_entry["x25519_pub"]),
            peer=peer_full,
        )
        if expected_sas and expected_sas != local_sas:
            raise Fault(409, "SAS 指纹与本地校验结果不一致，已中止配对")

        x_priv = e2ee.x25519_from_private_hex(str(session_entry["x25519_priv_hex"]))
        try:
            tx_key, rx_key = e2ee.derive_directional_keys(
                x_priv,
                verified_peer["x25519_pub"],
                my_ed25519_pub_hex=ed_pub,
                peer_ed25519_pub_hex=verified_peer["ed25519_pub"],
                room_code=norm_code,
            )
        except e2ee.E2EEError as exc:
            raise Fault(400, f"会话密钥派生失败：{exc}") from None

        e2ee_sess = e2ee.E2EESession(
            local_node_id=local_node.node_id,
            peer_node_id=verified_peer["node_id"],
            local_ed25519_pub=ed_pub,
            peer_ed25519_pub=verified_peer["ed25519_pub"],
            tx_key=tx_key,
            rx_key=rx_key,
            sas_fingerprint=local_sas,
            room_code=norm_code,
        )
        save_peer_session_locked(state, e2ee_sess)

        # Merge known working direct endpoint ahead of peer advertised endpoints.
        peer_eps: list[dict[str, Any]] = []
        if direct_peer_url:
            dp = urlsplit(direct_peer_url)
            if dp.hostname:
                dp_kind = classify_peer_ip(dp.hostname, allow_loopback=allow_loopback) or "lan"
                peer_eps.append({
                    "kind": dp_kind,
                    "host": dp.hostname,
                    "port": dp.port or (443 if dp.scheme == "https" else 80),
                    "url": direct_peer_url,
                })
        raw_peer_eps = peer_full.get("endpoints") if isinstance(peer_full.get("endpoints"), list) else []
        for ep in raw_peer_eps:
            if isinstance(ep, dict) and ep.get("url") != direct_peer_url:
                peer_eps.append(ep)

        probe_choice = select_best_transport(
            peer_eps,
            rendezvous_url=rv_url,
            probe_fn=getattr(server, "_transport_probe_fn", None),
            allow_loopback=allow_loopback,
        )
        active_transport = (
            probe_choice["active_transport"]
            or str(session_entry.get("transport_used") or "")
            or (TRANSPORT_E2EE_RELAY if rv_url else TRANSPORT_LAN_DIRECT)
        )
        probe_at = probe_choice["probed_at"]

        raw_peer_form = str(peer_full.get("form") or peer_full.get("form_id") or "traveler").strip().lower()
        try:
            peer_form = normalize_form_id(raw_peer_form, default="traveler")
        except Fault:
            peer_form = "traveler"
        peer_meta = peer_full.get("persona_meta") if isinstance(peer_full.get("persona_meta"), dict) else None
        peer_card = peer_full.get("agent_card") if isinstance(peer_full.get("agent_card"), dict) else None
        node = fed_store.upsert_node(
            node_id=verified_peer["node_id"],
            form_id=peer_form,
            display_name=str(peer_full.get("display_name") or verified_peer["node_id"]),
            role="spoke",
            hostname=verified_peer["node_id"],
            os_family=str(peer_full.get("os_family") or "unknown"),
            peer_ed25519_pub=verified_peer["ed25519_pub"],
            peer_x25519_pub=verified_peer["x25519_pub"],
            sas_fingerprint=local_sas,
            candidate_endpoints=peer_eps,
            rendezvous_url=rv_url,
            active_transport=active_transport,
            last_probe_at=probe_at,
            role_title=str(peer_full.get("role_title") or ""),
            visual_preset=str(peer_full.get("visual_preset") or ""),
            persona_meta=peer_meta,
            trust_tier=chosen_trust_tier,
            allowed_kinds=chosen_allowed_kinds,
            agent_card=peer_card,
            clear_revoked=True,
        )

        # Register local endpoints best-effort so peer can refresh our IPs later when RV is active.
        if rv_url:
            try:
                reg_client = rv_client or RendezvousClient(
                    rendezvous_url=rv_url,
                    node_id=local_node.node_id,
                    ed25519_priv=ed_priv,
                    state_dir=state,
                    ca_file=ca_file,
                )
                reg_client.register(
                    display_name=local_node.display_name,
                    form_id=local_node.form_id,
                    role_title=local_node.role_title,
                    visual_preset=local_node.visual_preset,
                    persona_meta=local_node.persona_meta,
                    endpoints=_local_endpoints(),
                    timeout=3.0,
                )
            except Exception:
                pass

        # Clean up ephemeral private X25519 key once confirmed locally.
        pending.pop(norm_code, None)
        _write_pending_pair_sessions(state, pending)

        # Trigger immediate first E2EE heartbeat & wake heartbeat loop when peer runtime or direct pairing is active.
        transport_obj = getattr(server, "node_transport", None)
        if transport_obj is not None and (channel == "direct" or getattr(server, "_peer_runtime_enabled", False)):
            def _initial_heartbeat() -> None:
                try:
                    transport_obj.send_heartbeat(node.node_id)
                except Exception:
                    pass
                transport_obj.trigger_heartbeat_now()

            threading.Thread(target=_initial_heartbeat, name=f"avalon-hb-init-{node.node_id[:12]}", daemon=True).start()

        if hasattr(server, "event_bus"):
            server.event_bus.publish(
                "nodes.updated",
                {
                    "action": "pair_confirmed",
                    "node_id": node.node_id,
                    "trust_tier": node.trust_tier,
                    "sas_fingerprint": local_sas,
                    "active_transport": active_transport,
                },
                owner_only=True,
            )

        return {
            "ok": True,
            "code": norm_code,
            "status": res.get("status") or "confirmed",
            "sas_fingerprint": local_sas,
            "creator_confirmed": bool(res.get("creator_confirmed")),
            "joiner_confirmed": bool(res.get("joiner_confirmed")),
            "peer": _public_peer_summary(peer_full),
            "node": node.to_dict(),
            "active_transport": active_transport,
        }

    raise Fault(404, "找不到该节点配对接口")


# ---------------------------------------------------------------------------
# Spoke Outbound Federation Client (`python -m desk.node_federation run-spoke`)
# ---------------------------------------------------------------------------

class SpokeFederationClient:
    """Zero-inbound-port outbound federation daemon connecting a Spoke node to the Hub."""

    def __init__(
        self,
        *,
        hub_url: str,
        node_id: str,
        form_id: str = "traveler",
        display_name: str = "",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        ca_file: str | Path | None = None,
        token: str | None = None,
        token_file: str | Path | None = None,
        device_home: str | Path | None = None,
        state_dir: str | Path = Path(".relay"),
        local_relay_url: str = "http://127.0.0.1:8765",
        local_saber_url: str = "http://127.0.0.1:8779",
        poll_interval: float = 20.0,
    ) -> None:
        self.hub_url = str(hub_url).rstrip("/")
        self.node_id = normalize_node_id(node_id)
        self.form_id = normalize_form_id(form_id, default="traveler")
        self.state_dir = Path(state_dir)
        raw_meta = _sanitize_persona_meta(persona_meta)
        form_meta = resolve_form_metadata(
            self.form_id,
            display_name=display_name,
            role_title=role_title,
            visual_preset=visual_preset,
            persona_meta=raw_meta,
            state_dir=self.state_dir,
        )
        self.display_name = display_name or f"{form_meta['name']} ({socket.gethostname()})"
        self.role_title = str(role_title or form_meta["role_title"]).strip()
        self.visual_preset = str(visual_preset or form_meta["visual_preset"]).strip()
        self.persona_meta = raw_meta or {
            "display_name": self.display_name,
            "role_title": self.role_title,
            "visual_preset": self.visual_preset,
            "form_id": self.form_id,
        }
        self.ca_file = Path(ca_file) if ca_file else None
        self._explicit_token = token
        self.token_file = Path(token_file) if token_file else None
        self.device_home = Path(device_home) if device_home else None
        self.local_relay_url = str(local_relay_url).rstrip("/")
        self.local_saber_url = str(local_saber_url).rstrip("/")
        self.poll_interval = max(1.0, float(poll_interval))
        self._opener = self._build_hub_opener()
        self._local_opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), NoRedirect())

    def _build_hub_opener(self):
        handlers: list[Any] = [urlrequest.ProxyHandler({}), NoRedirect()]
        if self.ca_file is not None and self.ca_file.is_file():
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_verify_locations(cafile=str(self.ca_file))
            handlers.append(urlrequest.HTTPSHandler(context=ctx))
        return urlrequest.build_opener(*handlers)

    def _read_hub_token(self) -> str:
        if self._explicit_token:
            return self._explicit_token.strip()
        if self.token_file and self.token_file.is_file():
            return self.token_file.read_text(encoding="utf-8").strip()
        if self.device_home and (self.device_home / "worker.token").is_file():
            return (self.device_home / "worker.token").read_text(encoding="utf-8").strip()
        return ""

    def _atomic_write_text(self, path: Path, text: str) -> None:
        ensure_private_dir(path.parent, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tok-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            ensure_private_file_permissions(tmp_name, 0o600)
            atomic_replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _renew_device_token(self) -> bool:
        if not self.device_home or not (self.device_home / "device.json").is_file():
            return False
        try:
            saved = json.loads((self.device_home / "device.json").read_text(encoding="utf-8-sig"))
            device = str(saved.get("device") or "").strip()
            if not device:
                return False
            new_access = secrets.token_urlsafe(32)
            body: dict[str, Any] = {"device": device, "access": new_access}
            expected_actor = str(saved.get("actor") or "").strip()
            if expected_actor:
                body["expected_actor"] = expected_actor
            req = urlrequest.Request(
                f"{self.hub_url}/api/pair/renew",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            with self._opener.open(req, timeout=15) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            if expected_actor and result.get("actor") and result["actor"] != expected_actor:
                return False
            self._atomic_write_text(self.device_home / "worker.token", new_access + "\n")
            if self.token_file is not None and self.token_file != (self.device_home / "worker.token"):
                self._atomic_write_text(self.token_file, new_access + "\n")
            if self._explicit_token is not None:
                self._explicit_token = new_access
            return True
        except Exception:
            return False

    def _hub_post(self, path: str, payload: dict[str, Any], *, timeout: float = 35.0) -> dict[str, Any]:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        for attempt in range(2):
            token = self._read_hub_token()
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urlrequest.Request(f"{self.hub_url}{path}", data=raw, headers=headers, method="POST")
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urlerror.HTTPError as exc:
                exc.close()
                if exc.code == 401 and attempt == 0 and self._renew_device_token():
                    continue
                raise
        raise RuntimeError("Hub 请求鉴权失败")

    def _collect_local_agents(self) -> list[dict[str, Any]]:
        return collect_purified_local_agents_from_state(self.state_dir, self.node_id)

    def _execute_local_saber(self, envelope: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        kind = str(envelope.get("kind") or "saber_command").strip().lower()
        payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else {}
        if kind == "ping":
            return "replied", {
                "pong": True,
                "node_id": self.node_id,
                "form_id": self.form_id,
                "display_name": self.display_name,
                "echo": str(payload.get("prompt") or "ping")[:120],
                "at": timestamp(),
            }
        if kind not in {"saber_command", "a2a_jsonrpc"}:
            return "rejected", {
                "error": f"Spoke 拒绝未授权的指令类型：{kind!r}",
                "policy_denied": True,
            }
        hop_meta = normalize_federation_hop_metadata(
            payload,
            from_node_id=str(payload.get("from_node") or envelope.get("sender_actor") or ""),
            peer_trust_tier=str(payload.get("caller_tier") or TRUST_TIER_OWNER_SELF),
            increment_hop=False,
        )
        eff_hop = max(1, hop_meta["hop_count"])
        if self.node_id.strip().lower() in hop_meta["visited_nodes"]:
            return "rejected", {
                "error": "检测到跨机联邦调用环路（federation_cycle_detected），已熔断",
                "error_code": "federation_cycle_detected",
                "policy_denied": True,
            }
        if eff_hop > MAX_FEDERATION_HOPS:
            return "rejected", {
                "error": f"跨机委派跳数超限（{eff_hop} > {MAX_FEDERATION_HOPS}），已熔断",
                "error_code": "hop_limit_exceeded",
                "policy_denied": True,
            }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Avalon-Trust-Tier": hop_meta["caller_tier"],
            "X-Avalon-Hop-Count": str(eff_hop),
            "X-Avalon-Visited-Nodes": ",".join(hop_meta["visited_nodes"]),
        }
        if hop_meta["caller_node_id"]:
            headers["X-Avalon-Caller-Node"] = hop_meta["caller_node_id"]
        tok = read_local_saber_token(self.state_dir)
        if tok:
            headers["Authorization"] = f"Bearer {tok}"

        target_url = f"{self.local_saber_url}/" if kind == "a2a_jsonrpc" else f"{self.local_saber_url}/command"
        req = urlrequest.Request(
            target_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._local_opener.open(req, timeout=90.0) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            return "replied", body if isinstance(body, dict) else {"result": body}
        except urlerror.HTTPError as exc:
            err_raw = exc.read().decode("utf-8", errors="replace")
            exc.close()
            return "failed", {"error": f"Local Saber HTTP {exc.code}", "detail": err_raw[:400]}
        except Exception as exc:
            return "failed", {"error": f"Local Saber unreachable: {type(exc).__name__}"}

    def sync_once(self, *, wait_seconds: float = 0.0) -> dict[str, Any]:
        sync_payload = {
            "node_id": self.node_id,
            "form_id": self.form_id,
            "display_name": self.display_name,
            "role_title": self.role_title,
            "visual_preset": self.visual_preset,
            "persona_meta": self.persona_meta,
            "hostname": socket.gethostname()[:64],
            "os_family": default_os_family(),
            "saber_a2a_url": "",
            "local_agents": self._collect_local_agents(),
            "wait_seconds": wait_seconds,
        }
        res = self._hub_post("/api/pair/nodes/sync", sync_payload, timeout=max(20.0, wait_seconds + 15.0))
        replies = []
        for env in res.get("pending_envelopes") or []:
            status, reply_obj = self._execute_local_saber(env)
            sig = sign_node_reply(self.state_dir, env["envelope_id"], self.node_id, status, reply_obj)
            ack = self._hub_post(
                "/api/pair/nodes/a2a-reply",
                {
                    "envelope_id": env["envelope_id"],
                    "node_id": self.node_id,
                    "status": status,
                    "reply": reply_obj,
                    "device_public_key": sig["public_key"],
                    "device_signature": sig["signature"],
                },
                timeout=20.0,
            )
            replies.append(ack)
        return {"sync": res, "replies": replies}

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        stop = stop_event or threading.Event()
        backoff = 2.0
        while not stop.is_set():
            try:
                self.sync_once(wait_seconds=min(self.poll_interval, 15.0))
                backoff = 2.0
            except Exception as exc:
                print(f"[node-federation] sync retry in {backoff:.0f}s ({type(exc).__name__})", flush=True)
                if stop.wait(backoff):
                    break
                backoff = min(30.0, backoff * 1.5)
                continue
            if stop.wait(1.0):
                break


def load_hub_link_config(config_path: str | Path) -> dict[str, Any]:
    path = Path(config_path)
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not data.get("hub_url"):
        raise ValueError("hub-link 配置文件缺少 hub_url")
    return data


def configure_spoke_link(
    *,
    hub_url: str,
    state_dir: str | Path,
    out_config: str | Path,
    form_id: str = "traveler",
    node_id: str = "",
    display_name: str = "",
    role_title: str = "",
    visual_preset: str = "",
    persona_meta: dict[str, Any] | None = None,
    ca_file: str | Path | None = None,
    pair_actor: str = "",
    pair_code: str = "",
    device_home: str | Path | None = None,
    local_relay_url: str = "http://127.0.0.1:8765",
    local_saber_url: str = "http://127.0.0.1:8779",
    poll_interval: float = 20.0,
) -> dict[str, Any]:
    """Configure (and optionally pair) a Spoke's `hub-link.json` atomically without UTF-8 BOM."""
    clean_hub = str(hub_url or "").strip().rstrip("/")
    parsed = urlsplit(clean_hub)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"无效的 Hub URL：{hub_url!r}")
    clean_form = normalize_form_id(form_id, default="traveler")
    clean_node = normalize_node_id(node_id or default_local_node_id(clean_form))
    state = Path(state_dir)
    ensure_private_dir(state, parents=True, exist_ok=True)
    out_path = Path(out_config)
    if out_path.is_symlink():
        raise ValueError("拒绝通过符号链接写入 hub-link.json")

    existing: dict[str, Any] = {}
    if out_path.is_file():
        try:
            loaded = json.loads(out_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}

    clean_meta = _sanitize_persona_meta(persona_meta)
    form_meta = resolve_form_metadata(
        clean_form,
        display_name=str(display_name or ""),
        role_title=str(role_title or ""),
        visual_preset=str(visual_preset or ""),
        persona_meta=clean_meta,
        state_dir=state,
    )
    cfg: dict[str, Any] = dict(existing)
    cfg.update({
        "hub_url": clean_hub,
        "node_id": clean_node,
        "form_id": clean_form,
        "display_name": str(display_name or "").strip() or existing.get("display_name") or f"{form_meta['name']} ({clean_node})",
        "role_title": str(role_title or "").strip() or existing.get("role_title") or form_meta["role_title"],
        "visual_preset": str(visual_preset or "").strip() or existing.get("visual_preset") or form_meta["visual_preset"],
        "persona_meta": clean_meta or existing.get("persona_meta") or {},
        "local_relay_url": str(local_relay_url or "http://127.0.0.1:8765").rstrip("/"),
        "local_saber_url": str(local_saber_url or "http://127.0.0.1:8779").rstrip("/"),
        "poll_interval": max(1.0, float(poll_interval or 20.0)),
    })

    dest_ca: Path | None = None
    if ca_file:
        src_ca = Path(ca_file)
        if not src_ca.is_file():
            raise FileNotFoundError(f"指定的 Hub CA 证书不存在：{src_ca}")
        dest_ca = state / "hub-ca.pem"
        if src_ca.resolve() != dest_ca.resolve():
            shutil.copyfile(src_ca, dest_ca)
        cfg["ca_file"] = str(dest_ca)
    elif cfg.get("ca_file") and Path(str(cfg["ca_file"])).is_file():
        dest_ca = Path(str(cfg["ca_file"]))

    paired = False
    clean_actor = str(pair_actor or "").strip()
    clean_code = str(pair_code or "").strip()
    if clean_actor and clean_code:
        if dest_ca is None or not dest_ca.is_file():
            raise ValueError("使用配对码绑定中枢 Hub 需要提供有效的私网 CA 证书（--ca-file ca.pem）")
        dev_dir = Path(device_home) if device_home else (state / f"hub-device-{clean_actor}")
        from .pair_client import connect as pair_connect, private_directory

        private_directory(dev_dir)
        with private_tempdir(state, prefix=".hub-pkg-") as pkg_dir:
            (pkg_dir / "endpoint.json").write_text(
                json.dumps({"url": clean_hub}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            shutil.copyfile(dest_ca, pkg_dir / "ca.pem")
            pair_connect(pkg_dir, dev_dir, lambda: clean_code, clean_actor)
        cfg["device_home"] = str(dev_dir)
        paired = True

    ensure_private_dir(out_path.parent, parents=True, exist_ok=True)
    raw = (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, prefix=".hub-link-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        atomic_replace(tmp_name, out_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return {"ok": True, "config_path": str(out_path), "paired": paired, "node_id": clean_node, "form_id": clean_form}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    spoke = subs.add_parser("run-spoke", help="启动零入站端口出站联邦守护进程")
    spoke.add_argument("--config", type=Path, default=None, help="hub-link JSON 配置文件路径")
    spoke.add_argument("--state", type=Path, default=Path(".relay"))
    spoke.add_argument("--hub-url", default=None)
    spoke.add_argument("--ca-file", type=Path, default=None)
    spoke.add_argument("--device-home", type=Path, default=None)
    spoke.add_argument("--token-file", type=Path, default=None)
    spoke.add_argument("--node-id", default=None)
    spoke.add_argument("--node-name", default=None)
    spoke.add_argument("--form", default=None)
    spoke.add_argument("--role-title", default="")
    spoke.add_argument("--visual-preset", default="")
    spoke.add_argument("--persona-file", type=Path, default=None)
    spoke.add_argument("--local-relay-url", default="http://127.0.0.1:8765")
    spoke.add_argument("--local-saber-url", default="http://127.0.0.1:8779")
    spoke.add_argument("--poll-interval", type=float, default=20.0)
    spoke.add_argument("--once", action="store_true", help="仅同步一轮后退出")

    pair_cmd = subs.add_parser("pair-spoke", help="安全配对或更新 Spoke 出站联邦配置（无 BOM UTF-8）")
    pair_cmd.add_argument("--hub-url", required=True)
    pair_cmd.add_argument("--state", type=Path, default=Path(".relay"))
    pair_cmd.add_argument("--out-config", type=Path, required=True)
    pair_cmd.add_argument("--form", default="traveler")
    pair_cmd.add_argument("--node-id", default="")
    pair_cmd.add_argument("--node-name", default="")
    pair_cmd.add_argument("--role-title", default="")
    pair_cmd.add_argument("--visual-preset", default="")
    pair_cmd.add_argument("--persona-file", type=Path, default=None)
    pair_cmd.add_argument("--ca-file", type=Path, default=None)
    pair_cmd.add_argument("--pair-actor", default="")
    pair_cmd.add_argument("--device-home", type=Path, default=None)
    pair_cmd.add_argument("--code-stdin", action="store_true", help="从标准输入读取一次性配对码（避免暴露于命令行参数）")
    pair_cmd.add_argument("--local-relay-url", default="http://127.0.0.1:8765")
    pair_cmd.add_argument("--local-saber-url", default="http://127.0.0.1:8779")
    pair_cmd.add_argument("--poll-interval", type=float, default=20.0)

    args = parser.parse_args(argv)
    file_persona: dict[str, Any] | None = None
    if getattr(args, "persona_file", None) and Path(args.persona_file).is_file():
        try:
            loaded_p = json.loads(Path(args.persona_file).read_text(encoding="utf-8-sig"))
            if isinstance(loaded_p, dict):
                file_persona = loaded_p
        except (OSError, ValueError):
            file_persona = None

    if args.cmd == "pair-spoke":
        pair_code = sys.stdin.read().strip() if args.code_stdin else ""
        res = configure_spoke_link(
            hub_url=args.hub_url,
            state_dir=args.state,
            out_config=args.out_config,
            form_id=args.form,
            node_id=args.node_id,
            display_name=args.node_name,
            role_title=args.role_title,
            visual_preset=args.visual_preset,
            persona_meta=file_persona,
            ca_file=args.ca_file,
            pair_actor=args.pair_actor,
            pair_code=pair_code,
            device_home=args.device_home,
            local_relay_url=args.local_relay_url,
            local_saber_url=args.local_saber_url,
            poll_interval=args.poll_interval,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    cfg = load_hub_link_config(args.config) if args.config else {}
    hub_url = args.hub_url or cfg.get("hub_url")
    if not hub_url:
        parser.error("需要通过 --hub-url 或 --config 提供中枢 Hub HTTPS 地址")
    form_id = normalize_form_id(args.form or cfg.get("form_id") or "traveler", default="traveler")
    node_id = args.node_id or cfg.get("node_id") or default_local_node_id(form_id)
    client = SpokeFederationClient(
        hub_url=hub_url,
        node_id=node_id,
        form_id=form_id,
        display_name=args.node_name or cfg.get("display_name") or "",
        role_title=args.role_title or cfg.get("role_title") or "",
        visual_preset=args.visual_preset or cfg.get("visual_preset") or "",
        persona_meta=file_persona or (cfg.get("persona_meta") if isinstance(cfg.get("persona_meta"), dict) else None),
        ca_file=args.ca_file or cfg.get("ca_file"),
        token_file=args.token_file or cfg.get("token_file"),
        device_home=args.device_home or cfg.get("device_home"),
        state_dir=args.state,
        local_relay_url=args.local_relay_url or cfg.get("local_relay_url") or "http://127.0.0.1:8765",
        local_saber_url=args.local_saber_url or cfg.get("local_saber_url") or "http://127.0.0.1:8779",
        poll_interval=args.poll_interval or cfg.get("poll_interval") or 20.0,
    )
    if args.once:
        out = client.sync_once(wait_seconds=0.0)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    client.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
