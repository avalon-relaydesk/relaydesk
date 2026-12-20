"""Network interface enumeration, endpoint sanitization, DNS SSRF defense, pair-key codec & Tailscale probe.

Extracted from `desk/node_federation.py` during the Avalon v3.5.0-rc2 modular refactor.
Closes SEC-P0-03 completely by resolving hostnames via DNS and blocking link-local/metadata/loopback
(including `:8768`) and unauthorized private IP targets.
Zero top-level OS-specific imports.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import time
from typing import Any, Callable
from urllib import error as urlerror, request as urlrequest
from urllib.parse import urlsplit

from . import e2ee
from .enrollment import CGNAT_V4, PRIVATE_V4
from .federation_policy import (
    DEFAULT_PEER_PORT,
    LAN_PROBE_TIMEOUT,
    MAX_PAIR_KEY_CHARS,
    PAIR_KEY_PREFIX,
    TAILSCALE_PROBE_TIMEOUT,
    TRANSPORT_E2EE_RELAY,
    TRANSPORT_LAN_DIRECT,
    TRANSPORT_TAILSCALE_DIRECT,
    _clean_short,
    _parse_float_strict,
    _parse_int_strict,
    normalize_node_id,
)
from .fs_compat import windows_creationflags
from .public_text import PRIVATE_MATERIAL
from .store import Fault, timestamp
from .worker import NoRedirect

FORBIDDEN_LOOPBACK_PORTS = frozenset({8765, 8768, 8771, 8775, 8779})

_FORBIDDEN_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
})
_FORBIDDEN_METADATA_SUFFIXES = (
    ".metadata.google.internal",
    ".metadata.goog",
    ".internal",
)
_WILDCARD_DNS_SUFFIXES = (".nip.io", ".sslip.io", ".xip.io", ".localtest.me", ".lvh.me")
_EMBEDDED_IPV4_RE = re.compile(r"(?<![0-9])(\d{1,3}(?:[.-]\d{1,3}){3})(?![0-9])")

_FAKE_IP_BENCHMARK_NET = ipaddress.IPv4Network("198.18.0.0/15")
_VIRTUAL_IFACE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("tailscale_tun", re.compile(r"(?i)\btailscale\b")),
    ("docker_bridge", re.compile(r"(?i)(?:^docker\d*$|^br-[0-9a-f]+|^cni\d*|^flannel|^podman|^kube|docker\s*desktop|orbstack)")),
    ("wsl_hyperv", re.compile(r"(?i)(?:vethernet|hyper-v|\bwsl\b|default\s*switch)")),
    ("vm_virtual", re.compile(r"(?i)(?:^virbr\d*|^veth|^bridge\d+$|^vmenet\d+$|^feth\d+$|vmware|vmnet|virtualbox|vboxnet|host-only|qemu|parallels|\butm\b)")),
    ("proxy_tun", re.compile(r"(?i)(?:clash|mihomo|sing-box|wintun|meta\s*tun|shadowsocks|v2ray|surge|^utun\d*|^tun\d*|^tap\d*|tap-windows|wireguard|^wg\d*)")),
    ("loopback", re.compile(r"(?i)(?:^lo\d*$|loopback)")),
)
_IF_TYPE_ETHERNET = 6
_IF_TYPE_WIFI = 71
_IF_TYPE_LOOPBACK = 24
_IF_TYPE_TUNNEL = 131


# ---------------------------------------------------------------------------
# SEC-P0-03: Unified Host / DNS Resolution SSRF Guard
# ---------------------------------------------------------------------------

def _unwrap_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _validate_single_ip_ssrf(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    host_label: str,
    port: int,
    allow_loopback: bool,
    allow_private_ip: bool,
    forbidden_loopback_ports: frozenset[int] = FORBIDDEN_LOOPBACK_PORTS,
) -> tuple[bool, bool]:
    """Validate one IP address against SSRF rules. Returns `(is_loopback, is_private)` or raises ValueError."""
    ip_u = _unwrap_ip(ip_obj)
    if ip_u.is_link_local or ip_u.is_unspecified or ip_u.is_multicast or ip_u.is_reserved:
        raise ValueError(f"禁止指向链路本地、云元数据或保留地址：{host_label} ({ip_u})")
    if ip_u.is_loopback:
        if not allow_loopback:
            raise ValueError(f"禁止指向本机回环地址：{host_label} ({ip_u})")
        if port in forbidden_loopback_ports:
            raise ValueError(f"禁止指向本机内部服务端口：{port}")
        return True, False
    is_cgnat = isinstance(ip_u, ipaddress.IPv4Address) and (ip_u in CGNAT_V4)
    if ip_u.is_private or is_cgnat:
        if not allow_private_ip:
            raise ValueError(f"禁止指向内网私有地址：{host_label} ({ip_u})")
        return False, True
    return False, False


def _default_dns_resolve_ips(host: str) -> list[str]:
    ips: list[str] = []
    seen: set[str] = set()
    for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
        addr = info[4][0]
        if isinstance(addr, str):
            clean = addr.split("%", 1)[0].strip()
            if clean and clean not in seen:
                seen.add(clean)
                ips.append(clean)
    return ips


def validate_external_host_ssrf(
    host: str,
    port: int,
    *,
    allow_loopback: bool = True,
    allow_private_ip: bool = True,
    resolve_dns: bool = True,
    require_dns: bool = False,
    resolver: Callable[[str], list[str]] | None = None,
    forbidden_loopback_ports: frozenset[int] = FORBIDDEN_LOOPBACK_PORTS,
) -> tuple[bool, bool]:
    """Validate an IP literal or DNS hostname against cloud-metadata, loopback-port, and private-IP SSRF.

    Returns `(is_loopback_host, is_private_host)` or raises `ValueError`.
    """
    clean_host = str(host or "").strip().lower().rstrip(".")
    if not clean_host:
        raise ValueError("主机名不能为空")
    if "%" in clean_host:
        raise ValueError("主机名不允许包含区域标识符")
    if clean_host in _FORBIDDEN_METADATA_HOSTS or clean_host.endswith(_FORBIDDEN_METADATA_SUFFIXES):
        raise ValueError(f"禁止指向云元数据或内部保留域名：{clean_host}")

    is_loopback_host = clean_host == "localhost" or clean_host.endswith(".localhost")
    if is_loopback_host:
        if not allow_loopback:
            raise ValueError(f"禁止指向本机回环地址：{clean_host}")
        if port in forbidden_loopback_ports:
            raise ValueError(f"禁止指向本机内部服务端口：{port}")
        return True, False

    # IP literal check
    try:
        ip_obj = ipaddress.ip_address(clean_host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        return _validate_single_ip_ssrf(
            ip_obj,
            host_label=clean_host,
            port=port,
            allow_loopback=allow_loopback,
            allow_private_ip=allow_private_ip,
            forbidden_loopback_ports=forbidden_loopback_ports,
        )

    # Static wildcard-DNS guard (e.g. `169.254.169.254.nip.io`, `127-0-0-1.sslip.io`, `localtest.me`)
    if clean_host.endswith(_WILDCARD_DNS_SUFFIXES):
        if clean_host.endswith((".localtest.me", ".lvh.me")):
            if not allow_loopback:
                raise ValueError(f"禁止指向本机回环映射域名：{clean_host}")
            if port in forbidden_loopback_ports:
                raise ValueError(f"禁止指向本机内部服务端口：{port}")
            return True, False
        for m in _EMBEDDED_IPV4_RE.finditer(clean_host):
            cand = m.group(1).replace("-", ".")
            try:
                emb_ip = ipaddress.ip_address(cand)
            except ValueError:
                continue
            _validate_single_ip_ssrf(
                emb_ip,
                host_label=clean_host,
                port=port,
                allow_loopback=allow_loopback,
                allow_private_ip=allow_private_ip,
                forbidden_loopback_ports=forbidden_loopback_ports,
            )

    if not resolve_dns:
        return False, False

    resolve_fn = resolver or _default_dns_resolve_ips
    try:
        resolved_ips = list(resolve_fn(clean_host) or [])
    except OSError as exc:
        if require_dns:
            raise ValueError(f"域名解析失败，已拒绝连接：{clean_host} ({type(exc).__name__})") from None
        return False, False

    if not resolved_ips:
        if require_dns:
            raise ValueError(f"域名未解析出任何有效地址：{clean_host}")
        return False, False

    any_loopback = False
    any_private = False
    for ip_str in resolved_ips:
        try:
            r_ip = ipaddress.ip_address(str(ip_str).strip())
        except ValueError:
            raise ValueError(f"域名解析返回无效地址：{clean_host}") from None
        lb, priv = _validate_single_ip_ssrf(
            r_ip,
            host_label=clean_host,
            port=port,
            allow_loopback=allow_loopback,
            allow_private_ip=allow_private_ip,
            forbidden_loopback_ports=forbidden_loopback_ports,
        )
        any_loopback = any_loopback or lb
        any_private = any_private or priv
    return any_loopback, any_private


# ---------------------------------------------------------------------------
# Zero-Dep Cross-Platform Local IPv4 Enumerator & Deterministic 3-Tier Selector
# ---------------------------------------------------------------------------

def classify_ipv4(ip_str: str) -> str | None:
    """Classify an IPv4 address as RFC1918 LAN (`lan`) or Tailscale CGNAT (`tailscale`)."""
    try:
        ip = ipaddress.IPv4Address(str(ip_str or "").strip())
    except ValueError:
        return None
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_link_local:
        return None
    if any(ip in net for net in PRIVATE_V4):
        return "lan"
    if ip in CGNAT_V4:
        return "tailscale"
    return None


def classify_interface_virtual(
    ifname: str = "",
    description: str = "",
    ip_str: str = "",
    *,
    if_type: int | None = None,
) -> tuple[bool, str]:
    """Identify virtual bridges, VM adapters, proxy TUNs, and Tailscale TUNs."""
    from .peer_transport import is_virtual_bridge_ipv4

    combined = f"{ifname or ''} {description or ''}".strip()
    if ip_str:
        try:
            ip_obj = ipaddress.IPv4Address(str(ip_str).strip())
            if ip_obj in _FAKE_IP_BENCHMARK_NET:
                return True, "fake_ip_tun"
            if ip_obj in CGNAT_V4:
                return True, "tailscale_tun"
        except ValueError:
            pass
    for reason, pat in _VIRTUAL_IFACE_PATTERNS:
        if combined and pat.search(combined):
            return True, reason
    if if_type == _IF_TYPE_LOOPBACK:
        return True, "loopback"
    if if_type == _IF_TYPE_TUNNEL:
        return True, "tunnel"
    if ip_str and is_virtual_bridge_ipv4(ip_str):
        return True, "virtual_bridge_ip"
    return False, ""


def _compute_broadcast_ipv4(ip_str: str, prefixlen: int) -> str:
    try:
        eff_prefix = max(8, min(int(prefixlen), 32))
        net = ipaddress.IPv4Network(f"{ip_str}/{eff_prefix}", strict=False)
        return str(net.broadcast_address)
    except (ValueError, TypeError):
        return ""


def _linux_ioctl_ipv4_interfaces() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if not sys.platform.startswith("linux"):
        return found
    try:
        import fcntl
    except ImportError:
        return found
    SIOCGIFADDR = 0x8915
    SIOCGIFNETMASK = 0x891B
    SIOCGIFFLAGS = 0x8913
    IFF_UP = 0x1
    IFF_LOOPBACK = 0x8
    IFF_RUNNING = 0x40
    try:
        ifaces = socket.if_nameindex()
    except OSError:
        return found
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for _, ifname in ifaces:
                if not ifname or ifname == "lo":
                    continue
                req_name = struct.pack("256s", ifname.encode("utf-8", errors="ignore")[:15])
                try:
                    flags_res = fcntl.ioctl(sock.fileno(), SIOCGIFFLAGS, req_name)
                    flags = struct.unpack("H", flags_res[16:18])[0]
                    if not (flags & IFF_UP) or (flags & IFF_LOOPBACK):
                        continue
                    is_running = bool(flags & IFF_RUNNING)
                except OSError:
                    is_running = True
                try:
                    addr_res = fcntl.ioctl(sock.fileno(), SIOCGIFADDR, req_name)
                    ip_str = socket.inet_ntoa(addr_res[20:24])
                except OSError:
                    continue
                prefixlen = 24
                try:
                    mask_res = fcntl.ioctl(sock.fileno(), SIOCGIFNETMASK, req_name)
                    mask_str = socket.inet_ntoa(mask_res[20:24])
                    prefixlen = ipaddress.IPv4Network(f"0.0.0.0/{mask_str}").prefixlen
                except (OSError, ValueError):
                    prefixlen = 24
                is_virt, virt_reason = classify_interface_virtual(ifname, "", ip_str)
                if not is_virt:
                    sys_dev = Path(f"/sys/class/net/{ifname}/device")
                    sys_br = Path(f"/sys/class/net/{ifname}/bridge")
                    if sys_br.exists():
                        is_virt, virt_reason = True, "linux_bridge"
                    elif Path("/sys/class/net").is_dir() and not sys_dev.exists():
                        if classify_ipv4(ip_str) != "tailscale":
                            is_virt, virt_reason = True, "virtual_netdev"
                kind = classify_ipv4(ip_str)
                if not kind:
                    continue
                found.append({
                    "ip": ip_str,
                    "kind": kind,
                    "interface": ifname,
                    "description": ifname,
                    "prefixlen": prefixlen,
                    "broadcast": _compute_broadcast_ipv4(ip_str, prefixlen) if kind == "lan" else "",
                    "is_virtual": is_virt,
                    "virtual_reason": virt_reason,
                    "metric": 100 if not is_virt else 500,
                    "up": is_running,
                })
    except OSError:
        pass
    return found


def _linux_ioctl_ipv4_addresses() -> set[str]:
    return {item["ip"] for item in _linux_ioctl_ipv4_interfaces() if item.get("ip")}


def _windows_adapter_ipv4_interfaces() -> list[dict[str, Any]]:
    """Read-only zero-dep Windows IPv4 adapter enumeration via iphlpapi.GetAdaptersAddresses."""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import Structure, POINTER, byref, c_char, c_char_p, c_int, c_uint16, c_uint64, c_ulong, c_void_p, c_wchar_p
    except Exception:
        return []

    AF_INET = 2
    GAA_FLAG_SKIP_ANYCAST = 0x0002
    GAA_FLAG_SKIP_MULTICAST = 0x0004
    GAA_FLAG_SKIP_DNS_SERVER = 0x0008
    ERROR_BUFFER_OVERFLOW = 111
    ERROR_SUCCESS = 0
    IF_OPER_STATUS_UP = 1

    class _SOCKADDR_IN(Structure):
        _fields_ = [
            ("sin_family", c_uint16),
            ("sin_port", c_uint16),
            ("sin_addr", c_char * 4),
            ("sin_zero", c_char * 8),
        ]

    class _SOCKET_ADDRESS(Structure):
        _fields_ = [
            ("lpSockaddr", c_void_p),
            ("iSockaddrLength", c_int),
        ]

    class _IP_ADAPTER_UNICAST_ADDRESS_LH(Structure):
        pass

    _IP_ADAPTER_UNICAST_ADDRESS_LH._fields_ = [
        ("Length", c_ulong),
        ("Flags", c_ulong),
        ("Next", POINTER(_IP_ADAPTER_UNICAST_ADDRESS_LH)),
        ("Address", _SOCKET_ADDRESS),
        ("PrefixOrigin", c_int),
        ("SuffixOrigin", c_int),
        ("DadState", c_int),
        ("ValidLifetime", c_ulong),
        ("PreferredLifetime", c_ulong),
        ("LeaseLifetime", c_ulong),
        ("OnLinkPrefixLength", ctypes.c_ubyte),
    ]

    class _IP_ADAPTER_ADDRESSES_LH(Structure):
        pass

    _IP_ADAPTER_ADDRESSES_LH._fields_ = [
        ("Length", c_ulong),
        ("IfIndex", c_ulong),
        ("Next", POINTER(_IP_ADAPTER_ADDRESSES_LH)),
        ("AdapterName", c_char_p),
        ("FirstUnicastAddress", POINTER(_IP_ADAPTER_UNICAST_ADDRESS_LH)),
        ("FirstAnycastAddress", c_void_p),
        ("FirstMulticastAddress", c_void_p),
        ("FirstDnsServerAddress", c_void_p),
        ("DnsSuffix", c_wchar_p),
        ("Description", c_wchar_p),
        ("FriendlyName", c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", c_ulong),
        ("Flags", c_ulong),
        ("Mtu", c_ulong),
        ("IfType", c_ulong),
        ("OperStatus", c_int),
        ("Ipv6IfIndex", c_ulong),
        ("ZoneIndices", c_ulong * 16),
        ("FirstPrefix", c_void_p),
        ("TransmitLinkSpeed", c_uint64),
        ("ReceiveLinkSpeed", c_uint64),
        ("FirstWinsServerAddress", c_void_p),
        ("FirstGatewayAddress", c_void_p),
        ("Ipv4Metric", c_ulong),
        ("Ipv6Metric", c_ulong),
    ]

    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
        fn = iphlpapi.GetAdaptersAddresses
        fn.argtypes = [c_ulong, c_ulong, c_void_p, c_void_p, POINTER(c_ulong)]
        fn.restype = c_ulong
    except Exception:
        return []

    flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER
    buf_len = c_ulong(16384)
    buf = None
    for _ in range(3):
        if buf_len.value > 2 * 1024 * 1024:
            return []
        buf = ctypes.create_string_buffer(buf_len.value)
        ret = fn(AF_INET, flags, None, buf, byref(buf_len))
        if ret == ERROR_SUCCESS:
            break
        if ret != ERROR_BUFFER_OVERFLOW:
            return []
    else:
        return []

    if buf is None:
        return []

    results: list[dict[str, Any]] = []
    seen_ips: set[str] = set()
    try:
        curr = ctypes.cast(buf, POINTER(_IP_ADAPTER_ADDRESSES_LH))
        guard = 0
        while curr and guard < 256:
            guard += 1
            adapter = curr.contents
            oper_up = int(adapter.OperStatus) == IF_OPER_STATUS_UP
            if oper_up:
                friendly = str(adapter.FriendlyName or "").strip()
                desc = str(adapter.Description or "").strip()
                if_type = int(adapter.IfType)
                metric = int(adapter.Ipv4Metric) if adapter.Ipv4Metric else 100
                uni = adapter.FirstUnicastAddress
                u_guard = 0
                while uni and u_guard < 32:
                    u_guard += 1
                    u_obj = uni.contents
                    sa_ptr = u_obj.Address.lpSockaddr
                    if sa_ptr and int(u_obj.Address.iSockaddrLength) >= ctypes.sizeof(_SOCKADDR_IN):
                        sa = ctypes.cast(sa_ptr, POINTER(_SOCKADDR_IN)).contents
                        if int(sa.sin_family) == AF_INET:
                            ip_str = socket.inet_ntoa(bytes(sa.sin_addr))
                            kind = classify_ipv4(ip_str)
                            if kind and ip_str not in seen_ips:
                                seen_ips.add(ip_str)
                                prefixlen = int(u_obj.OnLinkPrefixLength or 24)
                                if not 8 <= prefixlen <= 32:
                                    prefixlen = 24
                                is_virt, virt_reason = classify_interface_virtual(
                                    friendly,
                                    desc,
                                    ip_str,
                                    if_type=if_type,
                                )
                                results.append({
                                    "ip": ip_str,
                                    "kind": kind,
                                    "interface": friendly or desc or f"if-{adapter.IfIndex}",
                                    "description": desc or friendly,
                                    "prefixlen": prefixlen,
                                    "broadcast": _compute_broadcast_ipv4(ip_str, prefixlen) if kind == "lan" else "",
                                    "is_virtual": is_virt,
                                    "virtual_reason": virt_reason,
                                    "metric": metric,
                                    "if_type": if_type,
                                    "up": True,
                                })
                    uni = u_obj.Next
            curr = adapter.Next
    except Exception:
        return results
    return results


def _parse_macos_ifconfig_output(text: str) -> list[dict[str, Any]]:
    """Parse macOS `ifconfig` stdout into structured IPv4 interface records."""
    found: list[dict[str, Any]] = []
    seen_ips: set[str] = set()
    cur_ifname = ""
    cur_up = False
    cur_running = False
    cur_loopback = False
    cur_p2p = False
    header_re = re.compile(r"^([A-Za-z0-9_.:-]+):\s+flags=[0-9a-fA-Fx]+<([^>]*)>")
    inet_re = re.compile(r"^\s+inet\s+(\d{1,3}(?:\.\d{1,3}){3})\b(.*)$")
    netmask_re = re.compile(r"\bnetmask\s+(0[xX][0-9a-fA-F]{1,8}|\d{1,3}(?:\.\d{1,3}){3})")
    bcast_re = re.compile(r"\bbroadcast\s+(\d{1,3}(?:\.\d{1,3}){3})")

    for raw_line in str(text or "").splitlines():
        hm = header_re.match(raw_line)
        if hm:
            cur_ifname = hm.group(1).strip()
            flag_tokens = {tok.strip().upper() for tok in hm.group(2).split(",") if tok.strip()}
            cur_up = "UP" in flag_tokens
            cur_running = "RUNNING" in flag_tokens
            cur_loopback = ("LOOPBACK" in flag_tokens) or bool(re.fullmatch(r"lo\d*", cur_ifname))
            cur_p2p = "POINTOPOINT" in flag_tokens
            continue
        if not cur_ifname or not cur_up or cur_loopback:
            continue
        im = inet_re.match(raw_line)
        if not im:
            continue
        ip_str = im.group(1).strip()
        rest = im.group(2) or ""
        kind = classify_ipv4(ip_str)
        if not kind or ip_str in seen_ips:
            continue
        seen_ips.add(ip_str)
        prefixlen = 24
        mm = netmask_re.search(rest)
        if mm:
            mask_tok = mm.group(1)
            try:
                if mask_tok.lower().startswith("0x"):
                    mask_str = str(ipaddress.IPv4Address(int(mask_tok, 16) & 0xFFFFFFFF))
                else:
                    mask_str = mask_tok
                prefixlen = ipaddress.IPv4Network(f"0.0.0.0/{mask_str}").prefixlen
            except ValueError:
                prefixlen = 24
        broadcast = ""
        if kind == "lan":
            bm = bcast_re.search(rest)
            if bm:
                try:
                    broadcast = str(ipaddress.IPv4Address(bm.group(1)))
                except ValueError:
                    broadcast = ""
            if not broadcast:
                broadcast = _compute_broadcast_ipv4(ip_str, prefixlen)
        is_virt, virt_reason = classify_interface_virtual(
            cur_ifname,
            "",
            ip_str,
            if_type=_IF_TYPE_TUNNEL if cur_p2p else None,
        )
        found.append({
            "ip": ip_str,
            "kind": kind,
            "interface": cur_ifname,
            "description": cur_ifname,
            "prefixlen": prefixlen,
            "broadcast": broadcast,
            "is_virtual": is_virt,
            "virtual_reason": virt_reason,
            "metric": 100 if not is_virt else 500,
            "up": cur_running or cur_up,
        })
    return found


def _macos_getifaddrs_ipv4_interfaces() -> list[dict[str, Any]]:
    """Read-only zero-dep macOS IPv4 interface enumeration via libc `getifaddrs`."""
    if sys.platform != "darwin":
        return []
    try:
        import ctypes
        from ctypes import POINTER, Structure, byref, c_char, c_char_p, c_int, c_uint, c_uint8, c_uint16, c_void_p
    except Exception:
        return []

    AF_INET = 2
    IFF_UP = 0x1
    IFF_BROADCAST = 0x2
    IFF_LOOPBACK = 0x8
    IFF_POINTOPOINT = 0x10
    IFF_RUNNING = 0x40

    # BSD/macOS sockaddr_in starts with 1-byte sin_len + 1-byte sin_family (not 2-byte sin_family).
    class _SOCKADDR_IN_BSD(Structure):
        _fields_ = [
            ("sin_len", c_uint8),
            ("sin_family", c_uint8),
            ("sin_port", c_uint16),
            ("sin_addr", c_char * 4),
            ("sin_zero", c_char * 8),
        ]

    class _IFADDRS(Structure):
        pass

    _IFADDRS._fields_ = [
        ("ifa_next", POINTER(_IFADDRS)),
        ("ifa_name", c_char_p),
        ("ifa_flags", c_uint),
        ("ifa_addr", c_void_p),
        ("ifa_netmask", c_void_p),
        ("ifa_dstaddr", c_void_p),
        ("ifa_data", c_void_p),
    ]

    libc = None
    for lib_name in ("/usr/lib/libSystem.B.dylib", "libc.dylib", None):
        try:
            cand = ctypes.CDLL(lib_name)
            if hasattr(cand, "getifaddrs") and hasattr(cand, "freeifaddrs"):
                libc = cand
                break
        except OSError:
            continue
    if libc is None:
        return []

    try:
        getifaddrs = libc.getifaddrs
        getifaddrs.argtypes = [POINTER(POINTER(_IFADDRS))]
        getifaddrs.restype = c_int
        freeifaddrs = libc.freeifaddrs
        freeifaddrs.argtypes = [POINTER(_IFADDRS)]
        freeifaddrs.restype = None
    except Exception:
        return []

    ifap = POINTER(_IFADDRS)()
    if getifaddrs(byref(ifap)) != 0:
        return []

    found: list[dict[str, Any]] = []
    seen_ips: set[str] = set()
    try:
        curr = ifap
        guard = 0
        while curr and guard < 512:
            guard += 1
            entry = curr.contents
            flags = int(entry.ifa_flags)
            if (flags & IFF_UP) and not (flags & IFF_LOOPBACK) and entry.ifa_addr:
                ifname = (entry.ifa_name or b"").decode("utf-8", errors="ignore").strip()
                if ifname and not re.fullmatch(r"lo\d*", ifname):
                    sa = ctypes.cast(entry.ifa_addr, POINTER(_SOCKADDR_IN_BSD)).contents
                    if int(sa.sin_family) == AF_INET:
                        ip_str = socket.inet_ntoa(bytes(sa.sin_addr))
                        kind = classify_ipv4(ip_str)
                        if kind and ip_str not in seen_ips:
                            seen_ips.add(ip_str)
                            prefixlen = 24
                            if entry.ifa_netmask:
                                try:
                                    mask_sa = ctypes.cast(entry.ifa_netmask, POINTER(_SOCKADDR_IN_BSD)).contents
                                    if int(mask_sa.sin_family) in (AF_INET, 0):
                                        mask_str = socket.inet_ntoa(bytes(mask_sa.sin_addr))
                                        prefixlen = ipaddress.IPv4Network(f"0.0.0.0/{mask_str}").prefixlen
                                except ValueError:
                                    prefixlen = 24
                            broadcast = ""
                            if kind == "lan":
                                if (flags & IFF_BROADCAST) and not (flags & IFF_POINTOPOINT) and entry.ifa_dstaddr:
                                    try:
                                        dst_sa = ctypes.cast(entry.ifa_dstaddr, POINTER(_SOCKADDR_IN_BSD)).contents
                                        if int(dst_sa.sin_family) == AF_INET:
                                            broadcast = socket.inet_ntoa(bytes(dst_sa.sin_addr))
                                    except (OSError, ValueError):
                                        broadcast = ""
                                if not broadcast:
                                    broadcast = _compute_broadcast_ipv4(ip_str, prefixlen)
                            is_p2p = bool(flags & IFF_POINTOPOINT)
                            is_virt, virt_reason = classify_interface_virtual(
                                ifname,
                                "",
                                ip_str,
                                if_type=_IF_TYPE_TUNNEL if is_p2p else None,
                            )
                            found.append({
                                "ip": ip_str,
                                "kind": kind,
                                "interface": ifname,
                                "description": ifname,
                                "prefixlen": prefixlen,
                                "broadcast": broadcast,
                                "is_virtual": is_virt,
                                "virtual_reason": virt_reason,
                                "metric": 100 if not is_virt else 500,
                                "up": bool(flags & IFF_RUNNING) or bool(flags & IFF_UP),
                            })
            curr = entry.ifa_next
    except Exception:
        return found
    finally:
        if ifap:
            try:
                freeifaddrs(ifap)
            except Exception:
                pass
    return found


def _macos_ifconfig_ipv4_interfaces() -> list[dict[str, Any]]:
    """Fallback macOS IPv4 interface enumeration via `/sbin/ifconfig`."""
    if sys.platform != "darwin":
        return []
    ifconfig_bin = "/sbin/ifconfig" if Path("/sbin/ifconfig").is_file() else shutil.which("ifconfig")
    if not ifconfig_bin:
        return []
    try:
        proc = subprocess.run(
            [ifconfig_bin],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return _parse_macos_ifconfig_output(proc.stdout.decode("utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def _macos_ipv4_interfaces() -> list[dict[str, Any]]:
    """Enumerate macOS IPv4 interfaces via `getifaddrs` with `/sbin/ifconfig` fallback."""
    ifaces = _macos_getifaddrs_ipv4_interfaces()
    if ifaces:
        return ifaces
    return _macos_ifconfig_ipv4_interfaces()


def _udp_route_probe_ipv4(targets: tuple[str, ...] = ("10.255.255.255", "100.100.100.100", "192.0.2.1")) -> set[str]:
    found: set[str] = set()
    for target in targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((target, 1))
                found.add(sock.getsockname()[0])
        except OSError:
            continue
    return found


def enumerate_local_network_interfaces() -> list[dict[str, Any]]:
    """Enumerate local IPv4 interfaces with rich metadata (physical LAN first, virtual bridges demoted, Tailscale last)."""
    primary_route_ips = _udp_route_probe_ipv4()
    by_ip: dict[str, dict[str, Any]] = {}

    os_ifaces: list[dict[str, Any]] = []
    if sys.platform == "darwin":
        os_ifaces.extend(_macos_ipv4_interfaces())
    elif os.name == "nt":
        os_ifaces.extend(_windows_adapter_ipv4_interfaces())
    elif sys.platform.startswith("linux"):
        os_ifaces.extend(_linux_ioctl_ipv4_interfaces())

    for entry in os_ifaces:
        ip_str = str(entry.get("ip") or "").strip()
        kind = classify_ipv4(ip_str)
        if not ip_str or not kind:
            continue
        item = dict(entry)
        item["kind"] = kind
        item["is_primary_route"] = ip_str in primary_route_ips
        by_ip[ip_str] = item

    fallback_ips: set[str] = set(primary_route_ips)
    if not os_ifaces and sys.platform.startswith("linux"):
        fallback_ips.update(_linux_ioctl_ipv4_addresses())
    for host_candidate in (socket.gethostname(), ""):
        try:
            for info in socket.getaddrinfo(host_candidate or None, None, socket.AF_INET):
                addr = info[4][0]
                if isinstance(addr, str):
                    fallback_ips.add(addr)
        except OSError:
            pass
    try:
        _, _, ip_list = socket.gethostbyname_ex(socket.gethostname())
        fallback_ips.update(ip_list)
    except OSError:
        pass

    for ip_str in fallback_ips:
        if ip_str in by_ip:
            continue
        kind = classify_ipv4(ip_str)
        if not kind:
            continue
        is_virt, virt_reason = classify_interface_virtual("", "", ip_str)
        by_ip[ip_str] = {
            "ip": ip_str,
            "kind": kind,
            "interface": "",
            "description": "",
            "prefixlen": 24,
            "broadcast": _compute_broadcast_ipv4(ip_str, 24) if kind == "lan" else "",
            "is_virtual": is_virt,
            "virtual_reason": virt_reason,
            "metric": 200 if not is_virt else 600,
            "is_primary_route": ip_str in primary_route_ips,
            "up": True,
        }

    def _iface_rank(item: dict[str, Any]) -> tuple[int, int, int, ipaddress.IPv4Address]:
        ip_str = item["ip"]
        kind = item["kind"]
        is_virt = bool(item.get("is_virtual"))
        metric = int(item.get("metric") or 200)
        if kind != "lan":
            return (3, 1, metric, ipaddress.IPv4Address(ip_str))
        if is_virt:
            return (2, 1, metric, ipaddress.IPv4Address(ip_str))
        if item.get("is_primary_route"):
            return (0, 0, metric, ipaddress.IPv4Address(ip_str))
        return (1, 0, metric, ipaddress.IPv4Address(ip_str))

    ranked = list(by_ip.values())
    ranked.sort(key=_iface_rank)
    return ranked


def enumerate_physical_lan_interfaces() -> list[dict[str, Any]]:
    """Return ONLY real physical LAN interfaces (excluding Docker/WSL/Hyper-V/VM/Proxy/Tailscale TUN)."""
    return [
        item
        for item in enumerate_local_network_interfaces()
        if item.get("kind") == "lan" and not item.get("is_virtual")
    ]


def enumerate_local_ipv4_addresses() -> list[dict[str, Any]]:
    """Enumerate local RFC1918 LAN and Tailscale 100.64.0.0/10 IPv4s with real LAN prioritized over virtual bridges."""
    return enumerate_local_network_interfaces()


def default_peer_port() -> int:
    raw = os.environ.get("AVALON_PEER_PORT", "").strip()
    if raw:
        try:
            val = int(raw)
            if 1 <= val <= 65535:
                return val
        except ValueError:
            pass
    return DEFAULT_PEER_PORT


def enumerate_candidate_endpoints(
    *,
    port: int | None = None,
    scheme: str = "http",
    addresses: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Build prioritized direct candidate endpoints (real LAN first, virtual bridges demoted, then Tailscale)."""
    from .peer_transport import is_virtual_bridge_ipv4

    eff_port = default_peer_port() if port is None else int(port)
    addrs = enumerate_local_ipv4_addresses() if addresses is None else addresses
    out: list[dict[str, Any]] = []
    for item in addrs:
        ip_str = str(item.get("ip") or item.get("host") or "").strip()
        kind = str(item.get("kind") or classify_ipv4(ip_str) or "").strip().lower()
        if not ip_str or kind not in {"lan", "tailscale"}:
            continue
        out.append({
            "kind": kind,
            "host": ip_str,
            "port": eff_port,
            "url": f"{scheme}://{ip_str}:{eff_port}",
        })
    if addresses is not None:
        out = [
            ep
            for _, ep in sorted(
                enumerate(out),
                key=lambda pair: (
                    0 if pair[1]["kind"] == "lan" else 2,
                    1 if (pair[1]["kind"] == "lan" and is_virtual_bridge_ipv4(pair[1]["host"])) else 0,
                    pair[0],
                ),
            )
        ]
    return out


