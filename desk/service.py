"""Run the local relay and its selected outbound workers, optionally under systemd --user, launchd, or Windows Task Scheduler."""
import argparse
from contextlib import closing
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

from .admin import ensure_saber_identity, init
from .auto_discovery import ACTOR_ID_RE, LEGACY_JOURNALS, WORKER_CLI_SPECS, journal_path_for_actor, sync_discovered_agents
from .fs_compat import (
    ProcessJobObject,
    atomic_replace,
    atomic_write_text,
    default_python_executable,
    ensure_headless_stdio,
    ensure_private_dir,
    macos_extra_search_dirs,
    private_tempdir,
    resolve_venv_python,
    terminate_process_tree,
    windows_creationflags,
)
from .node_federation import normalize_form_id, normalize_node_id
from .runtime import OwnerBusy, owner_file
from .sqlite_compat import configure_connection
from .store import Fault
from .worker import ADAPTERS

ROOT = Path(__file__).resolve().parents[1]
UNIT = "relaydesk.service"
LAUNCHD_LABEL = "org.avalon.relaydesk"
_LAUNCHD_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
SERVICE_LOG_MAX_BYTES = 5 * 1024 * 1024
SERVICE_LOG_BACKUPS = 3
HEALTHY_UPTIME_SECONDS = 60.0
BASE_BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 60.0
CIRCUIT_BREAKER_THRESHOLD = 10
CIRCUIT_COOLDOWN_SECONDS = 300.0


def command(module, *args):
    return [sys.executable, "-X", "utf8", "-m", module, *map(str, args)]


def resolve_saber_python(saber_python=None, *, root=ROOT):
    """Resolve Saber sidecar interpreter: explicit --saber-python -> .saber-venv -> current sys.executable."""
    if saber_python:
        return Path(os.path.abspath(str(saber_python)))
    venv_py = resolve_venv_python(root, ".saber-venv")
    if venv_py is not None and venv_py.is_file():
        return venv_py
    return Path(sys.executable)


def ensure_saber_state(args):
    """Idempotently initialize state and ensure Saber identity/token when --saber is enabled (never rotates live tokens)."""
    state = init(args.state)
    if getattr(args, "saber", False):
        saber_form = normalize_form_id(getattr(args, "saber_form", "knight"), default="knight")
        ensure_saber_identity(state, form_id=saber_form)
    return state


def _normalize_model_gateway_host(raw_host) -> str:
    """Validate and normalize `--model-gateway-host` (defaults to 127.0.0.1)."""
    if raw_host is None:
        return "127.0.0.1"
    host = str(raw_host).strip()
    if (
        not host
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in host)
        or any(ch in host for ch in ("/", "\\", "@", "?", "#"))
    ):
        raise ValueError("模型网关监听地址无效")
    if host.lower() == "localhost":
        return "localhost"
    unbracketed = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        return str(ipaddress.ip_address(unbracketed))
    except ValueError:
        raise ValueError("模型网关监听地址必须为有效 IP 地址或 localhost") from None


def _gateway_connect_host(bind_host) -> str:
    """Resolve the local URL host used by Saber when connecting to the supervised gateway."""
    host = _normalize_model_gateway_host(bind_host)
    if host in {"0.0.0.0", "127.0.0.1", "localhost"}:
        return "127.0.0.1"
    if host in {"::", "::1"}:
        return "[::1]"
    return f"[{host}]" if ":" in host else host


def _configured_gateway_host(config_path) -> str | None:
    """Best-effort read of `host` from gateway.json so Saber connects cleanly when --model-gateway-host is omitted."""
    if not config_path:
        return None
    try:
        path = Path(config_path)
        if not path.is_file():
            return None
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            raw = parsed.get("host")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    except (OSError, ValueError, TypeError):
        pass
    return None


def catalog_spec(value):
    actor, separator, path = value.partition("=")
    if not separator or not actor or not path:
        raise argparse.ArgumentTypeError("按 ID=FILE 指定本机身份目录表")
    try:
        return actor, Path(path).resolve(strict=True)
    except OSError:
        raise argparse.ArgumentTypeError("身份专用目录表不存在") from None


