"""Typed configuration and Commander Charter for Saber Sidecar."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
from typing import Any
from urllib.parse import urlsplit

from desk.fs_compat import atomic_replace
from desk.sqlite_compat import configure_connection

FORM_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_NODE_ID_CLEAN_RE = re.compile(r"[^a-z0-9._-]+")


def _normalize_node_id(raw: str) -> str:
    cleaned = _NODE_ID_CLEAN_RE.sub("-", str(raw or "").strip().lower()).strip(".-_")
    if not cleaned or cleaned in {"node-.relay", "node-relay", ".relay"}:
        return ""
    if not cleaned[0].isalnum():
        cleaned = f"n-{cleaned}"
    return cleaned[:48]


def resolve_default_node_id(state_dir: Path) -> str:
    """Resolve a non-empty local node_id from env, local SQLite metadata, or hostname."""
    env_id = _normalize_node_id(os.environ.get("AVALON_NODE_ID", ""))
    if env_id:
        return env_id
    sync_db = state_dir / "sync.sqlite"
    if sync_db.is_file():
        try:
            with closing(sqlite3.connect(str(sync_db), timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT node_id FROM sync_local_clock WHERE singleton=1"
                ).fetchone()
                if row and row[0]:
                    norm = _normalize_node_id(str(row[0]))
                    if norm:
                        return norm
        except sqlite3.Error:
            pass
    for db_name in ("node_federation.sqlite", "central.sqlite"):
        db_file = state_dir / db_name
        if not db_file.is_file():
            continue
        try:
            with closing(sqlite3.connect(str(db_file), timeout=2.0)) as conn:
                for sql in (
                    "SELECT node_id FROM federated_nodes WHERE role='hub' LIMIT 1",
                    "SELECT value FROM kv_meta WHERE key='local_node_id' LIMIT 1",
                ):
                    try:
                        row = conn.execute(sql).fetchone()
                        if row and row[0]:
                            norm = _normalize_node_id(str(row[0]))
                            if norm:
                                return norm
                    except sqlite3.Error:
                        continue
        except sqlite3.Error:
            pass
    host = _normalize_node_id(socket.gethostname() or "local")
    if host:
        return host if host.startswith("node-") else f"node-{host}"
    return "node-local"

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_HUMAN_REDLINES: tuple[str, ...] = (
    "master_merge",
    "destructive_write",
    "revoke_charter",
    "budget_cap",
)

SABER_FORM_PROFILES: dict[str, dict[str, str]] = {
    "knight": {
        "id": "knight",
        "name": "圣光骑士",
        "en": "Celestial Knight",
        "role": "中枢统筹与宪章守卫",
        "persona": "你当前以「圣光骑士（Celestial Knight）」形态驻守本机，侧重全局统筹、跨设备调度、圆桌仲裁与宪章红线守卫。",
        "skill_name": "Celestial Knight Hub Coordination",
        "skill_desc": "Lead cross-node orchestration, roundtable arbitration, and constitutional redline governance across Avalon.",
    },
    "scholar": {
        "id": "scholar",
        "name": "智慧学者",
        "en": "Arcane Scholar",
        "role": "深度研究与方案推理",
        "persona": "你当前以「智慧学者（Arcane Scholar）」形态作为独立 Personal Agent 驻守本机，侧重深度资料剖析、架构推理与长期知识沉淀。",
        "skill_name": "Arcane Scholar Deep Research & Synthesis",
        "skill_desc": "Conduct deep architecture reviews, long-form technical analysis, and persistent knowledge synthesis.",
    },
    "traveler": {
        "id": "traveler",
        "name": "星海旅人",
        "en": "Starlight Traveler",
        "role": "跨端游走与前线协同",
        "persona": "你当前以「星海旅人（Starlight Traveler）」形态驻守跨端设备（如 Windows 终端），侧重扫描并协调本机 CLI 成员，与中枢 Hub 双向同步任务与回执。",
        "skill_name": "Starlight Traveler Cross-Device Liaison",
        "skill_desc": "Coordinate local CLI agents on remote workstations (Windows/Linux) and relay verified A2A responses to the Avalon Hub.",
    },
    "explorer": {
        "id": "explorer",
        "name": "未来探索者",
        "en": "Horizon Explorer",
        "role": "实验原型与前沿探测",
        "persona": "你当前以「未来探索者（Horizon Explorer）」形态作为独立 Personal Agent 驻守本机，侧重实验验证、多工具联动探测与前沿方案试跑。",
        "skill_name": "Horizon Explorer Prototyping & Discovery",
        "skill_desc": "Run bounded exploratory probes, evaluate new tooling stacks, and report structured experimental findings.",
    },
    "poet": {
        "id": "poet",
        "name": "梦境诗人",
        "en": "Dreamweaver Poet",
        "role": "叙事表达与体验设计",
        "persona": "你当前以「梦境诗人（Dreamweaver Poet）」形态作为独立 Personal Agent 驻守本机，侧重产品叙事、视觉审美评审、文案润色与创意构思。",
        "skill_name": "Dreamweaver Poet Narrative & Craft Review",
        "skill_desc": "Craft clear product narratives, review UI/UX visual craft, and distill complex system states into poetic human-facing reports.",
    },
}

VALID_SABER_FORMS = frozenset(SABER_FORM_PROFILES.keys())


@dataclass(frozen=True)
class CommanderCharter:
    """Constitutional charter defining Saber's delegated coordination authority and human redlines."""

    role: str = "commander"
    authority: str = "dispatch_and_arbitrate"
    human_redlines: tuple[str, ...] = DEFAULT_HUMAN_REDLINES
    daily_budget_tokens: int = 500_000

    def __post_init__(self) -> None:
        if not self.role or not isinstance(self.role, str):
            raise ValueError("CommanderCharter.role must be a non-empty string")
        if not self.authority or not isinstance(self.authority, str):
            raise ValueError("CommanderCharter.authority must be a non-empty string")
        if int(self.daily_budget_tokens) <= 0:
            raise ValueError("CommanderCharter.daily_budget_tokens must be positive")
        object.__setattr__(
            self,
            "human_redlines",
            tuple(str(item).strip() for item in self.human_redlines if str(item).strip()),
        )

    def to_dict(self, *, tokens_used_today: int = 0) -> dict[str, Any]:
        return {
            "role": self.role,
            "authority": self.authority,
            "human_redlines": list(self.human_redlines),
            "daily_budget_tokens": int(self.daily_budget_tokens),
            "tokens_used_today": max(0, int(tokens_used_today)),
        }