def _b64url_encode_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode_nopad(text: str) -> bytes:
    cleaned = str(text or "").strip()
    if not cleaned or not re.fullmatch(r"[A-Za-z0-9_-]+", cleaned):
        raise ValueError("invalid base64url token")
    pad = "=" * ((4 - len(cleaned) % 4) % 4)
    return base64.urlsafe_b64decode(cleaned + pad)


def encode_pair_key(
    *,
    code: str,
    node_id: str,
    display_name: str,
    ed25519_pub: str,
    eps: list[dict[str, Any]] | None = None,
    rv: str = "",
    exp: int | float,
    agent_card_sha256: str = "",
) -> str:
    """Encode a self-contained `avalon-pair://v1/<base64url(json)>` pairing key."""
    norm_code = e2ee.normalize_room_code(code)
    if not e2ee.is_valid_room_code(norm_code):
        raise Fault(400, "无效的配对码格式")
    clean_node = normalize_node_id(node_id)
    try:
        e2ee.validate_ed25519_pub_hex(ed25519_pub)
    except e2ee.E2EEError as exc:
        raise Fault(400, str(exc)) from None
    try:
        exp_int = _parse_int_strict(exp, field="exp")
    except ValueError:
        raise Fault(400, "无效的过期时间 exp") from None
    if exp_int <= 0:
        raise Fault(400, "无效的过期时间 exp")

    clean_name = _clean_short(display_name, clean_node, limit=80)
    if PRIVATE_MATERIAL.search(clean_name):
        clean_name = clean_node

    clean_eps: list[dict[str, Any]] = []
    for item in (eps or [])[:12]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()[:256]
        host = str(item.get("host") or "").strip()[:128]
        kind = str(item.get("kind") or "lan").strip().lower()[:24]
        if kind not in {"lan", "tailscale"}:
            kind = "lan"
        raw_port = item.get("port")
        if raw_port in (None, ""):
            port = default_peer_port()
            has_explicit_port = False
        else:
            try:
                port = _parse_int_strict(raw_port, field="port")
            except ValueError:
                continue
            has_explicit_port = True
        if not 1 <= port <= 65535:
            continue
        if url:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path not in {"", "/"}
            ):
                continue
            if host and host.lower() != parsed.hostname.lower():
                continue
            url_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if has_explicit_port and parsed.port is not None and port != parsed.port:
                continue
            host = parsed.hostname
            port = url_port
            host_fmt = f"[{host}]" if ":" in host else host
            url = f"{parsed.scheme}://{host_fmt}:{port}"
        elif host:
            host_fmt = f"[{host}]" if ":" in host else host
            url = f"http://{host_fmt}:{port}"
        else:
            continue
        clean_eps.append({"kind": kind, "host": host, "port": port, "url": url})

    clean_rv = ""
    if rv and str(rv).strip():
        from .edge_client import validate_rendezvous_url

        try:
            clean_rv = validate_rendezvous_url(str(rv))
        except ValueError as exc:
            raise Fault(400, str(exc)) from None

    payload: dict[str, Any] = {
        "v": 1,
        "code": norm_code,
        "node_id": clean_node,
        "display_name": clean_name,
        "ed25519_pub": ed25519_pub.strip().lower(),
        "eps": clean_eps,
        "rv": clean_rv,
        "exp": exp_int,
    }
    clean_card_sha = str(agent_card_sha256 or "").strip().lower()
    if clean_card_sha and re.fullmatch(r"[0-9a-f]{64}", clean_card_sha):
        payload["card_sha256"] = clean_card_sha
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return PAIR_KEY_PREFIX + _b64url_encode_nopad(raw)