def _known_local_worker_actors(state):
    allowed = set(LEGACY_JOURNALS.keys())
    for spec in WORKER_CLI_SPECS:
        allowed.add(spec["default_actor"])
        allowed.add(spec["fallback_actor"])
    id_path = Path(state) / "identities.json"
    if id_path.is_file():
        try:
            import json
            raw = json.loads(id_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for actor_id, info in raw.items():
                    if isinstance(info, dict) and info.get("role") == "agent" and not info.get("archived"):
                        allowed.add(actor_id)
        except (OSError, ValueError):
            pass
    return allowed


def components(args):
    result = {}
    url = f"http://127.0.0.1:{args.port}"
    catalogs = dict(args.worker_catalog)
    if len(catalogs) != len(args.worker_catalog):
        raise ValueError("同一身份只能指定一个目录表")
    explicit_workers = list(args.worker or [])
    if not explicit_workers and not getattr(args, "auto_discover_agents", False):
        explicit_workers = ["backend=codex", "expert=hermes"]
    known_actors = _known_local_worker_actors(args.state)
    configured_adapters = set()
    for spec in explicit_workers:
        actor, separator, adapter = spec.partition("=")
        if (not separator or not ACTOR_ID_RE.fullmatch(actor)
                or actor not in known_actors or actor in result or adapter not in ADAPTERS):
            raise ValueError("请给每个本机身份指定唯一的 backend=、expert=、antigravity= 或已登记的本机身份适配器。")
        configured_adapters.add(adapter)
        result[actor] = command("desk.worker", "--agent", actor, "--adapter", adapter, "--url", url,
                                "--token-file", args.state / "tokens" / actor, "--catalog", catalogs.get(actor, args.catalog),
                                "--journal", journal_path_for_actor(args.state, actor))
    if getattr(args, "auto_discover_agents", False):
        is_render_only = getattr(args, "operation", "run") in ("unit", "render-launchd")
        discovered = sync_discovered_agents(
            args.state,
            args.catalog,
            use_cache=False,
            register_identities=(not is_render_only),
        )
        for actor, adapter in discovered.get("worker_specs", ()):
            if actor in result or adapter in configured_adapters:
                continue
            token_file = args.state / "tokens" / actor
            if not is_render_only and not token_file.is_file():
                continue
            configured_adapters.add(adapter)
            result[actor] = command("desk.worker", "--agent", actor, "--adapter", adapter, "--url", url,
                                    "--token-file", token_file, "--catalog", catalogs.get(actor, args.catalog),
                                    "--journal", journal_path_for_actor(args.state, actor))
    if catalogs.keys() - result.keys():
        raise ValueError("专用目录表须对应本次启动的 worker")
    if args.feishu_config:
        result["feishu"] = command("desk.feishu", "--config", args.feishu_config,
                                   "--state", args.state, "--relay-port", args.port)
    if getattr(args, "mobile_config", None):
        result["mobile"] = command("desk.mobile", "--state", args.state, "--config", args.mobile_config,
                                   "--relay-port", args.port)
    if getattr(args, "model_gateway_config", None):
        gw_port = getattr(args, "model_gateway_port", 8771)
        if type(gw_port) is not int or gw_port == args.port or not 1 <= gw_port <= 65535:
            raise ValueError("模型网关需要独立的有效端口")
        raw_gw_host = getattr(args, "model_gateway_host", None)
        gw_args = [
            "--config", args.model_gateway_config,
            "--port", gw_port,
        ]
        if raw_gw_host is not None:
            gw_host = _normalize_model_gateway_host(raw_gw_host)
            gw_args.extend(["--host", gw_host])
        if getattr(args, "model_gateway_allow_private_network", False):
            gw_args.append("--allow-private-network")
        result["model-gateway"] = command("desk.model_gateway", *gw_args)
    mcp_http_port = getattr(args, "mcp_http_port", None)
    if mcp_http_port is not None:
        if (type(mcp_http_port) is not int or not 1 <= mcp_http_port <= 65535
                or mcp_http_port == args.port
                or (getattr(args, "model_gateway_config", None) and mcp_http_port == args.model_gateway_port)):
            raise ValueError("MCP HTTP 服务需要独立的有效端口")
        result["mcp-http"] = command(
            "desk.handoff_mcp", "serve-http",
            "--relay-url", url, "--host", "127.0.0.1", "--port", mcp_http_port,
            "--state", args.state,
        )
    if "mobile" in result:
        result["mobile"].extend(_endpoint_flags(result))
    try:
        saber_form = normalize_form_id(getattr(args, "saber_form", "knight"), default="knight")
    except Fault as exc:
        raise ValueError(str(exc)) from None
    node_id = str(getattr(args, "node_id", "") or "").strip()
    if node_id:
        node_id = normalize_node_id(node_id)
    node_name = str(getattr(args, "node_name", "") or "").strip()
    role_title = str(getattr(args, "role_title", None) or os.environ.get("AVALON_ROLE_TITLE", "")).strip()
    visual_preset = str(getattr(args, "visual_preset", None) or os.environ.get("AVALON_VISUAL_PRESET", "")).strip()
    personas_candidate = Path(args.state) / "personas.json"
    if not personas_candidate.is_file() and (ROOT / "avalon-personas.json").is_file():
        personas_candidate = ROOT / "avalon-personas.json"
    saber_port = getattr(args, "saber_port", 8779)
    if getattr(args, "saber", False):
        used_ports = {args.port}
        if getattr(args, "model_gateway_config", None):
            used_ports.add(args.model_gateway_port)
        if mcp_http_port is not None:
            used_ports.add(mcp_http_port)
        if type(saber_port) is not int or not 1 <= saber_port <= 65535 or saber_port in used_ports:
            raise ValueError("Saber Sidecar 需要独立的有效端口")
        saber_py = resolve_saber_python(getattr(args, "saber_python", None))
        saber_cmd = [
            str(saber_py), "-X", "utf8", "-m", "saber_agent",
            "--state", str(args.state),
            "--relay-url", url,
            "--port", str(saber_port),
            "--form", saber_form,
        ]
        if node_id:
            saber_cmd.extend(["--node-id", node_id])
        if node_name:
            saber_cmd.extend(["--node-name", node_name])
        if role_title:
            saber_cmd.extend(["--role-title", role_title])
        if visual_preset:
            saber_cmd.extend(["--visual-preset", visual_preset])
        if personas_candidate.is_file():
            saber_cmd.extend(["--persona-file", str(personas_candidate)])
        if mcp_http_port is not None:
            saber_cmd.extend(["--enable-mcp", "--mcp-url", f"http://127.0.0.1:{mcp_http_port}/mcp"])
        if getattr(args, "model_gateway_config", None):
            raw_gw_host = getattr(args, "model_gateway_host", None)
            if raw_gw_host is not None:
                gw_connect_host = _gateway_connect_host(raw_gw_host)
            else:
                cfg_host = _configured_gateway_host(args.model_gateway_config)
                try:
                    gw_connect_host = _gateway_connect_host(cfg_host)
                except ValueError:
                    gw_connect_host = "127.0.0.1"
            saber_cmd.extend(["--gateway-url", f"http://{gw_connect_host}:{args.model_gateway_port}/v1"])
        result["saber"] = saber_cmd
    if getattr(args, "hub_link", None):
        hub_cmd = command(
            "desk.node_federation", "run-spoke",
            "--config", args.hub_link,
            "--state", args.state,
            "--form", saber_form,
            "--local-relay-url", url,
            "--local-saber-url", f"http://127.0.0.1:{saber_port}",
        )
        if node_id:
            hub_cmd.extend(["--node-id", node_id])
        if node_name:
            hub_cmd.extend(["--node-name", node_name])
        if role_title:
            hub_cmd.extend(["--role-title", role_title])
        if visual_preset:
            hub_cmd.extend(["--visual-preset", visual_preset])
        if personas_candidate.is_file():
            hub_cmd.extend(["--persona-file", str(personas_candidate)])
        result["node-federation"] = hub_cmd
    edge_config = getattr(args, "edge_config", None)
    rendezvous_url = str(getattr(args, "rendezvous_url", None) or "").strip()
    if edge_config or rendezvous_url:
        if rendezvous_url:
            from .edge_client import validate_rendezvous_url

            rendezvous_url = validate_rendezvous_url(rendezvous_url)
        edge_cmd = command("desk.edge_client", "--state", args.state)
        if edge_config:
            edge_cmd.extend(["--edge-config", str(edge_config)])
        if rendezvous_url:
            edge_cmd.extend(["--rendezvous-url", rendezvous_url])
        if node_id:
            edge_cmd.extend(["--node-id", node_id])
        result["edge-client"] = edge_cmd
    if args.pair:
        result["pair"] = command("desk.pair", "serve", "--state", args.state)
    from .cloud_host import check_paths, device_dir, overlap
    boxes = []
    for actor, path in getattr(args, "cloud_mailbox", []):
        home = device_dir(args.state, actor)
        label = "mailbox-" + actor
        if not args.pair or label in result or any(overlap(path, other) for other in boxes):
            raise ValueError("每位邮箱成员需要独立目录、唯一身份和 --pair")
        check_paths(path, args.state)
        if not (home / "connection/ca.pem").is_file() or not (home / "device.json").is_file():
            raise ValueError(f"请先通过 desk.cloud_host enroll 配对 {actor}")
        boxes.append(path)
        result[label] = command("desk.pair_client", "run", "--watch", "--adapter", "mailbox",
                                "--expect-agent", actor, "--mailbox", path,
                                "--home", home, "--package", home / "connection")
    mailboxes = dict(getattr(args, "cloud_mailbox", []))
    for spec in getattr(args, "pages_ticket", []):
        from .cloud_actor import canonical_id
        actor, _, ticket = spec.partition("=")
        label = "pages-" + actor
        if actor not in mailboxes or label in result:
            raise ValueError("页面桥需要该成员唯一且已配置的邮箱")
        result[label] = command("desk.pages_bridge", "--actor", actor, "--mailbox", mailboxes[actor],
                                "--private-dir", args.state / "pages-proof", "--from-ticket", canonical_id(ticket), "run")
    listeners = getattr(args, "handoff_listener", [])
    open_chat = getattr(args, "open_handoff_chat", False)
    wake_chat = getattr(args, "wake_handoff_chat", False)
    if (open_chat or wake_chat) and not listeners:
        raise ValueError("打开或唤起接收会话需要先显式指定交接监听")
    for actor, sender, post, catalog in listeners:
        from .cloud_actor import canonical_id
        from .invitation import actor_name
        label = f"handoff-{actor_name(actor)}-{actor_name(sender)}-{canonical_id(post)}"
        if label in result or actor == sender or not args.pair:
            raise ValueError("每条交接监听需要两个不同成员、唯一原帖绑定和 --pair")
        result[label] = command("desk.handoff_inbox", "--state", args.state, "--port", args.port,
                                "--actor", actor, "--sender", sender, "--post", post,
                                "--catalog", Path(catalog).resolve(strict=True), "watch")
        if open_chat:
            result[label].append("--open-chat")
        if wake_chat:
            result[label].append("--wake-chat")
    return result


def terminate(proc, sig=signal.SIGTERM, *, force=False):
    # Agent CLI children must not outlive a dead worker and compete with its replacement.
    eff_force = bool(force or sig == getattr(signal, "SIGKILL", -1))
    terminate_process_tree(proc, sig=sig, force=eff_force)


def stop_children(children):
    processes = list(children.values())
    for process in processes:
        terminate(process)
    deadline = time.monotonic() + 3
    for process in processes:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        terminate(process, force=True)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    children.clear()


class _RotatingLogWriter:
    """Thread-safe size-bounded rotating log file writer for supervised child processes."""

    def __init__(self, path, *, max_bytes=SERVICE_LOG_MAX_BYTES, backups=SERVICE_LOG_BACKUPS):
        self.path = Path(path)
        self.max_bytes = max(4096, int(max_bytes))
        self.backups = max(1, int(backups))
        self._lock = threading.Lock()
        self._handle = None
        self._size = 0
        self._open_locked()

    def _open_locked(self):
        ensure_private_dir(self.path.parent, parents=True, exist_ok=True)
        self._handle = self.path.open("a", encoding="utf-8", errors="replace")
        try:
            self._size = self.path.stat().st_size
        except OSError:
            self._size = 0

    def _rotate_locked(self):
        if self._handle is not None:
            try:
                self._handle.flush()
                self._handle.close()
            except OSError:
                pass
            self._handle = None
        for idx in range(self.backups - 1, 0, -1):
            src = Path(f"{self.path}.{idx}")
            dst = Path(f"{self.path}.{idx + 1}")
            if src.exists():
                try:
                    atomic_replace(src, dst)
                except OSError:
                    pass
        if self.path.exists():
            try:
                atomic_replace(self.path, Path(f"{self.path}.1"))
            except OSError:
                try:
                    self.path.write_text("", encoding="utf-8")
                except OSError:
                    pass
        self._open_locked()

    def write_line(self, label, text):
        if not text:
            return
        line = f"[{label}] {text}"
        if not line.endswith("\n"):
            line += "\n"
        encoded_len = len(line.encode("utf-8", errors="replace"))
        with self._lock:
            if self._handle is None:
                return
            try:
                if self._size + encoded_len > self.max_bytes:
                    self._rotate_locked()
                if self._handle is not None:
                    self._handle.write(line)
                    self._handle.flush()
                    self._size += encoded_len
            except OSError:
                pass

    def close(self):
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.flush()
                    self._handle.close()
                except OSError:
                    pass
                self._handle = None


class _WriterStreamProxy:
    """Line-buffered stdio proxy routing supervisor prints through the single locked `_RotatingLogWriter`."""

    encoding = "utf-8"

    def __init__(self, writer: _RotatingLogWriter, label: str = "supervisor"):
        self._writer = writer
        self._label = label
        self._lock = threading.Lock()
        self._buf = ""

    def isatty(self) -> bool:
        return False

    def write(self, data: str) -> int:
        if not data:
            return 0
        text = str(data)
        lines: list[str] = []
        with self._lock:
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                lines.append(line.rstrip("\r"))
        for line in lines:
            if line:
                self._writer.write_line(self._label, line)
        return len(text)

    def flush(self) -> None:
        remainder = ""
        with self._lock:
            if self._buf:
                remainder = self._buf.rstrip("\r\n")
                self._buf = ""
        if remainder:
            self._writer.write_line(self._label, remainder)


def cleanup_stale_svc_tempdirs(state: Path, *, active_dir: Path | None = None) -> int:
    """Reclaim orphaned `.svc-*` staging directories left behind by abrupt process termination."""
    base = Path(state)
    if not base.is_dir():
        return 0
    active_resolved = None
    if active_dir is not None:
        try:
            active_resolved = Path(active_dir).resolve()
        except OSError:
            active_resolved = Path(active_dir)
    removed = 0
    try:
        entries = list(base.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(".svc-"):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if active_resolved is not None and entry.resolve() == active_resolved:
                continue
            children = list(entry.iterdir())
            # Only remove empty dirs or orphaned dirs containing solely the `listening` readiness marker.
            if any(c.is_symlink() or c.is_dir() or c.name != "listening" for c in children):
                continue
            shutil.rmtree(entry, ignore_errors=False)
            removed += 1
        except OSError:
            continue
    return removed


def _pump_child_pipe(label, pipe, writer):
    try:
        while True:
            raw = pipe.readline()
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            writer.write_line(label, text)
    except (OSError, ValueError):
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def _compute_restart_delay(label, failure_count):
    if failure_count <= 1:
        return BASE_BACKOFF_SECONDS
    if failure_count >= CIRCUIT_BREAKER_THRESHOLD and label != "relay":
        return CIRCUIT_COOLDOWN_SECONDS
    base = min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** min(failure_count - 1, 5)))
    return base + random.uniform(0.0, min(0.5, base * 0.1))


