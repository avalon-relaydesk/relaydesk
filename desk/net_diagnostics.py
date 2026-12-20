"""3-Second Read-Only Full-Chain Network Diagnostics for Avalon Federation.

Strictly read-only and cross-platform safe (zero top-level OS-specific imports):
1. Local peer port (`:8768` default) loopback/healthz probe.
2. Physical LAN NIC vs virtual bridge / proxy TUN inspection.
3. Windows Firewall read-only profile & `:8768` rule inspection (safely skipped on non-Windows).
4. Tailscale deep status telemetry (`tailscale status --json`: P2P vs PeerRelay vs DERP region,
   or friendly installation/login guide when absent).
5. Outbound E2EE blind relay configuration & readiness inspection (credential-free).
6. Federated peer link health summary (`route_kind`, `ewma_rtt_ms`, `health_score`, `circuit_open`).
7. Deterministic 6-layer decision tree yielding one-sentence Chinese root-cause (`summary_zh`)
   and `overall_status` (`"healthy" | "degraded" | "blocked"`), strictly scrubbed of secrets.
"""
from __future__ import annotations

import json
import locale
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from . import edge_client, node_federation, peer_transport as _peer_transport_mod
from .fs_compat import windows_creationflags
from .public_text import PRIVATE_MATERIAL
from .store import timestamp


_DIAG_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|secret|private_key|priv_key|token|credential|authorization|cookie|cipher|ed25519_priv|x25519_priv)"
)
_DIAG_SECRET_VALUE_RE = re.compile(
    r"(?i)(?:-----BEGIN [A-Z ]*(?:PRIVATE KEY|CERTIFICATE)-----[\s\S]*?(?:-----END [A-Z ]*(?:PRIVATE KEY|CERTIFICATE)-----|$)"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{16,}"
    r"|tskey-(?:auth|api|client)-[A-Za-z0-9_-]{10,}|Bearer\s+[A-Za-z0-9._-]{8,}|AIza[0-9A-Za-z_-]{20,})\b"
    r"|avalon-pair://v\d+/[A-Za-z0-9_-]{20,})"
)


def _scrub_text(text: str) -> str:
    cleaned = str(text or "")
    if _DIAG_SECRET_VALUE_RE.search(cleaned):
        cleaned = _DIAG_SECRET_VALUE_RE.sub("[REDACTED]", cleaned)
    if PRIVATE_MATERIAL.search(cleaned):
        cleaned = PRIVATE_MATERIAL.sub("[REDACTED]", cleaned)
    return cleaned