def decode_pair_key(
    raw_key: str,
    *,
    now: float | None = None,
    check_expiry: bool = True,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """Decode and strictly validate an `avalon-pair://v1/<base64url>` pairing key."""
    from .edge_client import validate_rendezvous_url
    from .peer_transport import classify_peer_ip

    text = str(raw_key or "").strip()
    if not text or len(text) > MAX_PAIR_KEY_CHARS:
        raise Fault(400, "配对钥匙长度或格式无效")
    if not text.lower().startswith(PAIR_KEY_PREFIX):
        raise Fault(400, "配对钥匙须以 avalon-pair://v1/ 开头")
    token = text[len(PAIR_KEY_PREFIX):].strip()
    try:
        raw_bytes = _b64url_decode_nopad(token)
        parsed = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"bad constant {c}")),
        )
    except Exception:
        raise Fault(400, "配对钥匙解码失败，可能被截断或篡改") from None
    if not isinstance(parsed, dict):
        raise Fault(400, "配对钥匙载荷须为 JSON 对象")
    if parsed.get("v") != 1:
        raise Fault(400, f"不支持的配对钥匙版本：{parsed.get('v')!r}")

    try:
        norm_code = e2ee.normalize_room_code(str(parsed.get("code") or ""))
    except e2ee.E2EEError:
        raise Fault(400, "配对钥匙缺少有效配对码") from None
    if not e2ee.is_valid_room_code(norm_code):
        raise Fault(400, "配对钥匙中的配对码格式无效")

    clean_node = normalize_node_id(parsed.get("node_id"))
    ed_pub = str(parsed.get("ed25519_pub") or "").strip().lower()
    try:
        e2ee.validate_ed25519_pub_hex(ed_pub)
    except e2ee.E2EEError:
        raise Fault(400, "配对钥匙中的节点 Ed25519 公钥无效") from None

    try:
        exp_int = _parse_int_strict(parsed.get("exp"), field="exp")
    except ValueError:
        raise Fault(400, "配对钥匙过期时间字段无效") from None
    if exp_int <= 0:
        raise Fault(400, "配对钥匙过期时间字段无效")
    ts = time.time() if now is None else float(now)
    if check_expiry and exp_int <= ts:
        raise Fault(410, "配对钥匙已过期，请在发起端重新生成")

    raw_eps = parsed.get("eps")
    if raw_eps is None:
        raw_eps = []
    if not isinstance(raw_eps, list):
        raise Fault(400, "配对钥匙候选地址格式无效")
    clean_eps: list[dict[str, Any]] = []
    for item in raw_eps[:12]:
        has_explicit_port = False
        if isinstance(item, str):
            url = item.strip()[:256]
            host = ""
            port = default_peer_port()
        elif isinstance(item, dict):
            url = str(item.get("url") or "").strip()[:256]
            host = str(item.get("host") or "").strip()[:128]
            raw_port = item.get("port")
            if raw_port in (None, ""):
                port = default_peer_port()
            else:
                try:
                    port = _parse_int_strict(raw_port, field="port")
                except ValueError:
                    raise Fault(400, "配对钥匙候选地址端口无效") from None
                has_explicit_port = True
        else:
            raise Fault(400, "配对钥匙候选地址条目格式无效")
        if not 1 <= port <= 65535:
            raise Fault(400, "配对钥匙候选地址端口超出范围")
        scheme = "http"
        if url:
            u = urlsplit(url)
            if (
                u.scheme not in {"http", "https"}
                or not u.hostname
                or u.username
                or u.password
                or u.query
                or u.fragment
                or u.path not in {"", "/"}
            ):
                raise Fault(400, "配对钥匙包含非法候选地址")
            if host and host.lower() != u.hostname.lower():
                raise Fault(400, "配对钥匙候选地址 host 与 url 不一致")
            if has_explicit_port and u.port is not None and port != u.port:
                raise Fault(400, "配对钥匙候选地址 port 与 url 不一致")
            scheme = u.scheme
            host = u.hostname
            port = u.port or (443 if scheme == "https" else 80)
        if not host:
            continue
        kind = classify_peer_ip(host, allow_loopback=allow_loopback)
        if kind is None:
            raise Fault(403, f"配对钥匙包含未允许的非私网地址：{host}")
        host_fmt = f"[{host}]" if ":" in host else host
        clean_eps.append({
            "kind": kind,
            "host": host,
            "port": port,
            "url": f"{scheme}://{host_fmt}:{port}",
        })

    raw_rv = str(parsed.get("rv") or "").strip()
    clean_rv = ""
    if raw_rv:
        try:
            clean_rv = validate_rendezvous_url(
                raw_rv,
                allow_insecure_http=False,
                allow_loopback=allow_loopback,
            )
        except ValueError as exc:
            raise Fault(400, f"配对钥匙中继地址无效：{exc}") from None

    display_name = _clean_short(parsed.get("display_name"), clean_node, limit=80)
    if PRIVATE_MATERIAL.search(display_name):
        display_name = clean_node

    out: dict[str, Any] = {
        "v": 1,
        "code": norm_code,
        "node_id": clean_node,
        "display_name": display_name,
        "ed25519_pub": ed_pub,
        "eps": clean_eps,
        "rv": clean_rv,
        "exp": exp_int,
    }
    raw_card_sha = str(parsed.get("card_sha256") or "").strip().lower()
    if raw_card_sha and re.fullmatch(r"[0-9a-f]{64}", raw_card_sha):
        out["card_sha256"] = raw_card_sha
    return out