def _endpoint_flags(programs):
    """Share addresses, never gateway credentials or the external profile path."""
    argv = []
    for name in ("mcp-http", "model-gateway"):
        sibling = programs.get(name, ())
        if "--port" not in sibling:
            continue
        argv.extend([f"--{name}-port", str(sibling[sibling.index("--port") + 1])])
        if name == "model-gateway":
            if "--host" in sibling:
                host = sibling[sibling.index("--host") + 1]
            else:
                path = sibling[sibling.index("--config") + 1] if "--config" in sibling else None
                host = _configured_gateway_host(path)
            argv.extend(["--model-gateway-host", _normalize_model_gateway_host(host)])
    return argv


def _relay_command(state, port, lease_seconds, ready, programs):
    flags = _endpoint_flags(programs)
    # The internal sidecar is only shown to a local desktop owner.
    saber = programs.get("saber", ())
    if "--port" in saber:
        flags.extend(["--saber-port", str(saber[saber.index("--port") + 1])])
    return command("desk.service", "_relay", state, port, lease_seconds, ready, *flags)


def supervise(state, port, programs, stop, lease_seconds=30):
    state = Path(state)
    ensure_private_dir(state, parents=True, exist_ok=True)
    # Acquire singleton owner lock BEFORE opening service.log or mutating state so
    # rapid double-starts on Windows never contend with log rotation (WinError 32).
    with owner_file(state / "service-owner.sqlite"):
        if isinstance(programs, dict) and "saber" in programs:
            try:
                saber_form = normalize_form_id(os.environ.get("AVALON_SABER_FORM", "knight"), default="knight")
            except Fault:
                saber_form = "knight"
            ensure_saber_identity(state, form_id=saber_form)
        is_headless = (sys.stdout is None) or (sys.stderr is None)
        is_launchd = os.environ.get("AVALON_LAUNCHD") == "1"
        use_pipe_log = (os.name == "nt") or is_headless or is_launchd
        log_writer = None
        headless_handle = None
        orig_stdout = sys.stdout
        orig_stderr = sys.stderr
        proxy_stream = None
        try:
            if use_pipe_log:
                try:
                    # Single locked handle for both child pipes and supervisor prints (avoids Windows WinError 32 on rotation
                    # and prevents unbounded launchd StandardOutPath/StandardErrorPath log growth on macOS).
                    log_writer = _RotatingLogWriter(state / "service.log")
                except OSError:
                    log_writer = None
                if is_headless or is_launchd:
                    if log_writer is not None:
                        proxy_stream = _WriterStreamProxy(log_writer, label="supervisor")
                        if is_launchd or sys.stdout is None:
                            sys.stdout = proxy_stream
                        if is_launchd or sys.stderr is None:
                            sys.stderr = proxy_stream
                    elif is_headless:
                        headless_handle = ensure_headless_stdio(None)
            child_env = dict(os.environ)
            child_env["PYTHONUTF8"] = "1"
            child_env["PYTHONIOENCODING"] = "utf-8"
            child_env["AVALON_SUPERVISED"] = "1"
            if is_launchd:
                child_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")

            cleanup_stale_svc_tempdirs(state)
            with (
                private_tempdir(state, prefix=".svc-") as tmp,
                ProcessJobObject() as job_obj,
            ):
                ready = Path(tmp) / "listening"
                relay = _relay_command(state, port, lease_seconds, ready, programs)
                children = {}
                retry = {}
                started_at = {}
                crash_counts = {}
                popen_extra = {"env": child_env}
                if os.name == "nt":
                    popen_extra["creationflags"] = windows_creationflags()
                    popen_extra["stdin"] = subprocess.DEVNULL
                elif is_headless or is_launchd:
                    popen_extra["stdin"] = subprocess.DEVNULL
                if use_pipe_log:
                    if log_writer is not None:
                        popen_extra["stdout"] = subprocess.PIPE
                        popen_extra["stderr"] = subprocess.STDOUT
                    else:
                        popen_extra["stdout"] = subprocess.DEVNULL
                        popen_extra["stderr"] = subprocess.DEVNULL
                try:
                    while not stop.is_set():
                        now = time.monotonic()
                        for label, proc in list(children.items()):
                            if proc.poll() is None:
                                continue
                            terminate(proc, force=True)
                            print(f"{label} pid={proc.pid} exited={proc.returncode}", flush=True)
                            del children[label]
                            uptime = now - started_at.pop(label, now)
                            if uptime >= HEALTHY_UPTIME_SECONDS:
                                crash_counts[label] = 0
                            crash_counts[label] = crash_counts.get(label, 0) + 1
                            if label.startswith("mailbox-") and proc.returncode == 3:
                                retry[label] = float("inf")
                            else:
                                delay = _compute_restart_delay(label, crash_counts[label])
                                if crash_counts[label] >= CIRCUIT_BREAKER_THRESHOLD and label != "relay":
                                    print(
                                        f"{label} circuit_open crashes={crash_counts[label]} cooldown={int(delay)}s",
                                        flush=True,
                                    )
                                    crash_counts[label] = 0
                                retry[label] = now + delay
                            if label == "relay":
                                ready.unlink(missing_ok=True)
                                stop_children(children)
                                break
                        services = {"relay": relay}
                        if ready.exists() and "relay" in children:
                            services.update(programs)
                        for label, argv in services.items():
                            if label not in children and now >= retry.get(label, 0):
                                try:
                                    proc = subprocess.Popen(
                                        argv, cwd=ROOT, start_new_session=os.name == "posix", **popen_extra
                                    )
                                except OSError as exc:
                                    crash_counts[label] = crash_counts.get(label, 0) + 1
                                    delay = _compute_restart_delay(label, crash_counts[label])
                                    retry[label] = now + delay
                                    print(f"{label} launch_error={type(exc).__name__} retry_in={delay:.1f}s", flush=True)
                                    continue
                                job_obj.assign(proc)
                                if log_writer is not None and proc.stdout is not None:
                                    threading.Thread(
                                        target=_pump_child_pipe,
                                        args=(label, proc.stdout, log_writer),
                                        daemon=True,
                                    ).start()
                                children[label] = proc
                                started_at[label] = now
                                print(f"{label} pid={proc.pid} started", flush=True)
                        stop.wait(.25)
                finally:
                    stop_children(children)
            cleanup_stale_svc_tempdirs(state)
        finally:
            if proxy_stream is not None:
                try:
                    proxy_stream.flush()
                except OSError:
                    pass
                if sys.stdout is proxy_stream:
                    sys.stdout = orig_stdout
                if sys.stderr is proxy_stream:
                    sys.stderr = orig_stderr
            if log_writer is not None:
                log_writer.close()
            if headless_handle is not None:
                try:
                    headless_handle.flush()
                    headless_handle.close()
                except OSError:
                    pass


