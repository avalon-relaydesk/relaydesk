"""Unified Ed25519 Signed AgentCard, Federation Reply Signing, and Capability Routing.

Extracted from `desk/node_federation.py` during the Avalon v3.5.0-rc2 modular refactor.
Consolidates flat & nested Saber AgentCard signatures into one canonical verifiable Ed25519 format
while remaining 100% backward-compatible with legacy flat-hex cards.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable

from . import binding_proof, e2ee
from .federation_policy import (
    NodeIdentity,
    TRANSPORT_E2EE_RELAY,
    TRANSPORT_LAN_DIRECT,
    TRANSPORT_TAILSCALE_DIRECT,
    TRUST_TIER_OWNER_SELF,
)
from .fs_compat import ensure_private_dir, ensure_private_file_permissions
from .public_text import PRIVATE_MATERIAL
from .store import Fault, timestamp

_AGENT_CARD_SIG_KEYS = frozenset({"signature", "ed25519_signature", "card_signature", "signature_verified", "verified"})
MAX_AGENT_CARD_BYTES = 16 * 1024
UNIFIED_AGENT_CARD_PROTOCOL = "avalon.agent_card.v1"


def _canonical_reply_bytes(envelope_id: str, node_id: str, status: str, reply_payload: dict[str, Any]) -> bytes:
    canonical = json.dumps(
        {
            "protocol": "avalon.federation.reply.v1",
            "envelope_id": envelope_id,
            "node_id": node_id,
            "status": status,
            "reply_sha256": hashlib.sha256(
                json.dumps(reply_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return canonical.encode("utf-8")


def _load_or_create_reply_signing_key(state_dir: Path, key_name: str):
    """Load or atomically create a raw 64-hex Ed25519 signing key without PyNaCl."""
    if not e2ee.crypto_available():
        return None
    if key_name == binding_proof.RELAY_SIGNING_KEY_NAME and binding_proof.crypto_available():
        return binding_proof.relay_signing_key(state_dir, create=True)
    path = state_dir / key_name
    if path.is_symlink():
        raise Fault(400, "节点签名密钥不能是符号链接")
    if not path.exists():
        ensure_private_dir(state_dir, parents=True, exist_ok=True)
        from .admin import create_once

        new_key = e2ee.Ed25519PrivateKey.generate()
        raw = new_key.private_bytes(
            e2ee.serialization.Encoding.Raw,
            e2ee.serialization.PrivateFormat.Raw,
            e2ee.serialization.NoEncryption(),
        )
        create_once(path, raw.hex())
        ensure_private_file_permissions(path, 0o600)
    try:
        raw_hex = path.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", raw_hex):
            raise Fault(400, f"签名密钥文件 {key_name} 格式无效")
        return e2ee.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw_hex))
    except Fault:
        raise
    except (OSError, ValueError):
        return None


def sign_node_reply(
    state_dir: Path | None,
    envelope_id: str,
    node_id: str,
    status: str,
    reply_payload: dict[str, Any],
    *,
    key_name: str = "node_federation.key",
) -> dict[str, str | None]:
    """Sign a federation reply with an Ed25519 key using pure cryptography (no PyNaCl dependency)."""
    if not e2ee.crypto_available() or state_dir is None:
        return {"public_key": None, "signature": None}
    key = _load_or_create_reply_signing_key(Path(state_dir), key_name)
    if key is None:
        return {"public_key": None, "signature": None}
    msg = _canonical_reply_bytes(envelope_id, node_id, status, reply_payload)
    sig = key.sign(msg).hex()
    pub_hex = key.public_key().public_bytes(
        e2ee.serialization.Encoding.Raw,
        e2ee.serialization.PublicFormat.Raw,
    ).hex()
    return {"public_key": pub_hex, "signature": sig}


def verify_node_reply_signature(
    public_key_hex: str | None,
    signature_hex: str | None,
    envelope_id: str,
    node_id: str,
    status: str,
    reply_payload: dict[str, Any],
) -> bool:
    if not public_key_hex or not signature_hex:
        return False
    if not e2ee.crypto_available():
        return False
    pub_clean = str(public_key_hex).strip().lower()
    sig_clean = str(signature_hex).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", pub_clean) or not re.fullmatch(r"[0-9a-f]{128}", sig_clean):
        return False
    try:
        pub = e2ee.Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_clean))
        pub.verify(bytes.fromhex(sig_clean), _canonical_reply_bytes(envelope_id, node_id, status, reply_payload))
        return True
    except (ValueError, e2ee.InvalidSignature):
        return False


def _strip_agent_card_signature_fields(card: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in card.items():
        if k in _AGENT_CARD_SIG_KEYS:
            continue
        if k == "signing" and isinstance(v, dict):
            sub = {sk: sv for sk, sv in v.items() if sk not in _AGENT_CARD_SIG_KEYS}
            if sub:
                cleaned[k] = sub
            continue
        cleaned[k] = v
    return cleaned


def _extract_agent_card_sig_meta(card: dict[str, Any]) -> tuple[str, str, str, str]:
    """Extract (pub_hex, sig_hex, alg, payload_sha256) from unified nested or legacy flat formats."""
    sig = ""
    pub = ""
    alg = ""
    payload_sha256 = ""

    raw_sig_obj = card.get("signature")
    if isinstance(raw_sig_obj, dict):
        if raw_sig_obj.get("alg") is not None:
            alg = str(raw_sig_obj.get("alg") or "").strip()
        if raw_sig_obj.get("payload_sha256") is not None:
            payload_sha256 = str(raw_sig_obj.get("payload_sha256") or "").strip().lower()
        for k in ("sig", "signature", "ed25519_signature"):
            val = raw_sig_obj.get(k)
            if isinstance(val, str) and val.strip():
                sig = val.strip().lower()
                break
        for k in ("public_key", "ed25519_pub"):
            val = raw_sig_obj.get(k)
            if isinstance(val, str) and val.strip():
                pub = val.strip().lower()
                break

    if not sig:
        for k in ("signature", "ed25519_signature", "card_signature"):
            val = card.get(k)
            if isinstance(val, str) and val.strip():
                sig = val.strip().lower()
                break
    if not pub:
        for k in ("ed25519_pub", "public_key", "signing_public_key"):
            val = card.get(k)
            if isinstance(val, str) and val.strip():
                pub = val.strip().lower()
                break

    signing_obj = card.get("signing")
    if isinstance(signing_obj, dict):
        if not alg and signing_obj.get("alg") is not None:
            alg = str(signing_obj.get("alg") or "").strip()
        if not payload_sha256 and signing_obj.get("payload_sha256") is not None:
            payload_sha256 = str(signing_obj.get("payload_sha256") or "").strip().lower()
        if not sig:
            for k in ("sig", "signature", "ed25519_signature"):
                val = signing_obj.get(k)
                if isinstance(val, str) and val.strip():
                    sig = val.strip().lower()
                    break
        if not pub:
            for k in ("ed25519_pub", "public_key"):
                val = signing_obj.get(k)
                if isinstance(val, str) and val.strip():
                    pub = val.strip().lower()
                    break
    return pub, sig, alg, payload_sha256


def _extract_agent_card_sig_and_pub(card: dict[str, Any]) -> tuple[str, str]:
    pub, sig, _, _ = _extract_agent_card_sig_meta(card)
    return pub, sig


def _sanitize_agent_card(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise Fault(400, "agent_card JSON 格式无效") from None
    if not isinstance(raw, dict):
        raise Fault(400, "agent_card 须为 JSON 对象")
    encoded = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > MAX_AGENT_CARD_BYTES:
        raise Fault(400, f"agent_card 大小超出上限（{MAX_AGENT_CARD_BYTES} 字节）")
    if PRIVATE_MATERIAL.search(encoded):
        raise Fault(400, "agent_card 不得包含私钥、Token 或未脱敏本机路径")
    return dict(raw)


def canonical_agent_card_bytes(card: dict[str, Any]) -> bytes:
    """Canonical JSON bytes over an AgentCard payload (excluding signature fields)."""
    payload = _strip_agent_card_signature_fields(card)
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def sign_agent_card(
    card: dict[str, Any],
    state_dir: str | Path | None = None,
    *,
    ed25519_priv: Any = None,
    node_id: str = "",
) -> dict[str, Any]:
    """Attach unified Ed25519 signature block (compatible with both federation & Saber A2A)."""
    clean_card = _sanitize_agent_card(card)
    if not e2ee.crypto_available():
        return clean_card
    priv = ed25519_priv
    if priv is None and state_dir is not None:
        priv = e2ee.load_or_create_identity_key(Path(state_dir), create=True)
    if priv is None:
        return clean_card
    pub_hex = e2ee.identity_public_hex(priv)
    out = _strip_agent_card_signature_fields(clean_card)
    if node_id and not out.get("node_id"):
        out["node_id"] = str(node_id).strip().lower()
    out["ed25519_pub"] = pub_hex
    out["signature_protocol"] = UNIFIED_AGENT_CARD_PROTOCOL
    canonical = canonical_agent_card_bytes(out)
    payload_sha256 = hashlib.sha256(canonical).hexdigest()
    sig_hex = e2ee.sign_bytes(priv, canonical)
    kid = str(out.get("node_id") or "") or pub_hex[:16]
    out["signature"] = {
        "alg": "Ed25519",
        "kid": kid,
        "public_key": pub_hex,
        "payload_sha256": payload_sha256,
        "sig": sig_hex,
        "signed_at": timestamp(),
    }
    return out


def verify_agent_card(
    card: dict[str, Any] | None,
    *,
    expected_ed25519_pub: str | None = None,
    expected_node_id: str | None = None,
) -> tuple[bool, str]:
    """Verify Ed25519 signature and identity binding on a peer's AgentCard (unified + legacy flat)."""
    if not isinstance(card, dict) or not card:
        return False, "empty_agent_card"
    if not e2ee.crypto_available():
        return False, "crypto_unavailable"
    pub_hex, sig_hex, alg, claimed_sha256 = _extract_agent_card_sig_meta(card)
    if alg and alg.strip().lower() != "ed25519":
        return False, "unsupported_signature_alg"
    if not sig_hex:
        return False, "missing_signature"
    eff_pub = pub_hex or str(expected_ed25519_pub or "").strip().lower()
    if not eff_pub:
        return False, "missing_public_key"
    if expected_ed25519_pub:
        exp_pub = str(expected_ed25519_pub).strip().lower()
        if pub_hex and pub_hex != exp_pub:
            return False, "public_key_mismatch"
        eff_pub = exp_pub
    if expected_node_id:
        card_node = str(card.get("node_id") or "").strip().lower()
        if card_node and card_node != str(expected_node_id).strip().lower():
            return False, "node_id_mismatch"
    try:
        canonical = canonical_agent_card_bytes(card)
    except (TypeError, ValueError):
        return False, "invalid_canonical_json"
    if not e2ee.verify_signature(eff_pub, sig_hex, canonical):
        return False, "invalid_signature"
    if claimed_sha256:
        actual_sha256 = hashlib.sha256(canonical).hexdigest()
        if claimed_sha256 != actual_sha256:
            return False, "payload_sha256_mismatch"
    return True, "ok"