def sanitize_diagnostics_output(obj: Any) -> Any:
    """Recursively strip any sensitive keys or leaked credentials/paths from diagnostics output."""
    if isinstance(obj, str):
        return _scrub_text(obj)
    if isinstance(obj, list):
        return [sanitize_diagnostics_output(item) for item in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if _DIAG_SENSITIVE_KEY_RE.search(key_str):
                continue
            out[key_str] = sanitize_diagnostics_output(v)
        return out
    return obj


def _mask_url_host_only(raw_url: str | None) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{parsed.hostname}{port}"


def _probe_local_peer_port(
    peer_port: int,
    *,
    peer_server: Any = None,
    timeout: float = 0.6,
) -> dict[str, Any]:
    """Read-only check whether local private peer endpoint (:8768) is listening."""
    eff_port = int(peer_port or node_federation.default_peer_port())
    if peer_server is not None:
        running = bool(getattr(peer_server, "running", False))
        bound_port = int(getattr(peer_server, "server_port", 0) or eff_port)
        return {
            "listening": running,
            "port": bound_port,
            "healthz_ok": running,
            "source": "runtime",
        }

    health = _peer_transport_mod.probe_peer_healthz(
        f"http://127.0.0.1:{eff_port}",
        timeout=max(0.15, min(float(timeout), 1.0)),
        allow_loopback=True,
    )
    if isinstance(health, dict) and health.get("ok"):
        return {
            "listening": True,
            "port": eff_port,
            "healthz_ok": True,
            "source": "loopback_healthz",
        }

    tcp_open = False
    try:
        with socket.create_connection(("127.0.0.1", eff_port), timeout=max(0.15, min(float(timeout), 0.8))):
            tcp_open = True
    except OSError:
        tcp_open = False

    return {
        "listening": tcp_open,
        "port": eff_port,
        "healthz_ok": False,
        "source": "loopback_tcp",
    }


_DEFAULT_AVALON_FIREWALL_PROGRAMS = (
    "pythonw.exe",
    "python.exe",
    "avalon-desktop.exe",
    "avalon.exe",
)


def _effective_firewall_program_names(allowed_programs: tuple[str, ...] | list[str] | None = None) -> tuple[str, ...]:
    names: list[str] = []
    for item in (allowed_programs if allowed_programs is not None else _DEFAULT_AVALON_FIREWALL_PROGRAMS):
        clean = str(item or "").strip().lower()
        if clean and clean not in names:
            names.append(clean)
    try:
        exe_name = Path(sys.executable).name.strip().lower()
        if exe_name.endswith(".exe") and exe_name not in names:
            names.append(exe_name)
    except Exception:
        pass
    return tuple(names)


def _normalize_profile_tokens(raw_profiles: list[str] | str) -> set[str]:
    if isinstance(raw_profiles, str):
        parts = re.split(r"[,;/\s]+", raw_profiles.strip())
    else:
        parts = []
        for item in raw_profiles:
            parts.extend(re.split(r"[,;/\s]+", str(item or "").strip()))
    out: set[str] = set()
    for token in parts:
        low = token.strip().lower()
        if not low:
            continue
        if low in {"any", "all", "*", "全部", "所有"}:
            out.add("any")
        elif low in {"public", "公用"}:
            out.add("public")
        elif low in {"private", "专用"}:
            out.add("private")
        elif low in {"domain", "域"}:
            out.add("domain")
    return out


def _rule_profile_covers(rule_profiles: set[str], active_profile: str) -> bool:
    if not rule_profiles or "any" in rule_profiles:
        return True
    act = active_profile.strip().lower()
    if act not in {"public", "private", "domain"}:
        return True
    return act in rule_profiles


def _local_port_covers(port_values: list[str] | str, peer_port: int) -> tuple[bool, bool]:
    """Return `(matches_explicit_port, covers_any_port)` for Windows Firewall LocalPort specs."""
    if isinstance(port_values, str):
        raw_items = [port_values]
    else:
        raw_items = list(port_values or [])
    tokens: list[str] = []
    for item in raw_items:
        for tok in re.split(r"[,;\s]+", str(item or "").strip()):
            if tok:
                tokens.append(tok.lower())
    if not tokens:
        return False, True
    explicit_hit = False
    any_hit = False
    for tok in tokens:
        if tok in {"any", "all", "*", "全部", "所有"}:
            any_hit = True
            continue
        if "-" in tok:
            bounds = tok.split("-", 1)
            try:
                lo, hi = int(bounds[0]), int(bounds[1])
                if lo <= peer_port <= hi:
                    explicit_hit = True
            except ValueError:
                continue
            continue
        try:
            if int(tok) == peer_port:
                explicit_hit = True
        except ValueError:
            continue
    return explicit_hit, any_hit


def _protocol_allows_tcp(proto_raw: str) -> bool:
    low = str(proto_raw or "").strip().lower()
    if not low or low in {"any", "all", "*", "tcp", "6", "全部", "所有"}:
        return True
    return False


def _program_basename(raw_program: str) -> str:
    clean = str(raw_program or "").strip().strip('"').strip("'")
    if not clean or clean.lower() in {"any", "全部", "无", "none"}:
        return ""
    base = re.split(r"[\\/]", clean)[-1].strip().lower()
    return base


def _parse_registry_firewall_rule_line(line: str) -> dict[str, Any] | None:
    text = line.strip()
    if not text or "|Action=" not in text:
        return None
    parts = text.split("|")
    if not parts or not parts[0].lower().startswith("v"):
        return None
    action = ""
    active = False
    direction = ""
    protocol = ""
    app = ""
    name = ""
    profiles: list[str] = []
    lports: list[str] = []
    for field in parts[1:]:
        if "=" not in field:
            continue
        k, v = field.split("=", 1)
        kl = k.strip().lower()
        val = v.strip()
        if kl == "action":
            action = val.lower()
        elif kl == "active":
            active = val.lower() in {"true", "yes", "1"}
        elif kl == "dir":
            direction = val.lower()
        elif kl == "protocol":
            protocol = val.lower()
        elif kl == "profile":
            profiles.append(val)
        elif kl == "lport":
            lports.append(val)
        elif kl == "app":
            app = val
        elif kl == "name":
            name = val
    return {
        "enabled": active,
        "direction": direction,
        "action": action,
        "protocol": protocol,
        "profiles": _normalize_profile_tokens(profiles),
        "local_ports": lports,
        "program": _program_basename(app),
        "name": name[:80],
    }


def _parse_netsh_rule_block(block: str) -> dict[str, Any] | None:
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    if not lines:
        return None
    enabled: bool | None = None
    direction = ""
    action = ""
    protocol = ""
    profiles_raw: list[str] = []
    lports_raw: list[str] = []
    program = ""
    name = ""
    for line in lines:
        if ":" not in line and "：" not in line:
            continue
        key, val = re.split(r"[:：]", line, maxsplit=1)
        k_norm = re.sub(r"\s+", "", key).lower()
        v_clean = val.strip()
        if k_norm in {"rulename", "规则名称"}:
            name = v_clean[:80]
        elif k_norm in {"enabled", "已启用"}:
            low = v_clean.lower()
            if low in {"yes", "true", "是"}:
                enabled = True
            elif low in {"no", "false", "否"}:
                enabled = False
        elif k_norm in {"direction", "方向"}:
            low = v_clean.lower()
            if low in {"in", "inbound", "入", "入站"}:
                direction = "in"
            elif low in {"out", "outbound", "出", "出站"}:
                direction = "out"
        elif k_norm in {"profiles", "profile", "配置文件"}:
            profiles_raw.append(v_clean)
        elif k_norm in {"protocol", "协议"}:
            protocol = v_clean
        elif k_norm in {"localport", "本地端口"}:
            lports_raw.append(v_clean)
        elif k_norm in {"program", "程序"}:
            program = _program_basename(v_clean)
        elif k_norm in {"action", "操作"}:
            low = v_clean.lower()
            if low in {"allow", "允许"}:
                action = "allow"
            elif low in {"block", "阻止"}:
                action = "block"
    if enabled is None and not action:
        return None
    return {
        "enabled": bool(enabled),
        "direction": direction or "in",
        "action": action,
        "protocol": protocol,
        "profiles": _normalize_profile_tokens(profiles_raw),
        "local_ports": lports_raw,
        "program": program,
        "name": name,
    }


def _parse_rules_text_to_records(rules_text: str) -> list[dict[str, Any]]:
    text = str(rules_text or "").strip()
    if not text:
        return []
    # Support structured JSON rules (e.g. from targeted PowerShell query or tests)
    if text[0] in "[{":
        try:
            parsed = json.loads(text)
            items = parsed if isinstance(parsed, list) else [parsed]
            records: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                act = str(item.get("Action") or item.get("action") or "").strip().lower()
                if act in {"2", "allow"}:
                    act = "allow"
                elif act in {"4", "block"}:
                    act = "block"
                dir_val = str(item.get("Direction") or item.get("direction") or "in").strip().lower()
                if dir_val in {"1", "in", "inbound"}:
                    dir_val = "in"
                en_raw = item.get("Enabled", item.get("enabled", True))
                en_ok = en_raw is True or str(en_raw).strip().lower() in {"true", "yes", "1"}
                lp = item.get("LocalPort") or item.get("local_port") or item.get("local_ports") or []
                lp_list = [str(x) for x in lp] if isinstance(lp, list) else ([str(lp)] if lp else [])
                records.append({
                    "enabled": en_ok,
                    "direction": dir_val,
                    "action": act,
                    "protocol": str(item.get("Protocol") or item.get("protocol") or ""),
                    "profiles": _normalize_profile_tokens(str(item.get("Profile") or item.get("Profiles") or item.get("profile") or "")),
                    "local_ports": lp_list,
                    "program": _program_basename(str(item.get("Program") or item.get("program") or "")),
                    "name": str(item.get("DisplayName") or item.get("Name") or item.get("name") or "")[:80],
                })
            return records
        except ValueError:
            pass

    # Support Windows Registry FirewallRules lines (`v2.xx|Action=...|...`)
    lines = text.splitlines()
    if any("|Action=" in ln for ln in lines[:20]):
        records = []
        for ln in lines:
            rec = _parse_registry_firewall_rule_line(ln)
            if rec is not None:
                records.append(rec)
        return records

    # Standard `netsh advfirewall firewall show rule` blocks (EN + Simplified Chinese)
    records = []
    for block in re.split(r"\r?\n\s*\r?\n", text):
        rec = _parse_netsh_rule_block(block)
        if rec is not None:
            records.append(rec)
    return records


def parse_windows_firewall_outputs(
    profile_output: str,
    rules_output: str = "",
    *,
    peer_port: int = node_federation.DEFAULT_PEER_PORT,
    allowed_programs: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Parse read-only Windows firewall outputs (`netsh`, Registry `FirewallRules`, or JSON)."""
    prof_text = str(profile_output or "")
    rules_text = str(rules_output or "")

    profile_name = "Unknown"
    if re.search(r"(?i)(public\s+profile|公用配置文件|networkcategory\s*:\s*public|\bpublic\b)", prof_text):
        profile_name = "Public"
    elif re.search(r"(?i)(private\s+profile|专用配置文件|networkcategory\s*:\s*private|\bprivate\b)", prof_text):
        profile_name = "Private"
    elif re.search(r"(?i)(domain\s+profile|域配置文件|networkcategory\s*:\s*domain|\bdomain\b)", prof_text):
        profile_name = "Domain"

    firewall_on = bool(re.search(r"(?i)(state\s+on|状态\s+启用|enabled\s*:\s*true)", prof_text))
    blocks_inbound = bool(re.search(r"(?i)(blockinbound|阻止入站|inbound.*block|阻止)", prof_text))

    port_num = int(peer_port)
    port_str = str(port_num)
    target_programs = _effective_firewall_program_names(allowed_programs)
    records = _parse_rules_text_to_records(rules_text)

    matched_by = ""
    matched_program = ""
    matched_rule = ""
    explicit_block = False

    for rec in records:
        if not rec.get("enabled"):
            continue
        if rec.get("direction") not in {"", "in", "inbound"}:
            continue
        if not _rule_profile_covers(rec.get("profiles") or set(), profile_name):
            continue
        if not _protocol_allows_tcp(str(rec.get("protocol") or "")):
            continue

        port_explicit, port_any = _local_port_covers(rec.get("local_ports") or [], port_num)
        prog_base = str(rec.get("program") or "").lower()
        prog_match = bool(prog_base and prog_base in target_programs)
        action = str(rec.get("action") or "").lower()

        if action == "block":
            if port_explicit or (prog_match and port_any):
                explicit_block = True
                break
            continue

        if action != "allow":
            continue

        if port_explicit:
            matched_by = "port"
            matched_program = prog_base
            matched_rule = str(rec.get("name") or "")
        elif prog_match and port_any and matched_by != "port":
            matched_by = "program"
            matched_program = prog_base
            matched_rule = str(rec.get("name") or "")

    rule_allows_port = bool(matched_by in {"port", "program"} and not explicit_block)
    target_prof = profile_name if profile_name in {"Public", "Private", "Domain"} else "Any"
    recommended_command = (
        f'New-NetFirewallRule -DisplayName "Avalon Peer TCP {port_str}" '
        f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {port_str} "
        f"-RemoteAddress LocalSubnet -Profile {target_prof}"
    )

    if not firewall_on:
        port_ok = True
        matched_by = "firewall_off"
        note = f"Windows 防火墙当前未拦截（配置：{profile_name}），对等端口 :{port_str} 预计可直连。"
    elif rule_allows_port:
        port_ok = True
        if matched_by == "program":
            note = (
                f"Windows 防火墙（{profile_name}）已存在运行程序（{matched_program}）的 TCP 入站放行规则，"
                f"对等端口 :{port_str} 可直连。"
            )
        else:
            note = f"Windows 防火墙（{profile_name}）已存在 :{port_str} 入站放行规则。"
    elif explicit_block:
        port_ok = False
        note = (
            f"Windows 防火墙（{profile_name}）存在明确阻止 :{port_str} 或本机运行程序的入站规则，"
            f"请移除阻止规则或添加仅限局域网段（LocalSubnet）的精准放行规则。"
        )
    elif profile_name == "Public" or blocks_inbound:
        port_ok = False
        note = (
            f"当前 Windows 网络配置为 {profile_name} 且未检测到 :{port_str} 或本机运行程序的入站放行规则，"
            f"建议添加仅限局域网段（LocalSubnet）的精准放行规则以保障直连安全。"
        )
    else:
        port_ok = True
        note = f"Windows 防火墙当前处于 {profile_name} 配置，未发现明显阻断。"

    return {
        "checked": True,
        "profile": profile_name,
        "port_8768_ok": port_ok,
        "matched_by": matched_by,
        "matched_program": matched_program,
        "matched_rule": matched_rule if not PRIVATE_MATERIAL.search(matched_rule) else "",
        "recommended_command": "" if port_ok else recommended_command,
        "note": note,
    }


def _read_windows_firewall_registry_rules() -> list[str]:
    """Read-only fast (<20ms) enumeration of Windows Firewall rules via registry (no 256 KiB netsh truncation)."""
    if os.name != "nt":
        return []
    try:
        import winreg  # Lazy runtime-only import on Windows (zero top-level OS-specific imports!)
    except Exception:
        return []

    rules: list[str] = []
    subkeys = (
        r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules",
        r"SOFTWARE\Policies\Microsoft\WindowsFirewall\FirewallRules",
    )
    for subkey in subkeys:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                _, value_count, _ = winreg.QueryInfoKey(key)
                for idx in range(min(int(value_count), 10000)):
                    try:
                        _, val, _ = winreg.EnumValue(key, idx)
                        if isinstance(val, str) and "|Action=" in val:
                            rules.append(val)
                    except OSError:
                        continue
        except OSError:
            continue
    return rules


def _decode_cmd_output(raw: bytes) -> str:
    if not raw:
        return ""
    for enc in ("utf-8", locale.getpreferredencoding(False) or "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _probe_windows_firewall(
    peer_port: int = node_federation.DEFAULT_PEER_PORT,
    *,
    timeout: float = 1.2,
) -> dict[str, Any]:
    """Read-only Windows Firewall check: active profile + untruncated port & program rule inspection."""
    if os.name != "nt":
        return {
            "checked": False,
            "profile": "non_windows",
            "port_8768_ok": None,
            "matched_by": "",
            "recommended_command": "",
            "note": "非 Windows 平台，已安全跳过 Windows 防火墙检测。",
        }

    eff_timeout = max(0.3, min(float(timeout), 2.0))
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": eff_timeout,
        "creationflags": windows_creationflags(),
    }

    profile_out = ""
    try:
        proc_prof = subprocess.run(
            ["netsh", "advfirewall", "show", "currentprofile"],
            **popen_kwargs,
        )
        if proc_prof.returncode == 0 and proc_prof.stdout:
            profile_out = _decode_cmd_output(proc_prof.stdout)
    except Exception:
        profile_out = ""

    if not profile_out:
        port_str = str(int(peer_port))
        return {
            "checked": False,
            "profile": "unknown",
            "port_8768_ok": None,
            "matched_by": "",
            "recommended_command": (
                f'New-NetFirewallRule -DisplayName "Avalon Peer TCP {port_str}" '
                f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {port_str} "
                f"-RemoteAddress LocalSubnet"
            ),
            "note": f"无法只读查询 Windows 防火墙状态（可能受限或超时），如需局域网直连可按 LocalSubnet 放行 TCP :{port_str}。",
        }

    # Fast path: if firewall is disabled on active profile, return immediately without rule enumeration.
    if not re.search(r"(?i)(state\s+on|状态\s+启用|enabled\s*:\s*true)", profile_out):
        return parse_windows_firewall_outputs(profile_out, "", peer_port=peer_port)

    # Primary rule source: read-only Windows FirewallRules registry (~14ms for 900+ rules, ZERO truncation!).
    reg_rules = _read_windows_firewall_registry_rules()
    if reg_rules:
        return parse_windows_firewall_outputs(profile_out, "\n".join(reg_rules), peer_port=peer_port)

    # Fallback when registry is restricted: untruncated netsh read (bounded to 4 MiB safety cap).
    rules_out = ""
    try:
        proc_rules = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=all", "dir=in"],
            **popen_kwargs,
        )
        if proc_rules.returncode == 0 and proc_rules.stdout:
            rules_out = _decode_cmd_output(proc_rules.stdout[: 4 * 1024 * 1024])
    except Exception:
        rules_out = ""

    return parse_windows_firewall_outputs(profile_out, rules_out, peer_port=peer_port)


def evaluate_diagnostics_decision_tree(
    *,
    peer_port_info: dict[str, Any],
    physical_lan_count: int,
    virtual_iface_count: int,
    proxy_tun_detected: bool,
    firewall: dict[str, Any],
    tailscale: dict[str, Any],
    relay_enabled: bool,
    relay_connected: bool,
    peers: list[dict[str, Any]],
) -> tuple[str, str]:
    """Deterministic 6-layer decision tree returning `(overall_status, summary_zh)`."""
    port_num = int(peer_port_info.get("port") or node_federation.DEFAULT_PEER_PORT)
    port_listening = bool(peer_port_info.get("listening"))
    ts_installed = bool(tailscale.get("installed"))
    ts_running = bool(tailscale.get("running") or tailscale.get("online"))
    ts_state = str(tailscale.get("backend_state") or "")
    ts_mode = str(tailscale.get("relay_mode") or "none")
    ts_derp = str(tailscale.get("derp_region") or "")

    has_any_direct_nic = physical_lan_count > 0 or ts_running
    open_circuit_peers = [p for p in peers if p.get("circuit_open")]
    relay_only_peers = [p for p in peers if p.get("route_kind") == node_federation.TRANSPORT_E2EE_RELAY]

    # Layer 1: No local transport path at all (blocked)
    if not has_any_direct_nic and not relay_connected:
        return (
            "blocked",
            "未检测到可用物理局域网或 Tailscale 接口，且 E2EE 盲中继未连通，跨机互联当前受阻。",
        )

    # Layer 2: Local peer endpoint not listening and no relay fallback (blocked)
    if not port_listening and not relay_connected:
        return (
            "blocked",
            f"本机私网对等端口 :{port_num} 未处于监听状态且未连通盲中继，对端无法直连本机。",
        )

    # Layer 3: Active paired peers exist and ALL of them are in failure circuit-open state (blocked)
    if peers and len(open_circuit_peers) == len(peers):
        if firewall.get("checked") and firewall.get("port_8768_ok") is False:
            return (
                "blocked",
                f"所有已配对节点均触发连接熔断，且本机 Windows 防火墙（{firewall.get('profile')}）未放行 :{port_num}，大概率被防火墙拦截。",
            )
        return (
            "blocked",
            "已配对节点全部不可达并已触发失败熔断，请确认对端 Avalon 在线、同网段未开启 AP 隔离或检查 Tailscale/中继连通性。",
        )

    # Layer 4: Windows firewall public/blocking warning (degraded)
    if firewall.get("checked") and firewall.get("port_8768_ok") is False:
        return (
            "degraded",
            f"检测到本机 Windows 防火墙处于 {firewall.get('profile')} 配置且 :{port_num} 未放行，建议添加仅限局域网段（LocalSubnet）的精准入站放行规则。",
        )

    # Layer 5: Partial circuit open, proxy TUN interference, Tailscale DERP / NeedsLogin, or blind relay fallback (degraded)
    if open_circuit_peers:
        return (
            "degraded",
            f"部分节点（{len(open_circuit_peers)}/{len(peers)} 台）链路触发失败熔断，已自动避开故障路径等待恢复。",
        )
    if not port_listening and relay_connected:
        return (
            "degraded",
            f"本机对等端口 :{port_num} 未监听，当前仅依赖 E2EE 盲中继通信，启动对等监听后可恢复局域网直连。",
        )
    if ts_running and ts_mode == "derp":
        region_note = f"（{ts_derp}）" if ts_derp else ""
        return (
            "degraded",
            f"Tailscale 已在线但当前经由 DERP 中继{region_note}转发，延迟可能偏高，放行 UDP 可自动切回 P2P 直连。",
        )
    if relay_only_peers:
        hint = "安装并登录 Tailscale 可解锁跨网直连" if not ts_running else "后台正在持续探测以自动切回直连"
        return (
            "degraded",
            f"有 {len(relay_only_peers)} 台节点当前走 E2EE 盲中继加密通信，{hint}。",
        )
    if ts_installed and not ts_running and ts_state.lower() == "needslogin":
        return (
            "degraded",
            "本机物理局域网就绪，但 Tailscale 已安装尚未登录，执行 `tailscale up` 即可开启跨网直连。",
        )
    if proxy_tun_detected and physical_lan_count > 0:
        return (
            "degraded",
            f"检测到虚拟代理 TUN 网卡，已自动过滤 {virtual_iface_count} 张虚拟接口优先走物理局域网；若发现异常请在代理开启绕过局域网。",
        )
    if physical_lan_count == 0 and ts_running:
        return (
            "degraded",
            "未检测到物理局域网接口，当前通过 Tailscale 加密通道保障跨机互联。",
        )

    # Layer 6: Healthy
    if ts_running and ts_mode == "p2p":
        return (
            "healthy",
            f"网络状态健康：本机物理局域网（:{port_num}）与 Tailscale P2P 直连均就绪，跨机同步与指令通道畅通。",
        )
    if not ts_installed:
        return (
            "healthy",
            f"局域网通道健康：本机物理网卡与对等端口 :{port_num} 就绪（未安装 Tailscale，跨公网互联时可按需安装）。",
        )
    return (
        "healthy",
        f"网络状态健康：本机物理局域网（:{port_num}）与跨机联邦通道运行正常。",
    )


def run_network_diagnostics(
    state_dir: Path | str,
    federation_store: Any = None,
    peer_transport: Any = None,
    *,
    peer_port: int | None = None,
    peer_server: Any = None,
    lan_discovery: Any = None,
    target_node_id: str | None = None,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Frozen Wave B API: Read-only 3-second full-chain network diagnostics with strict scrubbing."""
    state = Path(state_dir)
    t_budget = max(0.3, min(float(timeout), 3.0))

    # Resolve server/runtime handles gracefully if attached on peer_transport
    srv = getattr(peer_transport, "server", None) if peer_transport is not None else None
    eff_peer_server = peer_server if peer_server is not None else (getattr(srv, "peer_server", None) if srv is not None else None)
    eff_port = (
        int(peer_port)
        if peer_port is not None
        else (
            int(getattr(eff_peer_server, "server_port", 0) or 0)
            or node_federation.default_peer_port()
        )
    )

    # Layer 1: Local peer port check (:8768)
    port_info = _probe_local_peer_port(eff_port, peer_server=eff_peer_server, timeout=min(0.6, t_budget))
    check_port = {
        "id": "peer_port_listen",
        "label": f"本机对等端口 (:{port_info['port']})",
        "status": "ok" if port_info["listening"] else "fail",
        "detail": (
            f"本机私网对等服务正在监听 :{port_info['port']}（仅限私网与回环入站）"
            if port_info["listening"]
            else f"未检测到 :{port_info['port']} 监听服务，局域网/Tailscale 直连入站将失败"
        ),
        "action_hint": (
            ""
            if port_info["listening"]
            else f"请确认 Avalon 对等服务已启动且 :{port_info['port']} 未被其他进程占用。"
        ),
    }

    # Layer 2: Multi-NIC physical LAN vs virtual bridge / proxy TUN
    all_ifaces = node_federation.enumerate_local_network_interfaces()
    phys_lan_ifaces = [i for i in all_ifaces if i.get("kind") == "lan" and not i.get("is_virtual")]
    virt_ifaces = [i for i in all_ifaces if i.get("is_virtual") and i.get("kind") != "tailscale"]
    proxy_tun_ifaces = [i for i in all_ifaces if i.get("virtual_reason") in {"proxy_tun", "fake_ip_tun"}]
    if phys_lan_ifaces:
        lan_status = "warn" if proxy_tun_ifaces else "ok"
        lan_detail = (
            f"已识别 {len(phys_lan_ifaces)} 张真实物理局域网网卡"
            + (f"，自动过滤 {len(virt_ifaces)} 张虚拟网桥/TUN 接口" if virt_ifaces else "")
        )
        lan_hint = (
            "检测到代理 TUN 接口：如局域网发现无响应，请在代理客户端开启“绕过局域网 (Bypass LAN)”。"
            if proxy_tun_ifaces
            else ""
        )
    else:
        lan_status = "warn"
        lan_detail = f"未检测到真实物理局域网接口（仅发现 {len(virt_ifaces)} 张虚拟接口）"
        lan_hint = "请检查本机 Wi-Fi 或以太网连接，或启用 Tailscale / E2EE 盲中继。"
    check_lan = {
        "id": "lan_interfaces",
        "label": "物理局域网网卡与虚拟网桥过滤",
        "status": lan_status,
        "detail": lan_detail,
        "action_hint": lan_hint,
    }

    # Layer 3: Read-only Windows firewall inspection (non-Windows safely skipped)
    firewall = _probe_windows_firewall(peer_port=port_info["port"], timeout=min(1.2, t_budget))
    if not firewall.get("checked"):
        fw_status = "skip"
        fw_hint = "" if firewall.get("profile") == "non_windows" else "请手动确认系统防火墙允许局域网访问对等端口。"
    elif firewall.get("port_8768_ok"):
        fw_status = "ok"
        fw_hint = ""
    else:
        fw_status = "warn"
        rec_cmd = str(firewall.get("recommended_command") or "").strip()
        fw_hint = (
            f"建议以管理员权限为局域网段精准放行（无需把公用网络改为专用网络）：{rec_cmd}"
            if rec_cmd
            else f"建议在系统防火墙仅对 LocalSubnet 精准放行 TCP {port_info['port']} / UDP {_peer_transport_mod.DEFAULT_UDP_DISCOVERY_PORT}。"
        )
    check_firewall = {
        "id": "firewall",
        "label": "本机防火墙只读自检",
        "status": fw_status,
        "detail": str(firewall.get("note") or ""),
        "action_hint": fw_hint,
    }

    # Layer 4: Tailscale P2P vs DERP depth probe
    ts_raw = node_federation.probe_tailscale_status(timeout=min(1.2, t_budget))
    tailscale_summary = {
        "installed": bool(ts_raw.get("installed")),
        "running": bool(ts_raw.get("running") or ts_raw.get("online")),
        "backend_state": str(ts_raw.get("backend_state") or ("Running" if ts_raw.get("online") else "NotInstalled")),
        "relay_mode": str(ts_raw.get("relay_mode") or "none"),
        "derp_region": str(ts_raw.get("derp_region") or ""),
        "self_ip": str(ts_raw.get("self_ip") or ts_raw.get("ip") or ""),
        "guide_hint_zh": str(ts_raw.get("guide_hint_zh") or ""),
        "peers": list(ts_raw.get("peers") or []),
    }
    if tailscale_summary["running"]:
        ts_check_status = "warn" if tailscale_summary["relay_mode"] == "derp" else "ok"
        mode_zh = {
            "p2p": "P2P 直连",
            "peer_relay": "Peer Relay 中继",
            "derp": f"DERP 中继{('(' + tailscale_summary['derp_region'] + ')') if tailscale_summary['derp_region'] else ''}",
            "none": "已在线待命",
        }.get(tailscale_summary["relay_mode"], tailscale_summary["relay_mode"])
        ts_detail = f"Tailscale 在线（状态：{tailscale_summary['backend_state']} · 模式：{mode_zh}）"
    elif tailscale_summary["installed"]:
        ts_check_status = "warn"
        ts_detail = f"Tailscale 已安装但未在线（状态：{tailscale_summary['backend_state']}）"
    else:
        ts_check_status = "skip"
        ts_detail = "未检测到 Tailscale（可选跨公网直连加速器）"
    check_tailscale = {
        "id": "tailscale",
        "label": "Tailscale 跨网直连透视",
        "status": ts_check_status,
        "detail": ts_detail,
        "action_hint": "" if ts_check_status == "ok" else tailscale_summary["guide_hint_zh"],
    }

    # Layer 5: Outbound E2EE Blind Relay readiness (strictly credential-free)
    try:
        edge_cfg = edge_client.read_edge_config(state)
        edge_st = edge_client.edge_status(state)
    except Exception:
        edge_cfg = {"enabled": False, "relay_profile": "direct_only", "rendezvous_url": ""}
        edge_st = {"connected": False}
    relay_profile = str(edge_cfg.get("relay_profile") or "direct_only")
    relay_enabled = bool(edge_cfg.get("enabled")) and relay_profile != edge_client.RELAY_PROFILE_DIRECT_ONLY
    rv_worker = getattr(srv, "rendezvous_worker", None) if srv is not None else None
    relay_connected = bool(
        (rv_worker is not None and getattr(rv_worker, "connected", False))
        or edge_st.get("connected")
    )
    masked_rv = _mask_url_host_only(str(edge_cfg.get("rendezvous_url") or edge_cfg.get("relay_url") or ""))
    if not relay_enabled:
        relay_status = "ok"
        relay_detail = "当前处于仅直连模式（direct_only），所有流量严格留在本机私网与 Tailscale 内"
        relay_hint = ""
    elif relay_connected:
        relay_status = "ok"
        relay_detail = f"E2EE 盲中继已连通（{masked_rv or '已配置'} · 端到端零明文）"
        relay_hint = ""
    else:
        relay_status = "warn"
        relay_detail = f"已启用 E2EE 盲中继（{masked_rv or '未填地址'}），但当前未建立长连接"
        relay_hint = "请检查外网连通性或中继服务器可达性；局域网/Tailscale 直连不受影响。"
    check_relay = {
        "id": "e2ee_relay",
        "label": "E2EE 盲中继兜底通道",
        "status": relay_status,
        "detail": relay_detail,
        "action_hint": relay_hint,
    }

    # Layer 6: Federated peer link health summary (EWMA RTT, health_score, circuit_open)
    tracker = getattr(peer_transport, "health_tracker", None) if peer_transport is not None else None
    ts_peer_mode_by_ip = {
        str(tp.get("tailscale_ip")): str(tp.get("relay_mode") or "")
        for tp in tailscale_summary["peers"]
        if isinstance(tp, dict) and tp.get("tailscale_ip")
    }
    peers_out: list[dict[str, Any]] = []
    fed_nodes: list[Any] = []
    if federation_store is not None:
        try:
            fed_nodes = [
                n for n in federation_store.list_nodes()
                if getattr(n, "role", "") != "hub" and not getattr(n, "revoked_at", "")
            ]
        except Exception:
            fed_nodes = []
    if target_node_id:
        clean_target = str(target_node_id).strip().lower()
        fed_nodes = [n for n in fed_nodes if str(getattr(n, "node_id", "")).strip().lower() == clean_target]

    now_epoch = time.time()
    seen_peer_ids: set[str] = set()
    for node in fed_nodes:
        nid = str(node.node_id).strip().lower()
        seen_peer_ids.add(nid)
        route_kind = str(node.active_transport or "").strip().lower() or "unknown"
        # Enrich tailscale_direct with granular P2P vs DERP mode if matched in Tailscale status
        if route_kind == node_federation.TRANSPORT_TAILSCALE_DIRECT:
            for ep in node.candidate_endpoints or []:
                host = str(ep.get("host") or "")
                ts_m = ts_peer_mode_by_ip.get(host)
                if ts_m == "p2p":
                    route_kind = "tailscale_p2p"
                    break
                if ts_m == "peer_relay":
                    route_kind = "tailscale_peer_relay"
                    break
                if ts_m == "derp":
                    route_kind = "tailscale_derp"
                    break
        if tracker is not None:
            h = tracker.get_peer_health(
                nid,
                active_transport=route_kind,
                last_seen=float(node.last_seen or 0.0),
                now_epoch=now_epoch,
            )
            ewma_rtt = h["ewma_rtt_ms"]
            score = int(h["health_score"])
            circuit_open = bool(h["circuit_open"])
            route_kind = str(h["route_kind"] or route_kind)
        else:
            base = _peer_transport_mod._ROUTE_BASE_HEALTH_SCORE.get(route_kind, 60)
            score = max(0, min(100, int(base)))
            ewma_rtt = None
            circuit_open = False
        peers_out.append({
            "node_id": nid,
            "display_name": str(node.display_name or nid),
            "trust_tier": str(node.trust_tier or node_federation.DEFAULT_TRUST_TIER),
            "route_kind": route_kind,
            "ewma_rtt_ms": ewma_rtt,
            "health_score": score,
            "circuit_open": circuit_open,
        })

    # Include any tracker-only peers if federation_store was omitted (e.g. unit tests)
    if tracker is not None and not fed_nodes and not target_node_id:
        for pid, h in tracker.list_all_peer_health().items():
            if pid in seen_peer_ids:
                continue
            peers_out.append({
                "node_id": pid,
                "display_name": pid,
                "trust_tier": "unknown",
                "route_kind": str(h["route_kind"]),
                "ewma_rtt_ms": h["ewma_rtt_ms"],
                "health_score": int(h["health_score"]),
                "circuit_open": bool(h["circuit_open"]),
            })

    if not peers_out:
        peer_check_status = "ok"
        peer_detail = "当前暂无已配对远端节点"
        peer_hint = ""
    elif any(p["circuit_open"] for p in peers_out):
        broken = sum(1 for p in peers_out if p["circuit_open"])
        peer_check_status = "fail" if broken == len(peers_out) else "warn"
        peer_detail = f"{broken}/{len(peers_out)} 台已配对节点触发失败熔断"
        peer_hint = "可检查对端在线状态或点击重试探测以恢复直连。"
    else:
        avg_score = int(round(sum(p["health_score"] for p in peers_out) / len(peers_out)))
        peer_check_status = "ok" if avg_score >= 75 else "warn"
        peer_detail = f"{len(peers_out)} 台已配对节点链路正常（平均健康分 {avg_score}/100）"
        has_relay_peers = any(p["route_kind"] == node_federation.TRANSPORT_E2EE_RELAY for p in peers_out)
        if avg_score >= 75:
            peer_hint = ""
        elif has_relay_peers:
            peer_hint = "部分节点当前经由中继转发，建议启用局域网或 Tailscale 直连以提升速度。"
        else:
            peer_hint = "部分节点延迟偏高或存在偶发失败，可检查局域网质量或重试探测。"

    check_peers = {
        "id": "peer_mesh",
        "label": "已配对节点链路评分",
        "status": peer_check_status,
        "detail": peer_detail,
        "action_hint": peer_hint,
    }

    overall_status, summary_zh = evaluate_diagnostics_decision_tree(
        peer_port_info=port_info,
        physical_lan_count=len(phys_lan_ifaces),
        virtual_iface_count=len(virt_ifaces),
        proxy_tun_detected=bool(proxy_tun_ifaces),
        firewall=firewall,
        tailscale=tailscale_summary,
        relay_enabled=relay_enabled,
        relay_connected=relay_connected,
        peers=peers_out,
    )

    result = {
        "ok": True,
        "checked_at": timestamp(),
        "overall_status": overall_status,
        "summary_zh": summary_zh,
        "checks": [
            check_port,
            check_lan,
            check_firewall,
            check_tailscale,
            check_relay,
            check_peers,
        ],
        "tailscale": tailscale_summary,
        "firewall": firewall,
        "peers": peers_out,
    }
    return sanitize_diagnostics_output(result)