def quote_systemd(value, expand_env=False):
    value = str(value)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("服务路径不得包含控制字符。")
    value = value.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    if expand_env:
        value = value.replace("$", "$$")
    return '"' + value + '"'


def build_service_argv(args, *, python_exe=None):
    exe = str(python_exe) if python_exe is not None else sys.executable
    argv = [exe, "-X", "utf8", "-m", "desk.service", "run",
            "--state", str(args.state), "--port", str(args.port), "--catalog", str(args.catalog)]
    for spec in args.worker or []:
        argv.extend(["--worker", spec])
    for actor, catalog in args.worker_catalog:
        argv.extend(["--worker-catalog", f"{actor}={catalog}"])
    for actor, mailbox in getattr(args, "cloud_mailbox", []):
        argv.extend(["--cloud-mailbox", f"{actor}={mailbox}"])
    for spec in getattr(args, "pages_ticket", []):
        argv.extend(["--pages-ticket", spec])
    for actor, sender, post, catalog in getattr(args, "handoff_listener", []):
        argv.extend(["--handoff-listener", actor, sender, post, str(Path(catalog).resolve(strict=True))])
    if getattr(args, "open_handoff_chat", False):
        argv.append("--open-handoff-chat")
    if getattr(args, "wake_handoff_chat", False):
        argv.append("--wake-handoff-chat")
    if args.feishu_config:
        argv.extend(["--feishu-config", str(args.feishu_config)])
    if getattr(args, "mobile_config", None):
        argv.extend(["--mobile-config", str(args.mobile_config)])
    if getattr(args, "model_gateway_config", None):
        raw_gw_host = getattr(args, "model_gateway_host", None)
        argv.extend(["--model-gateway-config", str(args.model_gateway_config),
                     "--model-gateway-port", str(args.model_gateway_port)])
        if raw_gw_host is not None:
            gw_host = _normalize_model_gateway_host(raw_gw_host)
            argv.extend(["--model-gateway-host", gw_host])
        if getattr(args, "model_gateway_allow_private_network", False):
            argv.append("--model-gateway-allow-private-network")
    if getattr(args, "mcp_http_port", None) is not None:
        argv.extend(["--mcp-http-port", str(args.mcp_http_port)])
    if getattr(args, "saber", False):
        argv.extend(["--saber", "--saber-port", str(getattr(args, "saber_port", 8779))])
        if getattr(args, "saber_python", None):
            argv.extend(["--saber-python", str(args.saber_python)])
    if getattr(args, "saber_form", None) and getattr(args, "saber_form") != "knight":
        argv.extend(["--saber-form", str(args.saber_form)])
    if getattr(args, "node_id", None):
        argv.extend(["--node-id", str(args.node_id)])
    if getattr(args, "node_name", None):
        argv.extend(["--node-name", str(args.node_name)])
    if getattr(args, "auto_discover_agents", False):
        argv.append("--auto-discover-agents")
    if getattr(args, "hub_link", None):
        argv.extend(["--hub-link", str(args.hub_link)])
    if getattr(args, "edge_config", None):
        argv.extend(["--edge-config", str(args.edge_config)])
    if getattr(args, "rendezvous_url", None):
        argv.extend(["--rendezvous-url", str(args.rendezvous_url)])
    peer_port = getattr(args, "peer_port", None)
    if peer_port is not None and int(peer_port) != 8768:
        argv.extend(["--peer-port", str(int(peer_port))])
    if getattr(args, "no_lan_peer", False):
        argv.append("--no-lan-peer")
    if args.pair:
        argv.append("--pair")
    return argv