def build_signed_local_agent_card(
    local_node: NodeIdentity,
    state_dir: str | Path | None = None,
    *,
    ed25519_priv: Any = None,
    version: str = "3.5.1",
) -> dict[str, Any]:
    """Build and sign a compact, privacy-scrubbed AgentCard for heartbeat & pairing exchange."""
    tags: list[str] = ["avalon", local_node.form_id]
    if local_node.os_family:
        tags.append(local_node.os_family)
    persona_caps = (
        local_node.persona_meta.get("capabilities")
        if isinstance(local_node.persona_meta, dict)
        else None
    )
    if isinstance(persona_caps, list):
        for cap in persona_caps[:12]:
            c_str = str(cap or "").strip().lower()[:48]
            if c_str and c_str not in tags and not PRIVATE_MATERIAL.search(c_str):
                tags.append(c_str)
    agent_ids: list[str] = []
    for ag in (local_node.local_agents or [])[:16]:
        if isinstance(ag, dict) and ag.get("id"):
            aid = str(ag["id"]).strip().lower()[:48]
            if aid and aid not in agent_ids and not PRIVATE_MATERIAL.search(aid):
                agent_ids.append(aid)
                if aid not in tags:
                    tags.append(aid)

    display = str(local_node.display_name or local_node.node_id)
    if PRIVATE_MATERIAL.search(display):
        display = local_node.node_id
    role_title = str(local_node.role_title or "")
    if PRIVATE_MATERIAL.search(role_title):
        role_title = ""

    raw_card: dict[str, Any] = {
        "name": "saber",
        "node_id": local_node.node_id,
        "form_id": local_node.form_id,
        "display_name": display[:80],
        "role_title": role_title[:80],
        "os_family": str(local_node.os_family or "")[:32],
        "version": str(version or "3.5.1")[:32],
        "local_agents": agent_ids,
        "skills": [
            {
                "id": f"form_{local_node.form_id}",
                "name": display[:80],
                "tags": tags[:24],
            }
        ],
    }
    try:
        return sign_agent_card(
            raw_card,
            state_dir=state_dir,
            ed25519_priv=ed25519_priv,
            node_id=local_node.node_id,
        )
    except Exception:
        return raw_card