def _validate_loopback_host(host: str) -> str:
    cleaned = str(host or "").strip()
    if cleaned not in LOOPBACK_HOSTS:
        raise ValueError(f"Saber daemon must bind strictly to loopback, got {host!r}")
    return cleaned


DEFAULT_MAX_HISTORY_TOKENS = 6000


def _load_default_max_history_tokens(state_dir: Path) -> int:
    """Read independent Saber history token budget from `<state_dir>/context-settings.json` with safe fallback."""
    try:
        from desk.context_inspector import load_context_settings

        settings = load_context_settings(state_dir)
        val = settings.get("saber_max_history_tokens")
        if isinstance(val, int) and not isinstance(val, bool) and 256 <= val <= 128_000:
            return int(val)
    except Exception:
        pass
    return DEFAULT_MAX_HISTORY_TOKENS


def _normalize_url(url: str, *, default: str) -> str:
    raw = str(url or default).strip()
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid HTTP URL: {url!r}")
    return raw.rstrip("/")


@dataclass
class SaberConfig:
    """Runtime configuration for Saber ADK Sidecar.

    Secrets (bearer tokens, gateway API keys) are NEVER stored in dataclass fields
    or rendered in repr/JSON payloads — they are resolved on demand from local files
    or environment variables.
    """

    state_dir: Path = field(default_factory=lambda: Path(".relay"))
    db_path: Path | None = None
    actor: str = "saber"
    form_id: str = "knight"
    node_id: str = ""
    node_name: str = ""
    persona_file: Path | None = None
    display_name: str = ""
    role_title: str = ""
    persona_prompt: str = ""
    visual_preset: str = ""
    persona_meta: dict[str, Any] = field(default_factory=dict)
    token_file: Path | None = None
    owner_token_file: Path | None = None
    auth_token_env: str = ""
    relay_url: str = "http://127.0.0.1:8765"
    mcp_url: str = "http://127.0.0.1:8775/mcp"
    gateway_url: str = "http://127.0.0.1:8771/v1"
    gateway_key_env: str = "RELAYDESK_MODEL_KEY"
    model: str = "smart-pool"
    host: str = "127.0.0.1"
    port: int = 8779
    remote_a2a_urls: tuple[str, ...] = ()
    remote_a2a_ca_file: Path | None = None
    remote_a2a_token_env: str = ""
    require_a2a_auth: bool | None = None
    app_name: str = "avalon_saber"
    default_scope: str = "demo"
    workspace_root: Path | None = None
    enable_mcp: bool = False
    enable_sse: bool = True
    enable_heartbeat: bool = True
    heartbeat_interval_seconds: int = 1800
    compaction_interval: int = 12
    compaction_overlap_size: int = 2
    prefer_gateway: bool = True
    gateway_timeout_s: float = 20.0
    relay_timeout_s: float = 15.0
    peer_command_timeout_s: float = 65.0
    per_tool_timeout_s: float = 20.0
    run_timeout_s: float = 90.0
    max_tool_steps: int = 12
    max_llm_calls: int = 10
    tier1_max_llm_calls: int = 2
    tier1_max_prompt_tokens: int = 1500
    max_repeat_tool_calls: int = 2
    native_history_turns: int = 10
    max_history_tokens: int | None = None
    per_run_token_cap: int = 64_000
    charter: CommanderCharter = field(default_factory=CommanderCharter)

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir)
        self.actor = str(self.actor or "saber").strip()
        if not self.actor:
            raise ValueError("SaberConfig.actor must not be empty")
        clean_form = str(self.form_id or "knight").strip().lower()
        if not FORM_ID_RE.fullmatch(clean_form):
            raise ValueError(f"Unsupported Saber form_id: {self.form_id!r}")
        self.form_id = clean_form
        self.node_id = _normalize_node_id(self.node_id) or resolve_default_node_id(self.state_dir)
        if self.persona_file is not None:
            self.persona_file = Path(self.persona_file)
        self.display_name = str(self.display_name or "").strip()
        self.role_title = str(self.role_title or "").strip()
        self.persona_prompt = str(self.persona_prompt or "").strip()
        vp = str(self.visual_preset or "").strip().lower()
        self.visual_preset = vp if vp in VALID_SABER_FORMS else ""
        if not isinstance(self.persona_meta, dict):
            self.persona_meta = {}
        form_profile = self.form_profile
        self.node_name = str(self.node_name or "").strip() or f"{form_profile['name']} · Saber"
        if self.db_path is None:
            self.db_path = self.state_dir / "saber.sqlite"
        else:
            self.db_path = Path(self.db_path)
        if self.token_file is None:
            self.token_file = self.state_dir / "tokens" / self.actor
        else:
            self.token_file = Path(self.token_file)
        if self.owner_token_file is None:
            self.owner_token_file = self.state_dir / "tokens" / "owner"
        else:
            self.owner_token_file = Path(self.owner_token_file)
        self.auth_token_env = str(self.auth_token_env or "").strip()
        if self.remote_a2a_ca_file is not None:
            self.remote_a2a_ca_file = Path(self.remote_a2a_ca_file)
        self.remote_a2a_token_env = str(self.remote_a2a_token_env or "").strip()
        self.relay_url = _normalize_url(self.relay_url, default="http://127.0.0.1:8765")
        self.mcp_url = _normalize_url(self.mcp_url, default="http://127.0.0.1:8775/mcp")
        self.gateway_url = _normalize_url(self.gateway_url, default="http://127.0.0.1:8771/v1")
        self.gateway_key_env = str(self.gateway_key_env or "RELAYDESK_MODEL_KEY").strip()
        self.model = str(self.model or "smart-pool").strip()
        self.host = _validate_loopback_host(self.host)
        self.port = int(self.port)
        if not 0 <= self.port <= 65535:
            raise ValueError(f"Invalid port: {self.port}")
        cleaned_remotes: list[str] = []
        for url in self.remote_a2a_urls:
            item = str(url or "").strip()
            if item:
                cleaned_remotes.append(_normalize_url(item, default=item))
        self.remote_a2a_urls = tuple(cleaned_remotes)
        self.app_name = str(self.app_name or "avalon_saber").strip()
        self.default_scope = str(self.default_scope or "demo").strip() or "demo"
        if self.workspace_root is None:
            self.workspace_root = Path(__file__).resolve().parent.parent
        else:
            self.workspace_root = Path(self.workspace_root)
        self.enable_heartbeat = bool(self.enable_heartbeat)
        self.heartbeat_interval_seconds = max(10, min(int(self.heartbeat_interval_seconds or 1800), 86_400))
        self.compaction_interval = max(2, int(self.compaction_interval or 12))
        self.compaction_overlap_size = max(0, int(self.compaction_overlap_size if self.compaction_overlap_size is not None else 2))
        self.peer_command_timeout_s = max(1.0, float(self.peer_command_timeout_s or 65.0))
        self.per_tool_timeout_s = max(0.2, float(self.per_tool_timeout_s or 20.0))
        self.run_timeout_s = max(1.0, float(self.run_timeout_s or 90.0))
        self.max_tool_steps = max(1, min(int(self.max_tool_steps or 12), 100))
        self.max_llm_calls = max(1, min(int(self.max_llm_calls or 10), 100))
        self.tier1_max_llm_calls = max(1, min(int(self.tier1_max_llm_calls or 2), 2))
        self.tier1_max_prompt_tokens = max(256, min(int(self.tier1_max_prompt_tokens or 1500), 1500))
        self.max_repeat_tool_calls = max(1, min(int(self.max_repeat_tool_calls or 2), 20))
        self.native_history_turns = max(0, min(int(self.native_history_turns if self.native_history_turns is not None else 10), 50))
        if self.max_history_tokens is None:
            self.max_history_tokens = _load_default_max_history_tokens(self.state_dir)
        self.max_history_tokens = max(256, min(int(self.max_history_tokens or DEFAULT_MAX_HISTORY_TOKENS), 128_000))
        self.per_run_token_cap = max(512, min(int(self.per_run_token_cap or 64_000), 500_000))

    def _lookup_persona_file(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return {}
        entries: list[dict[str, Any]] = []
        if isinstance(raw, dict):
            for bucket in ("members", "presets"):
                if isinstance(raw.get(bucket), list):
                    entries.extend(x for x in raw[bucket] if isinstance(x, dict))
            if not entries and ("id" in raw or "form_id" in raw or "display_name" in raw or "name" in raw):
                entries.append(raw)
        elif isinstance(raw, list):
            entries.extend(x for x in raw if isinstance(x, dict))
        for item in entries:
            item_id = str(item.get("form_id") or item.get("id") or "").strip().lower()
            if item_id in {self.form_id, self.actor.lower()}:
                return dict(item)
        if len(entries) == 1 and not (entries[0].get("id") or entries[0].get("form_id")):
            return dict(entries[0])
        return {}

    def _lookup_sqlite_persona(self) -> dict[str, Any]:
        db_file = self.state_dir / "central.sqlite"
        if not db_file.is_file():
            return {}
        try:
            with closing(sqlite3.connect(db_file, isolation_level=None, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                configure_connection(conn, db_file, timeout_ms=5000, set_journal=False)
                for candidate in dict.fromkeys((self.form_id, self.actor)):
                    row = conn.execute(
                        "SELECT * FROM avalon_members WHERE id=? AND archived=0",
                        (candidate,),
                    ).fetchone()
                    if row is not None:
                        return {
                            "id": row["id"],
                            "display_name": row["display_name"],
                            "role_title": row["role_title"],
                            "persona_prompt": row["persona_prompt"],
                            "visual_preset": row["visual_preset"],
                        }
        except sqlite3.Error:
            return {}
        return {}

    @property
    def form_profile(self) -> dict[str, str]:
        is_builtin = self.form_id in SABER_FORM_PROFILES
        loaded: dict[str, Any] = {}
        if self.persona_file is not None:
            loaded = self._lookup_persona_file(self.persona_file)
        if not loaded:
            for candidate in (
                self.state_dir / "personas.json",
                self.state_dir / "avalon-personas.json",
                self.state_dir.parent / "avalon-personas.json",
            ):
                loaded = self._lookup_persona_file(candidate)
                if loaded:
                    break
        if not loaded:
            loaded = self._lookup_sqlite_persona()

        meta = self.persona_meta if isinstance(self.persona_meta, dict) else {}
        eff_preset = (
            self.visual_preset
            or str(meta.get("visual_preset") or "").strip().lower()
            or str(loaded.get("visual_preset") or "").strip().lower()
            or (self.form_id if is_builtin else "knight")
        )
        if eff_preset not in VALID_SABER_FORMS:
            eff_preset = "knight"

        base = dict(SABER_FORM_PROFILES.get(self.form_id) or SABER_FORM_PROFILES[eff_preset])
        eff_name = (
            self.display_name
            or str(meta.get("display_name") or "").strip()
            or str(loaded.get("display_name") or loaded.get("name") or "").strip()
            or (base["name"] if is_builtin else self.form_id)
        )
        eff_role = (
            self.role_title
            or str(meta.get("role_title") or "").strip()
            or str(loaded.get("role_title") or loaded.get("role") or loaded.get("role_summary") or "").strip()
            or base["role"]
        )
        eff_persona = (
            self.persona_prompt
            or str(meta.get("persona_prompt") or "").strip()
            or str(loaded.get("persona_prompt") or loaded.get("persona") or loaded.get("persona_focus") or "").strip()
            or (
                base["persona"]
                if is_builtin
                else f"你当前以自定义角色「{eff_name}（{self.form_id} · {eff_role}）」驻守本机，继承「{base['name']}」的协同职责并遵循 Avalon 宪章红线。"
            )
        )
        eff_en = (
            str(meta.get("en") or loaded.get("en") or "").strip()
            or (base["en"] if is_builtin else f"Custom ({eff_preset.title()})")
        )
        return {
            "id": self.form_id,
            "name": eff_name,
            "en": eff_en,
            "role": eff_role,
            "persona": eff_persona,
            "skill_name": str(loaded.get("skill_name") or (base["skill_name"] if is_builtin else f"{eff_name} Coordination")),
            "skill_desc": str(loaded.get("skill_desc") or (base["skill_desc"] if is_builtin else f"Coordinate tasks as {eff_name} ({eff_role}) across Avalon.")),
            "visual_preset": eff_preset,
        }

    @property
    def a2a_auth_required(self) -> bool:
        if self.require_a2a_auth is not None:
            return bool(self.require_a2a_auth)
        return True

    def read_remote_a2a_token(self) -> str:
        """Read optional Bearer token for outbound RemoteA2aAgent calls without persisting it."""
        if self.remote_a2a_token_env:
            env_val = os.environ.get(self.remote_a2a_token_env, "").strip()
            if env_val:
                return env_val
        return self.read_bearer_token()

    @property
    def revocation_marker(self) -> Path:
        """Marker file touched when the owner revokes Saber's charter."""
        return self.state_dir / f"{self.actor}.revoked"

    @property
    def a2a_card_url(self) -> str:
        return f"http://{self.host}:{self.port}/.well-known/agent.json"

    @property
    def rpc_url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def read_bearer_token(self) -> str:
        """Read the RelayDesk bearer token from token_file without ever logging or storing it."""
        path = self.token_file
        if path is None or not path.is_file():
            return ""
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _resolve_custom_owner_token_file(self) -> Path | None:
        """Resolve custom owner_id token path from identities.json when owner_id != 'owner'."""
        id_file = self.state_dir / "identities.json"
        if not id_file.is_file():
            return None
        try:
            raw = json.loads(id_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        for actor_id, info in raw.items():
            if not isinstance(info, dict):
                continue
            if str(info.get("role") or "").strip().lower() != "user":
                continue
            kind = str(info.get("member_kind") or "").strip().lower()
            if kind in {"collaborator", "byoa_agent", "host_agent", "agent"}:
                continue
            if info.get("collaborator") or info.get("is_collaborator") or info.get("archived"):
                continue
            clean_id = str(actor_id or "").strip()
            if clean_id and "/" not in clean_id and "\\" not in clean_id and ".." not in clean_id:
                cand = self.state_dir / "tokens" / clean_id
                if cand.is_file():
                    return cand
        return None

    def read_owner_token(self) -> str:
        """Read RelayDesk owner bearer token only for read-only/legacy test fallback when tokens/saber is absent."""
        candidates: list[Path] = []
        if self.owner_token_file is not None:
            candidates.append(self.owner_token_file)
        custom = self._resolve_custom_owner_token_file()
        if custom is not None and custom not in candidates:
            candidates.append(custom)
        for path in candidates:
            if not path.is_file():
                continue
            try:
                tok = path.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
            except OSError:
                continue
        return ""

    def read_daemon_tokens(self) -> tuple[str, ...]:
        """Return valid local bearer tokens accepted by :8779 Saber daemon (privilege-separated NEW-P0-05).

        When `.relay/tokens/saber` (or explicit `auth_token_env`) exists, ONLY those dedicated high-entropy
        tokens are accepted — `tokens/owner` (which may hold a weak web login passphrase) is NEVER accepted.
        Fallback to `tokens/owner` occurs ONLY in read-only or pure legacy test directories lacking `tokens/saber`.
        """
        dedicated: list[str] = []
        saber_tok = self.read_bearer_token()
        env_tok = os.environ.get(self.auth_token_env, "").strip() if self.auth_token_env else ""
        for candidate in (saber_tok, env_tok):
            if candidate and candidate not in dedicated:
                dedicated.append(candidate)
        if dedicated:
            return tuple(dedicated)
        # Legacy/read-only compatibility fallback ONLY when no dedicated saber token exists.
        owner_tok = self.read_owner_token()
        return (owner_tok,) if owner_tok else ()

    def ensure_daemon_token(self) -> str:
        """Always ensure a dedicated 32-byte random `.relay/tokens/saber` (0o600) exists regardless of `tokens/owner`."""
        existing_saber = self.read_bearer_token()
        if existing_saber:
            return existing_saber
        target = self.token_file
        if target is None:
            return ""
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            generated = secrets.token_urlsafe(32)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            try:
                fd = os.open(str(target), flags, 0o600)
                try:
                    os.write(fd, (generated + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
                try:
                    os.chmod(str(target), 0o600)
                except OSError:
                    pass
                return generated
            except FileExistsError:
                current = self.read_bearer_token()
                if current:
                    return current
                # Empty placeholder file: atomically populate with 32-byte random token.
                tmp_path = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
                fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.write(fd, (generated + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
                try:
                    atomic_replace(tmp_path, target)
                except OSError:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return ""
                try:
                    os.chmod(str(target), 0o600)
                except OSError:
                    pass
                return generated
        except OSError:
            return ""

    def read_gateway_api_key(self) -> str:
        """Read the Avalon Model Gateway API key from environment without persisting it."""
        if not self.gateway_key_env:
            return ""
        return os.environ.get(self.gateway_key_env, "").strip()

    def is_revoked_marker_present(self) -> bool:
        try:
            return self.revocation_marker.is_file()
        except OSError:
            return False

    def safe_summary(self) -> dict[str, Any]:
        """Return a non-secret summary suitable for diagnostics and status payloads."""
        return {
            "actor": self.actor,
            "form_id": self.form_id,
            "form_name": self.form_profile["name"],
            "node_id": self.node_id,
            "node_name": self.node_name,
            "app_name": self.app_name,
            "state_dir": str(self.state_dir),
            "db_path": str(self.db_path),
            "relay_url": self.relay_url,
            "mcp_url": self.mcp_url,
            "gateway_url": self.gateway_url,
            "gateway_key_env": self.gateway_key_env,
            "model": self.model,
            "host": self.host,
            "port": self.port,
            "remote_a2a_count": len(self.remote_a2a_urls),
            "a2a_card_url": self.a2a_card_url,
            "a2a_auth_required": self.a2a_auth_required,
            "enable_heartbeat": self.enable_heartbeat,
            "heartbeat_interval_seconds": self.heartbeat_interval_seconds,
            "has_token_file": bool(self.token_file and self.token_file.is_file()),
        }


def ensure_daemon_token(state_dir: str | Path, *, actor: str = "saber") -> str:
    """Module-level helper: always ensure dedicated 32-byte random `<state_dir>/tokens/<actor>` (0o600)."""
    cfg = SaberConfig(state_dir=Path(state_dir), actor=actor)
    return cfg.ensure_daemon_token()


def read_daemon_tokens(
    state_dir: str | Path,
    *,
    actor: str = "saber",
    auth_token_env: str = "",
) -> tuple[str, ...]:
    """Module-level helper: strictly prefer `<state_dir>/tokens/<actor>` when present (rejects weak owner password)."""
    cfg = SaberConfig(state_dir=Path(state_dir), actor=actor, auth_token_env=auth_token_env)
    return cfg.read_daemon_tokens()