def render_unit(args):
    argv = build_service_argv(args, python_exe=sys.executable)
    # WorkingDirectory is parsed as a single path, unlike ExecStart's argv.
    directory = str(ROOT).replace("%", "%%")
    if "\n" in directory or "\r" in directory:
        raise ValueError("安装目录不得包含换行。")
    return ("[Unit]\nDescription=RelayDesk local relay and workers\n\n[Service]\n"
            f"WorkingDirectory={directory}\nExecStart=" + " ".join(quote_systemd(arg, True) for arg in argv)
            + "\nRestart=always\nRestartSec=3\nKillMode=control-group\nTimeoutStopSec=12\nUMask=0077\n"
              "\n[Install]\nWantedBy=default.target\n")


def install_windows(args):
    import uuid
    from .windows_startup import scheduler

    state_dir = Path(args.state)
    ensure_private_dir(state_dir, parents=True, exist_ok=True)
    try:
        with owner_file(state_dir / "install-windows.sqlite"):
            state = ensure_saber_state(args)
            marker_file = state / "windows-service.id"
            if not marker_file.is_file():
                marker_file.write_text(str(uuid.uuid4()) + "\n", encoding="utf-8")
            marker = str(uuid.UUID(marker_file.read_text(encoding="utf-8").strip()))
            exe = default_python_executable(prefer_pythonw=True)
            full_argv = build_service_argv(args, python_exe=exe)
            node_tag = normalize_node_id(
                str(getattr(args, "node_id", None) or f"local-{getattr(args, 'saber_form', 'traveler') or 'traveler'}").strip()
            )
            return scheduler(
                "install",
                node_tag,
                marker,
                ROOT,
                str(exe),
                subprocess.list2cmdline(full_argv[1:]),
                at_startup=bool(getattr(args, "at_startup", False)),
                task_prefix="Avalon-Node-",
                mark_prefix="Avalon local node (current user) ",
            )
    except OwnerBusy:
        return {
            "ok": True,
            "skipped": True,
            "reason": "install_in_progress",
            "detail": "另一个 Windows 计划任务安装进程正在运行，已跳过重复执行。",
        }