def _find_tailscale_cli() -> str | None:
    from .tailscale_auto import find_tailscale_cli

    platform_name = "posix" if sys.platform == "darwin" else os.name
    return find_tailscale_cli(
        platform_name=platform_name,
        which_fn=shutil.which,
        is_file_fn=lambda p: Path(p).is_file(),
    )


def parse_tailscale_status_json(
    parsed: dict[str, Any],
    *,
    peer_ips: set[str] | None = None,
) -> dict[str, Any]:
    """Parse `tailscale status --json` into sanitized P2P vs PeerRelay vs DERP telemetry."""
    if not isinstance(parsed, dict):
        return {
            "running": False,
            "online": False,
            "backend_state": "Unknown",
            "ip": "",
            "self_ip": "",
            "dns_name": "",
            "relay_mode": "none",
            "derp_region": "",
            "peers": [],
        }

    backend_state = str(parsed.get("BackendState") or "").strip() or "Unknown"
    self_info = parsed.get("Self") if isinstance(parsed.get("Self"), dict) else {}
    ips = self_info.get("TailscaleIPs")
    if not isinstance(ips, list):
        ips = parsed.get("TailscaleIPs") if isinstance(parsed.get("TailscaleIPs"), list) else []
    ts_ip = ""
    for raw_ip in ips:
        if classify_ipv4(str(raw_ip)) == "tailscale":
            ts_ip = str(raw_ip).strip()
            break
    raw_dns = str(self_info.get("DNSName") or "").strip().rstrip(".")
    dns_name = ""
    if raw_dns and not PRIVATE_MATERIAL.search(raw_dns):
        dns_name = raw_dns[:120]

    self_relay = str(self_info.get("Relay") or "").strip().lower()[:16]
    online = (backend_state.lower() == "running" and bool(ts_ip)) or bool(self_info.get("Online") and ts_ip)
    running = backend_state.lower() == "running"

    raw_peers = parsed.get("Peer")
    peers_out: list[dict[str, Any]] = []
    active_modes: list[str] = []
    active_derp = ""
    if isinstance(raw_peers, dict):
        for _, p_obj in list(raw_peers.items())[:128]:
            if not isinstance(p_obj, dict):
                continue
            p_ips = p_obj.get("TailscaleIPs") if isinstance(p_obj.get("TailscaleIPs"), list) else []
            p_ts_ip = ""
            for cand_ip in p_ips:
                if classify_ipv4(str(cand_ip)) == "tailscale":
                    p_ts_ip = str(cand_ip).strip()
                    break
            if peer_ips and p_ts_ip and p_ts_ip not in peer_ips:
                continue
            cur_addr = str(p_obj.get("CurAddr") or "").strip()
            peer_relay = str(p_obj.get("PeerRelay") or "").strip()
            relay_code = str(p_obj.get("Relay") or "").strip().lower()[:16]
            p_online = bool(p_obj.get("Online"))
            p_active = bool(p_obj.get("Active"))
            if cur_addr:
                p_mode = "p2p"
            elif peer_relay:
                p_mode = "peer_relay"
            elif relay_code and (p_active or p_online):
                p_mode = "derp"
            else:
                p_mode = "idle"
            raw_host = str(p_obj.get("HostName") or "").strip()
            if PRIVATE_MATERIAL.search(raw_host):
                raw_host = ""
            peers_out.append({
                "tailscale_ip": p_ts_ip,
                "host_name": raw_host[:64],
                "online": p_online,
                "active": p_active,
                "relay_mode": p_mode,
                "derp_region": relay_code,
                "has_direct_addr": bool(cur_addr),
            })
            if p_active or (p_online and p_mode in {"p2p", "peer_relay", "derp"}):
                active_modes.append(p_mode)
                if p_mode == "derp" and relay_code and not active_derp:
                    active_derp = relay_code

    if "p2p" in active_modes:
        overall_relay_mode = "p2p"
    elif "peer_relay" in active_modes:
        overall_relay_mode = "peer_relay"
    elif "derp" in active_modes:
        overall_relay_mode = "derp"
    elif online and self_relay:
        overall_relay_mode = "derp"
    else:
        overall_relay_mode = "none"

    return {
        "running": running,
        "online": online,
        "backend_state": backend_state,
        "ip": ts_ip,
        "self_ip": ts_ip,
        "dns_name": dns_name,
        "relay_mode": overall_relay_mode,
        "derp_region": active_derp or self_relay,
        "peers": peers_out,
    }