def extract_card_skill_tags(card: dict[str, Any] | None) -> set[str]:
    """Extract normalized lowercase skill/capability tags from a verified AgentCard."""
    if not isinstance(card, dict):
        return set()
    tags: set[str] = set()
    for key in ("form_id", "os_family"):
        val = str(card.get(key) or "").strip().lower()
        if val:
            tags.add(val)
    for aid in card.get("local_agents") or []:
        s = str(aid or "").strip().lower()
        if s:
            tags.add(s)
    for skill in card.get("skills") or []:
        if isinstance(skill, str) and skill.strip():
            tags.add(skill.strip().lower())
        elif isinstance(skill, dict):
            sid = str(skill.get("id") or "").strip().lower()
            if sid:
                tags.add(sid)
            for t in skill.get("tags") or []:
                ts = str(t or "").strip().lower()
                if ts:
                    tags.add(ts)
    return tags


def select_best_node_for_skills(
    nodes: Iterable[NodeIdentity],
    required_skills: Iterable[str] = (),
    *,
    require_verified_card: bool = False,
    owner_only: bool = False,
    exclude_node_ids: Iterable[str] = (),
) -> NodeIdentity | None:
    """Rank federated peer nodes using verified Signed AgentCard skill tags, trust tier, and transport."""
    req_tags = {str(s or "").strip().lower() for s in required_skills if str(s or "").strip()}
    excluded = {str(n or "").strip().lower() for n in exclude_node_ids if str(n or "").strip()}

    transport_bonus = {
        "local": 30,
        TRANSPORT_LAN_DIRECT: 25,
        TRANSPORT_TAILSCALE_DIRECT: 18,
        TRANSPORT_E2EE_RELAY: 8,
    }
    best_node: NodeIdentity | None = None
    best_score = -1

    for node in nodes:
        if node.revoked_at:
            continue
        if node.node_id.strip().lower() in excluded:
            continue
        if owner_only and node.trust_tier != TRUST_TIER_OWNER_SELF:
            continue
        if require_verified_card and not node.agent_card_verified:
            continue

        node_tags = {node.form_id.strip().lower()}
        if node.os_family:
            node_tags.add(node.os_family.strip().lower())
        for ag in node.local_agents or []:
            if isinstance(ag, dict) and ag.get("id"):
                node_tags.add(str(ag["id"]).strip().lower())
        if node.agent_card_verified and isinstance(node.agent_card, dict):
            node_tags.update(extract_card_skill_tags(node.agent_card))

        overlap = len(req_tags & node_tags) if req_tags else 0
        if req_tags and overlap == 0:
            continue

        score = overlap * 100
        if node.agent_card_verified:
            score += 40
        if node.trust_tier == TRUST_TIER_OWNER_SELF:
            score += 20
        if node.status == "online":
            score += 15
        elif node.status == "idle":
            score += 5
        score += transport_bonus.get(str(node.active_transport or "").strip().lower(), 0)

        if score > best_score:
            best_score = score
            best_node = node

    return best_node


__all__ = [
    "MAX_AGENT_CARD_BYTES",
    "UNIFIED_AGENT_CARD_PROTOCOL",
    "_AGENT_CARD_SIG_KEYS",
    "_canonical_reply_bytes",
    "_extract_agent_card_sig_and_pub",
    "_extract_agent_card_sig_meta",
    "_load_or_create_reply_signing_key",
    "_sanitize_agent_card",
    "_strip_agent_card_signature_fields",
    "build_signed_local_agent_card",
    "canonical_agent_card_bytes",
    "extract_card_skill_tags",
    "select_best_node_for_skills",
    "sign_agent_card",
    "sign_node_reply",
    "verify_agent_card",
    "verify_node_reply_signature",
]