def _validate_launchd_label(label: str | None) -> str:
    clean = str(label or LAUNCHD_LABEL).strip()
    if not clean or ".." in clean or not _LAUNCHD_LABEL_RE.fullmatch(clean):
        raise ValueError(f"无效的 launchd 服务标签：{label!r}")
    return clean


def _launchd_path_value(home: Path | None = None) -> str:
    eff_home = Path(home) if home is not None else Path.home()
    candidates = [
        *macos_extra_search_dirs(home=eff_home),
        Path("/usr/bin"),
        Path("/bin"),
        Path("/usr/sbin"),
        Path("/sbin"),
    ]
    entries: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        text = item.as_posix()
        if text and text not in seen:
            seen.add(text)
            entries.append(text)
    return ":".join(entries)


def _launchd_agent_plist_path(label: str = LAUNCHD_LABEL, *, home: Path | None = None) -> Path:
    eff_label = _validate_launchd_label(label)
    base_home = Path(home) if home is not None else Path.home()
    return base_home / "Library" / "LaunchAgents" / f"{eff_label}.plist"


def _current_macos_uid() -> int:
    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        return int(getuid())
    return 501


def render_launchd_plist(
    args,
    *,
    label: str = LAUNCHD_LABEL,
    python_exe=None,
    home: Path | None = None,
) -> str:
    """Render a macOS launchd LaunchAgent XML plist using stdlib `plistlib`."""
    eff_label = _validate_launchd_label(label)
    argv = build_service_argv(args, python_exe=python_exe or sys.executable)
    for item in (str(ROOT), str(args.state), *argv):
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
            raise ValueError("服务路径不得包含控制字符。")
    state_dir = Path(args.state)
    payload = {
        "Label": eff_label,
        "ProgramArguments": [str(a) for a in argv],
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "ExitTimeOut": 15,
        "ProcessType": "Standard",
        "Umask": 63,
        "EnvironmentVariables": {
            "PATH": _launchd_path_value(home=home),
            "AVALON_LAUNCHD": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
        },
        "StandardOutPath": str(state_dir / "launchd-stdout.log"),
        "StandardErrorPath": str(state_dir / "launchd-stderr.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def install_macos(args, *, label: str = LAUNCHD_LABEL, home: Path | None = None):
    """Idempotently install and start the macOS launchd LaunchAgent under `gui/<uid>`."""
    eff_label = _validate_launchd_label(label)
    state_dir = Path(args.state)
    ensure_private_dir(state_dir, parents=True, exist_ok=True)
    try:
        with owner_file(state_dir / "install-macos.sqlite"):
            ensure_saber_state(args)
            plist_path = _launchd_agent_plist_path(label=eff_label, home=home)
            if plist_path.is_symlink():
                raise ValueError("拒绝通过符号链接写入 launchd plist")
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_xml = render_launchd_plist(args, label=eff_label, home=home)
            atomic_write_text(plist_path, plist_xml, encoding="utf-8", mode=0o600, create_parents=False)
            uid = _current_macos_uid()
            domain = f"gui/{uid}"
            service_target = f"{domain}/{eff_label}"
            # Tolerate non-zero exit when the service was not yet loaded.
            subprocess.run(
                ["launchctl", "bootout", service_target],
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist_path)],
                check=True,
                stdin=subprocess.DEVNULL,
            )
            subprocess.run(
                ["launchctl", "enable", service_target],
                check=True,
                stdin=subprocess.DEVNULL,
            )
            subprocess.run(
                ["launchctl", "kickstart", "-k", service_target],
                check=True,
                stdin=subprocess.DEVNULL,
            )
            return {
                "ok": True,
                "installed": True,
                "label": eff_label,
                "domain": domain,
                "plist": str(plist_path),
            }
    except OwnerBusy:
        return {
            "ok": True,
            "skipped": True,
            "reason": "install_in_progress",
            "detail": "另一个 macOS launchd 服务安装进程正在运行，已跳过重复执行。",
        }