def _tailscale_guide_hint(*, installed: bool, running: bool, backend_state: str, relay_mode: str, derp_region: str) -> str:
    if not installed:
        return "未安装 Tailscale：安装并登录 Tailscale（或自建 Headscale）即可在跨网络/公网环境下获得自动穿透直连。"
    low_state = str(backend_state or "").strip().lower()
    if low_state == "needslogin":
        return "Tailscale 已安装但尚未登录：请打开 Tailscale 客户端或执行 `tailscale up` 完成登录授权。"
    if not running or low_state == "stopped":
        return "Tailscale 服务当前未运行：请启动 Tailscale 客户端或在系统服务中重新启用。"
    if relay_mode == "derp":
        region_tag = f"（区域 {derp_region}）" if derp_region else ""
        return f"Tailscale 已在线，但当前经由 DERP 中继{region_tag}转发：如延迟偏高，请检查路由器 UDP 放行或关闭对称 NAT。"
    if relay_mode == "peer_relay":
        return "Tailscale 当前通过 Peer Relay 节点中继通信，连通正常。"
    if relay_mode == "p2p":
        return "Tailscale 已建立端到端 P2P 直连，跨网传输处于最佳状态。"
    return "Tailscale 已在线就绪，可自动用于跨网络对等直连。"


def probe_tailscale_status(*, timeout: float = 1.2, peer_ips: set[str] | None = None) -> dict[str, Any]:
    """Read-only bounded probe of local Tailscale status (`tailscale status --json` with socket fallback)."""
    # Resolve via node_federation if monkeypatched in tests!
    from . import node_federation as _nf

    cli = _nf._find_tailscale_cli()
    installed = bool(cli)
    online = False
    running = False
    backend_state = "NotInstalled" if not installed else "Unknown"
    ts_ip = ""
    dns_name = ""
    relay_mode = "none"
    derp_region = ""
    peers_out: list[dict[str, Any]] = []

    if cli:
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "timeout": max(0.2, min(float(timeout), 1.5)),
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = windows_creationflags()
        try:
            proc = subprocess.run([cli, "status", "--json"], **popen_kwargs)
            if proc.returncode == 0 and proc.stdout:
                parsed = json.loads(proc.stdout.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    info = parse_tailscale_status_json(parsed, peer_ips=peer_ips)
                    running = bool(info["running"])
                    online = bool(info["online"])
                    backend_state = str(info["backend_state"])
                    ts_ip = str(info["ip"])
                    dns_name = str(info["dns_name"])
                    relay_mode = str(info["relay_mode"])
                    derp_region = str(info["derp_region"])
                    peers_out = list(info["peers"])
        except Exception:
            pass

    if not ts_ip:
        for item in _nf.enumerate_local_ipv4_addresses():
            if item.get("kind") == "tailscale":
                ts_ip = str(item.get("ip") or "")
                if ts_ip:
                    online = True
                    running = True
                    if backend_state in {"NotInstalled", "Unknown"}:
                        backend_state = "Running"
                    break

    return {
        "installed": installed,
        "running": running,
        "online": online,
        "backend_state": backend_state,
        "ip": ts_ip,
        "self_ip": ts_ip,
        "dns_name": dns_name,
        "relay_mode": relay_mode,
        "derp_region": derp_region,
        "peers": peers_out,
        "guide_hint_zh": _tailscale_guide_hint(
            installed=installed,
            running=running,
            backend_state=backend_state,
            relay_mode=relay_mode,
            derp_region=derp_region,
        ),
    }


def probe_network_readiness(
    server: Any = None,
    *,
    state_dir: str | Path | None = None,
    tailscale_timeout: float = 1.2,
) -> dict[str, Any]:
    """Return full local network/Tailscale/peer-endpoint/relay readiness snapshot for `/api/nodes/network`."""
    from .edge_client import edge_status, read_edge_config
    from . import node_federation as _nf

    state = Path(state_dir) if state_dir is not None else (Path(server.state) if server is not None else None)
    addrs = _nf.enumerate_local_ipv4_addresses()
    lan_ips = [item["ip"] for item in addrs if item.get("kind") == "lan"]
    ts_info = _nf.probe_tailscale_status(timeout=tailscale_timeout)
    if ts_info["ip"] and not any(item.get("ip") == ts_info["ip"] for item in addrs):
        addrs = [*addrs, {"ip": ts_info["ip"], "kind": "tailscale"}]

    peer_srv = getattr(server, "peer_server", None) if server is not None else None
    peer_server_running = bool(peer_srv is not None and getattr(peer_srv, "running", False))
    peer_port = int(peer_srv.server_port) if (peer_srv is not None and getattr(peer_srv, "server_port", 0)) else default_peer_port()

    udp_svc = getattr(server, "lan_discovery", None) if server is not None else None
    udp_discovery_running = bool(udp_svc is not None and getattr(udp_svc, "running", False))

    override_eps = getattr(server, "candidate_endpoints_override", None) if server is not None else None
    if isinstance(override_eps, list):
        candidate_endpoints = list(override_eps)
    else:
        candidate_endpoints = enumerate_candidate_endpoints(port=peer_port, scheme="http", addresses=addrs)

    edge_cfg = read_edge_config(state)
    edge_st = edge_status(state)
    rv_worker = getattr(server, "rendezvous_worker", None) if server is not None else None
    rv_connected = bool(
        (rv_worker is not None and getattr(rv_worker, "connected", False))
        or edge_st.get("connected")
    )

    lan_ready = bool(lan_ips) and (peer_server_running if server is not None else True)
    return {
        "ok": True,
        "lan_ready": lan_ready,
        "lan_ips": lan_ips,
        "peer_port": peer_port,
        "peer_server_running": peer_server_running,
        "udp_discovery_running": udp_discovery_running,
        "tailscale": ts_info,
        "relay_profile": edge_cfg["relay_profile"],
        "official_rendezvous_url": edge_cfg["official_rendezvous_url"],
        "official_rendezvous_available": bool(edge_cfg["official_rendezvous_available"]),
        "rendezvous_url": edge_cfg["rendezvous_url"],
        "rendezvous_connected": rv_connected,
        "candidate_endpoints": candidate_endpoints,
    }


def _is_safe_direct_probe_host(host: str, *, allow_loopback: bool = False) -> bool:
    from .peer_transport import classify_peer_ip

    return classify_peer_ip(host, allow_loopback=allow_loopback) in {"lan", "tailscale"}


def default_probe_endpoint(
    endpoint: dict[str, Any],
    timeout: float,
    *,
    ca_file: str | Path | None = None,
    allow_loopback: bool = False,
) -> bool:
    """Bounded reachability probe for a candidate direct endpoint (blocks host/url mismatch & SSRF)."""
    if not isinstance(endpoint, dict):
        return False
    url = str(endpoint.get("url") or "").strip()
    host = str(endpoint.get("host") or "").strip()
    raw_port = endpoint.get("port")
    has_explicit_port = False
    if raw_port in (None, ""):
        port = 0
    else:
        try:
            port = _parse_int_strict(raw_port, field="port")
        except ValueError:
            return False
        has_explicit_port = True
    scheme = "http"
    if url:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            return False
        if host and host.lower() != parsed.hostname.lower():
            return False
        url_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if has_explicit_port and parsed.port is not None and port != parsed.port:
            return False
        scheme = parsed.scheme
        host = parsed.hostname
        port = url_port
    if not host or not 1 <= port <= 65535:
        return False
    if not _is_safe_direct_probe_host(host, allow_loopback=allow_loopback):
        return False

    try:
        timeout_s = max(0.05, _parse_float_strict(timeout, field="timeout"))
    except ValueError:
        return False
    host_fmt = f"[{host}]" if ":" in host else host
    base_url = f"{scheme}://{host_fmt}:{port}"
    if scheme == "http" or (scheme == "https" and ca_file and Path(ca_file).is_file()):
        handlers: list[Any] = [urlrequest.ProxyHandler({}), NoRedirect()]
        if scheme == "https" and ca_file:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_verify_locations(cafile=str(ca_file))
            handlers.append(urlrequest.HTTPSHandler(context=ctx))
        opener = urlrequest.build_opener(*handlers)
        for probe_path in ("/peer/healthz", "/healthz"):
            req = urlrequest.Request(base_url + probe_path, method="GET", headers={"Accept": "application/json"})
            try:
                with opener.open(req, timeout=timeout_s) as resp:
                    if 200 <= resp.status < 300:
                        return True
            except urlerror.HTTPError as exc:
                exc.close()
                if exc.code == 404:
                    continue
                return False
            except Exception:
                return False
        return False

    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def select_best_transport(
    candidate_endpoints: list[dict[str, Any]] | None,
    *,
    rendezvous_url: str = "",
    lan_timeout: float = LAN_PROBE_TIMEOUT,
    tailscale_timeout: float = TAILSCALE_PROBE_TIMEOUT,
    probe_fn: Callable[[dict[str, Any], float], bool] | None = None,
    ca_file: str | Path | None = None,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """Deterministic 3-tier path selector: LAN direct (~1.5s) -> Tailscale direct (~2.0s) -> E2EE blind relay."""
    eps = [ep for ep in (candidate_endpoints or []) if isinstance(ep, dict)]
    lan_eps: list[dict[str, Any]] = []
    ts_eps: list[dict[str, Any]] = []

    from .peer_transport import classify_peer_ip

    for ep in eps:
        raw_url = str(ep.get("url") or "").strip()
        raw_host = str(ep.get("host") or "").strip()
        eff_host = raw_host
        if raw_url:
            u = urlsplit(raw_url)
            if (
                u.scheme not in {"http", "https"}
                or not u.hostname
                or u.username
                or u.password
                or u.query
                or u.fragment
                or u.path not in {"", "/"}
            ):
                continue
            if raw_host and raw_host.lower() != u.hostname.lower():
                continue
            eff_host = u.hostname
        if not eff_host:
            continue
        inferred = classify_peer_ip(eff_host, allow_loopback=allow_loopback)
        if inferred == "lan":
            lan_eps.append(ep)
        elif inferred == "tailscale":
            ts_eps.append(ep)

    def _run_probe(ep: dict[str, Any], timeout_s: float) -> bool:
        if probe_fn is not None:
            return bool(probe_fn(ep, timeout_s))
        return default_probe_endpoint(ep, timeout_s, ca_file=ca_file, allow_loopback=allow_loopback)

    attempts: list[dict[str, Any]] = []
    probed_at = timestamp()

    for ep in lan_eps:
        ok = _run_probe(ep, lan_timeout)
        attempts.append({"tier": TRANSPORT_LAN_DIRECT, "url": ep.get("url") or ep.get("host"), "timeout": lan_timeout, "ok": ok})
        if ok:
            return {
                "active_transport": TRANSPORT_LAN_DIRECT,
                "selected_endpoint": ep,
                "probed_at": probed_at,
                "attempts": attempts,
            }

    for ep in ts_eps:
        ok = _run_probe(ep, tailscale_timeout)
        attempts.append({"tier": TRANSPORT_TAILSCALE_DIRECT, "url": ep.get("url") or ep.get("host"), "timeout": tailscale_timeout, "ok": ok})
        if ok:
            return {
                "active_transport": TRANSPORT_TAILSCALE_DIRECT,
                "selected_endpoint": ep,
                "probed_at": probed_at,
                "attempts": attempts,
            }

    clean_rv = str(rendezvous_url or "").strip().rstrip("/")
    if clean_rv:
        attempts.append({"tier": TRANSPORT_E2EE_RELAY, "url": clean_rv, "ok": True})
        return {
            "active_transport": TRANSPORT_E2EE_RELAY,
            "selected_endpoint": {"kind": TRANSPORT_E2EE_RELAY, "url": clean_rv},
            "probed_at": probed_at,
            "attempts": attempts,
        }

    return {
        "active_transport": "",
        "selected_endpoint": None,
        "probed_at": probed_at,
        "attempts": attempts,
    }


def probe_and_upgrade_peers(
    fed_store: Any,
    *,
    rendezvous_client: Any = None,
    peer_node_id: str | None = None,
    probe_fn: Callable[[dict[str, Any], float], bool] | None = None,
    lan_timeout: float = LAN_PROBE_TIMEOUT,
    tailscale_timeout: float = TAILSCALE_PROBE_TIMEOUT,
    allow_loopback: bool = False,
) -> dict[str, dict[str, Any]]:
    """Refresh peer endpoints via `/rendezvous/resolve` and attempt direct-path upgrade (LAN -> Tailscale -> E2EE)."""
    from .edge_client import EDGE_CONFIG_FILE, read_edge_config
    from .peer_transport import _sanitize_endpoints_list

    cfg_path = fed_store.state_dir / EDGE_CONFIG_FILE
    edge_cfg = read_edge_config(fed_store.state_dir)
    is_explicit_direct_only = (
        rendezvous_client is None
        and cfg_path.is_file()
        and edge_cfg.get("relay_profile") == "direct_only"
    )
    targets = (
        [n for n in [fed_store.get_node(peer_node_id)] if n is not None]
        if peer_node_id
        else [n for n in fed_store.list_nodes() if n.role != "hub"]
    )
    results: dict[str, dict[str, Any]] = {}
    for node in targets:
        if node.revoked_at:
            continue
        eps = _sanitize_endpoints_list(list(node.candidate_endpoints), allow_loopback=allow_loopback)
        rv_url = "" if is_explicit_direct_only else node.rendezvous_url
        if rendezvous_client is not None:
            rv_url = rv_url or getattr(rendezvous_client, "rendezvous_url", "")
            try:
                resolved = rendezvous_client.resolve(
                    node.node_id,
                    expected_ed25519_pub=node.peer_ed25519_pub or None,
                )
                if isinstance(resolved.get("endpoints"), list):
                    eps = _sanitize_endpoints_list(resolved["endpoints"], allow_loopback=allow_loopback)
            except Exception:
                pass
        choice = select_best_transport(
            eps,
            rendezvous_url=rv_url,
            lan_timeout=lan_timeout,
            tailscale_timeout=tailscale_timeout,
            probe_fn=probe_fn,
            allow_loopback=allow_loopback,
        )
        fed_store.update_node_transport(
            node.node_id,
            choice["active_transport"],
            candidate_endpoints=eps,
            last_probe_at=choice["probed_at"],
            rendezvous_url=rv_url,
        )
        results[node.node_id] = choice
    return results


__all__ = [
    "FORBIDDEN_LOOPBACK_PORTS",
    "_FAKE_IP_BENCHMARK_NET",
    "_IF_TYPE_ETHERNET",
    "_IF_TYPE_LOOPBACK",
    "_IF_TYPE_TUNNEL",
    "_IF_TYPE_WIFI",
    "_VIRTUAL_IFACE_PATTERNS",
    "_b64url_decode_nopad",
    "_b64url_encode_nopad",
    "_compute_broadcast_ipv4",
    "_find_tailscale_cli",
    "_is_safe_direct_probe_host",
    "_linux_ioctl_ipv4_addresses",
    "_linux_ioctl_ipv4_interfaces",
    "_tailscale_guide_hint",
    "_udp_route_probe_ipv4",
    "_windows_adapter_ipv4_interfaces",
    "classify_interface_virtual",
    "classify_ipv4",
    "decode_pair_key",
    "default_peer_port",
    "default_probe_endpoint",
    "encode_pair_key",
    "enumerate_candidate_endpoints",
    "enumerate_local_ipv4_addresses",
    "enumerate_local_network_interfaces",
    "enumerate_physical_lan_interfaces",
    "parse_tailscale_status_json",
    "probe_and_upgrade_peers",
    "probe_network_readiness",
    "probe_tailscale_status",
    "select_best_transport",
    "validate_external_host_ssrf",
]
