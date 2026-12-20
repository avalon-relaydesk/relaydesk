"""Owner's local connectivity overview. Bound ports and peer heartbeats are different evidence."""
from contextlib import closing
from datetime import datetime, timezone
import math
import re
import sqlite3
import time

from . import __version__, connection_ports
from .federation_policy import NODE_ONLINE_SECONDS, compute_node_status
from .store import Fault

_READ_ERRORS = (OSError, ValueError, TypeError, OverflowError, sqlite3.Error, Fault)
_TRANSPORTS = {"tailscale_direct", "lan_direct", "e2ee_relay", "direct"}
_NODE_ID = re.compile(r"[A-Za-z0-9_.-]{1,96}")


def _time(value):
    if not isinstance(value, str) or not 10 <= len(value) <= 40:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError):
        pass
    return None


def _positive(number):
    return number if type(number) is int and 0 <= number <= 2**53-1 else None


def _port(port):
    return port if type(port) is int and 1 <= port <= 65535 else None


def _network(server, check):
    """The discovery socket is not HTTP. Do not send network broadcasts from a check."""
    peer = getattr(server, "peer_server", None)
    discovery = getattr(server, "lan_discovery", None)
    peer_port = _port(getattr(peer, "server_port", None)) if getattr(peer, "running", False) else None
    udp_port = _port(getattr(discovery, "bound_port", None)) if getattr(discovery, "running", False) else None
    status = "listening" if peer_port else "inactive"
    if check and peer_port:
        # The normal hub binds either 0.0.0.0 or the local loopback. Never probe the LAN.
        addr = getattr(peer, "server_address", ())
        if addr and addr[0] in ("127.0.0.1", "0.0.0.0", "::1", "::"):
            host = "::1" if ":" in addr[0] else "127.0.0.1"
            status = connection_ports._check(host, peer_port, connection_ports._SERVICES["peer"])
        else:
            status = "non_loopback"
    return {"peer": {"port": peer_port, "status": status},
            "discovery": {"port": udp_port, "status": "listening" if udp_port else "inactive"}}


def _sync(server):
    engine = getattr(server, "sync_engine", None)
    if engine is None:
        return None, {}
    try:
        raw = engine.get_status()
        if not isinstance(raw, dict) or raw.get("ok") is not True:
            return None, {}
        by_id = {item["node_id"]: item for item in raw.get("peers", [])
                 if isinstance(item, dict) and isinstance(item.get("node_id"), str)}
        return {"running": raw.get("background_running") is True,
                "pending": _positive(raw.get("pending_outbox")),
                "conflicts": _positive(raw.get("conflict_count"))}, by_id
    except _READ_ERRORS:
        return None, {}


def _receipts(federation):
    """Only aggregate completed transport replies, never read envelope contents."""
    try:
        with closing(federation._connect()) as conn:
            cursor = conn.execute(
                "SELECT target_node_id, MAX(updated_at), "
                "MAX(CASE WHEN kind='saber_command' THEN updated_at END) "
                "FROM node_envelopes WHERE status='replied' GROUP BY target_node_id"
            )
            return {key: (_time(reply), _time(command)) for key, reply, command in cursor}
    except _READ_ERRORS:
        return {}


def _nodes(server, now, progress):
    federation = getattr(server, "node_federation", None)
    if federation is None:
        return None
    try:
        peers = federation.list_nodes(now=now)
    except _READ_ERRORS:
        return None
    replies = _receipts(federation) if peers else {}
    rows = []
    for peer in peers:
        key = peer.node_id
        if (getattr(peer, "role", "") == "hub" or peer.revoked_at or
                not isinstance(key, str) or not _NODE_ID.fullmatch(key)):
            continue
        seen = peer.last_seen
        if type(seen) not in (int, float) or not math.isfinite(seen) or seen <= 0:
            status, age = "unknown", None
        elif seen > now + 5:
            status, age = "clock_skew", None
        else:
            status, age = compute_node_status(seen, now=now), max(0, int(now - seen))
        latest, command = replies.get(key, (None, None))
        cursor = progress.get(key, {})
        rows.append({
            "id": key, "status": status, "age_seconds": age,
            "transport": peer.active_transport if peer.active_transport in _TRANSPORTS else "unknown",
            "last_probe": _time(peer.last_probe_at),
            "last_reply": latest, "last_saber_reply": command,
            "last_sync": _time(cursor.get("last_sync_at")), "pending": _positive(cursor.get("pending_outbox")),
            "sync_state": cursor.get("status") if cursor.get("status") in
                ("synced", "pending", "restricted", "error") else None,
        })
    return rows


def handle(server, actor, method, path, data, query=""):
    if getattr(server, "authority", "") or server.worker_only or not actor or actor != server.store.owner_id:
        raise Fault(403, "互联状态仅对本机机主开放")
    check = path == "/api/connections/verify"
    if not check and path != "/api/connections/overview":
        raise Fault(404, "没有此互联入口")
    if method != ("POST" if check else "GET"):
        raise Fault(405, "仅手动核对服务时允许提交")
    if query or data is not None and (not isinstance(data, dict) or data):
        raise Fault(400, "地址取自正在运行的服务，不接受额外参数")
    # Includes the owner's access check, independent of the frontend's visibility.
    result = connection_ports.handle(server, actor, method,
        "/api/connections/check" if check else "/api/connections", data)
    network = _network(server, check)
    sync, progress = _sync(server)
    now = time.time()
    return {"version": __version__, "checked": check, "sampled_at": int(now),
            "online_window": int(NODE_ONLINE_SECONDS),
            "connections": result["connections"], "network": network,
            "nodes": _nodes(server, now, progress), "sync": sync}