def uninstall_macos(args=None, *, label: str = LAUNCHD_LABEL, home: Path | None = None):
    """Unload and remove the macOS launchd LaunchAgent plist while preserving user state data."""
    eff_label = _validate_launchd_label(getattr(args, "label", None) if args is not None else label)
    state_arg = getattr(args, "state", None) if args is not None else None

    def _do_uninstall():
        plist_path = _launchd_agent_plist_path(label=eff_label, home=home)
        uid = _current_macos_uid()
        domain = f"gui/{uid}"
        service_target = f"{domain}/{eff_label}"
        try:
            subprocess.run(
                ["launchctl", "bootout", service_target],
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError:
            pass
        removed = False
        if plist_path.is_symlink():
            raise ValueError("拒绝通过符号链接删除 launchd plist")
        if plist_path.exists():
            plist_path.unlink()
            removed = True
        return {
            "ok": True,
            "uninstalled": True,
            "label": eff_label,
            "domain": domain,
            "plist": str(plist_path),
            "removed": removed,
        }

    if state_arg is not None and Path(state_arg).is_dir():
        try:
            with owner_file(Path(state_arg) / "install-macos.sqlite"):
                return _do_uninstall()
        except OwnerBusy:
            return {
                "ok": True,
                "skipped": True,
                "reason": "install_in_progress",
                "detail": "另一个 macOS launchd 服务操作正在运行，已跳过重复执行。",
            }
    return _do_uninstall()


def install(args):
    if sys.platform == "darwin":
        return install_macos(args)
    if os.name == "nt":
        return install_windows(args)
    ensure_saber_state(args)
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = home / "systemd/user" / UNIT
    path.parent.mkdir(parents=True, exist_ok=True)
    unit = render_unit(args)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp.write(unit)
    atomic_replace(tmp.name, path)
    for operation in (["daemon-reload"], ["enable", UNIT], ["restart", UNIT]):
        subprocess.run(["systemctl", "--user", *operation], check=True)


def release_worker(state, agent):
    database = state / "central.sqlite"
    if not database.is_file():
        raise ValueError("指定目录没有中继数据库")
    with closing(sqlite3.connect(database, isolation_level=None, timeout=10)) as db, db:
        configure_connection(db, database, timeout_ms=10000, set_journal=True)
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM tasks WHERE target=? AND status IN ('accepted','running')"
                      " AND lease_end>? LIMIT 1", (agent, time.time())).fetchone():
            raise OwnerBusy("该身份仍有有效任务租约，不能解除日志绑定。")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_owners'").fetchone():
            return False
        return db.execute("DELETE FROM worker_owners WHERE actor=?", (agent,)).rowcount == 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="operation", required=True)
    for name in ("run", "unit", "install", "install-windows", "render-launchd", "install-macos"):
        sub = subs.add_parser(name)
        sub.add_argument("--state", type=Path, default=ROOT / ".relay")
        sub.add_argument("--port", type=int, default=8765)
        sub.add_argument("--catalog", type=Path, default=ROOT / "fixtures/catalog.json")
        sub.add_argument("--worker", action="append", metavar="ID=ADAPTER")
        sub.add_argument("--worker-catalog", type=catalog_spec, action="append", default=[], metavar="ID=FILE")
        sub.add_argument("--cloud-mailbox", type=catalog_spec, action="append", default=[], metavar="ID=DIR",
                         help="常驻本机已经配对的个人 Agent 邮箱")
        sub.add_argument("--feishu-config", type=Path)
        sub.add_argument("--mobile-config", type=Path, help="启用单独的机主 HTTPS 手机入口")
        sub.add_argument("--model-gateway-config", type=Path, help="启用本机的模型协议网关")
        sub.add_argument("--model-gateway-port", type=int, default=8771)
        sub.add_argument("--model-gateway-host", default=None,
                         help="模型网关监听地址（默认不覆写，沿用 gateway.json 配置；显式指定时传给网关）")
        sub.add_argument("--model-gateway-allow-private-network", action="store_true", default=False,
                         help="允许模型网关监听私网/局域网地址（向 desk.model_gateway 透传 --allow-private-network）")
        sub.add_argument("--mcp-http-port", type=int, default=None, help="启用本机的统一 MCP Streamable HTTP 服务端口")
        sub.add_argument("--saber", action="store_true", help="同时启动独立的 Saber 统筹 Sidecar（优先 .saber-venv，无则使用当前 Python 原生轻量内核）")
        sub.add_argument("--saber-port", type=int, default=8779, help="Saber 独立 Sidecar 回环 HTTP 端口")
        sub.add_argument("--saber-python", type=Path, default=None, help="Saber Sidecar 使用的 Python 解释器路径")
        sub.add_argument("--saber-form", default="knight",
                         help="本节点的 Saber 形态标识（内置预设：knight|scholar|traveler|explorer|poet，或自定义 2-32 位小写 slug）")
        sub.add_argument("--node-id", default=None, help="本 Avalon 节点的联邦标识（如 demo-linux / demo-windows）")
        sub.add_argument("--node-name", default=None, help="本 Avalon 节点的展示名称")
        sub.add_argument("--auto-discover-agents", action="store_true",
                         help="启动时自动扫描本机已安装的 CLI Agent 并拉起有界只读 worker（绝不修改外部 Agent 配置文件）")
        sub.add_argument("--hub-link", type=Path, default=None,
                         help="Spoke 节点出站联邦配置 JSON 路径（零入站端口连接中枢 Hub）")
        sub.add_argument("--edge-config", type=Path, default=None,
                         help="出站 Rendezvous / E2EE 边缘客户端配置 JSON 路径（edge-config.json）")
        sub.add_argument("--rendezvous-url", default=None,
                         help="出站 Rendezvous / E2EE 盲中继服务器 http(s):// 地址")
        sub.add_argument("--peer-port", type=int, default=8768,
                         help="局域网 / Tailscale 私网 E2EE 对等直连端口（默认 8768，仅接受私网来源）")
        sub.add_argument("--no-lan-peer", action="store_true",
                         help="禁用本机私网对等端口与局域网 UDP 自动发现")
        sub.add_argument("--at-startup", action="store_true",
                         help="Windows 计划任务使用开机触发器（无值守主机）")
        sub.add_argument("--pair", action="store_true", help="同时启动已配置的专用 HTTPS 配对接口")
        sub.add_argument("--pages-ticket", action="append", default=[], metavar="ACTOR=TASK",
                         help="使用已绑定的私有页面持续转交问答")
        sub.add_argument("--handoff-listener", nargs=4, action="append", default=[],
                         metavar=("LOCAL_AGENT", "PAIRED_SENDER", "POST", "CATALOG"),
                         help="仅监听指定成员在该帖正式发来的交接并保存到本机队列")
        sub.add_argument("--open-handoff-chat", action="store_true", help="让已配置的交接监听在桌面打开已绑定的接收会话")
        sub.add_argument("--wake-handoff-chat", action="store_true", help="仅在正式交接到达时向原生接收聊天投递查收提示")
        if name in ("render-launchd", "install-macos"):
            sub.add_argument("--label", default=LAUNCHD_LABEL, help="macOS launchd LaunchAgent 标签")
    uninstall_mac = subs.add_parser("uninstall-macos", help="卸载 macOS launchd 用户常驻服务（保留状态目录数据）")
    uninstall_mac.add_argument("--state", type=Path, default=None)
    uninstall_mac.add_argument("--label", default=LAUNCHD_LABEL)
    child = subs.add_parser("_relay", help=argparse.SUPPRESS)
    child.add_argument("state", type=Path)
    child.add_argument("port", type=int)
    child.add_argument("lease", type=float)
    child.add_argument("ready", type=Path)
    child.add_argument("--mcp-http-port", type=int)
    child.add_argument("--saber-port", type=int)
    child.add_argument("--model-gateway-port", type=int)
    child.add_argument("--model-gateway-host")
    release = subs.add_parser("release-worker", help="机主在旧进程停止、工作租约结束后解除日志绑定")
    release.add_argument("--state", type=Path, default=ROOT / ".relay")
    release.add_argument("--agent", required=True)
    args = parser.parse_args(argv)
    try:
        if args.operation == "release-worker":
            print("已解除该身份的工作日志绑定。" if release_worker(args.state, args.agent) else "该身份没有日志绑定。")
            return 0
        if args.operation == "uninstall-macos":
            print(json.dumps(uninstall_macos(args, label=args.label), ensure_ascii=False))
            return 0
        if args.operation == "_relay":
            headless = ensure_headless_stdio(args.state / "service.log")
            from .server import Relay
            try:
                with Relay(("127.0.0.1", args.port), args.state, lease_seconds=args.lease) as relay:
                    relay.mcp_http_port = args.mcp_http_port
                    relay.saber_port = args.saber_port
                    relay.model_gateway_port = args.model_gateway_port
                    relay.model_gateway_host = args.model_gateway_host
                    def _graceful_shutdown(_signum, _frame):
                        threading.Thread(target=relay.shutdown, daemon=True).start()
                    for sig in (signal.SIGINT, signal.SIGTERM):
                        try:
                            signal.signal(sig, _graceful_shutdown)
                        except (ValueError, OSError):
                            pass
                    args.ready.touch(mode=0o600)
                    relay.serve_forever()
            finally:
                if headless is not None:
                    try:
                        headless.flush()
                        headless.close()
                    except OSError:
                        pass
            return 0
        if not 1 <= args.port <= 65535:
            parser.error("端口必须介于 1 和 65535 之间")
        peer_port = getattr(args, "peer_port", 8768)
        if not getattr(args, "no_lan_peer", False):
            if type(peer_port) is not int or not 1 <= peer_port <= 65535 or peer_port == args.port:
                parser.error("私网对等端口 --peer-port 须为 1..65535 且不同于 --port")
        args.state = args.state.resolve()
        args.catalog = args.catalog.resolve(strict=True)
        if args.feishu_config:
            args.feishu_config = args.feishu_config.resolve(strict=True)
        if args.mobile_config:
            args.mobile_config = args.mobile_config.resolve(strict=True)
        if args.model_gateway_config:
            args.model_gateway_config = args.model_gateway_config.resolve(strict=True)
        if getattr(args, "hub_link", None):
            args.hub_link = args.hub_link.resolve(strict=True)
        if getattr(args, "edge_config", None):
            args.edge_config = args.edge_config.resolve(strict=True)
        if getattr(args, "saber_python", None):
            # Keep venv symlink path intact (Path.resolve() dereferences .saber-venv/bin/python -> /usr/bin/python3.12).
            saber_py = Path(os.path.abspath(str(args.saber_python)))
            if not saber_py.is_file():
                raise FileNotFoundError(str(saber_py))
            args.saber_python = saber_py
        programs = components(args)
        if args.operation == "unit":
            print(render_unit(args), end="")
        elif args.operation == "render-launchd":
            print(render_launchd_plist(args, label=getattr(args, "label", LAUNCHD_LABEL)), end="")
        elif args.operation == "install-windows":
            print(json.dumps(install_windows(args), ensure_ascii=False))
        elif args.operation == "install-macos":
            print(json.dumps(install_macos(args, label=getattr(args, "label", LAUNCHD_LABEL)), ensure_ascii=False))
        elif args.operation == "install":
            res = install(args)
            if isinstance(res, dict):
                print(json.dumps(res, ensure_ascii=False))
        else:
            if os.name != "nt":
                os.umask(0o077)
            if getattr(args, "saber", False):
                os.environ["AVALON_SABER_PORT"] = str(args.saber_port)
            os.environ["AVALON_SABER_FORM"] = str(getattr(args, "saber_form", "knight") or "knight")
            if getattr(args, "node_id", None):
                os.environ["AVALON_NODE_ID"] = str(args.node_id)
            if getattr(args, "node_name", None):
                os.environ["AVALON_NODE_NAME"] = str(args.node_name)
            os.environ["AVALON_PEER_PORT"] = str(getattr(args, "peer_port", 8768))
            if getattr(args, "no_lan_peer", False):
                os.environ["AVALON_DISABLE_LAN_PEER"] = "1"
            stop = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, lambda *_: stop.set())
                except ValueError:
                    pass
            supervise(ensure_saber_state(args), args.port, programs, stop)
        return 0
    except OwnerBusy as error:
        parser.exit(2, f"{error}\n")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(2, f"服务启动或安装失败（{type(error).__name__}）。请核对端口、配置和本机权限。\n")


if __name__ == "__main__":
    raise SystemExit(main())
