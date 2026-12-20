"""Initialize isolated model profiles, detect local agent configs, or print client snippets."""
import argparse
import errno
import json
import os
from pathlib import Path
import re
import shlex
import stat
import tempfile
import tomllib

from .fs_compat import atomic_replace, ensure_private_dir, private_tempdir
from .model_gateway import ENV, MODELS
from .pair_client import private_directory


PROFILES = {"codex": "responses", "hermes": "chat", "claude": "messages"}
MANAGED_BEGIN = "# BEGIN AVALON GATEWAY"
MANAGED_END = "# END AVALON GATEWAY"
PATCHABLE_CLIENTS = frozenset({"codex", "claude", "hermes", "gemini", "openai"})


def profile_files(port):
    routes = {}
    for client, protocol in PROFILES.items():
        prefix = f"RELAY_{client.upper()}_UPSTREAM"
        routes["relay-" + client] = {"model_env": prefix + "_MODEL", "base_url_env": prefix + "_BASE",
                                     "api_key_env": prefix + "_KEY", "protocols": [protocol]}
    return {
        "gateway.json": json.dumps({"enabled_models_env": "RELAYDESK_ENABLED_MODELS", "models": routes},
                                   indent=2) + "\n",
        "relaydesk.config.toml": snippet("codex", "relay-codex", port),
        "hermes.yaml": snippet("hermes", "relay-hermes", port),
        "claude.sh": "#!/bin/sh\n" + snippet("claude", "relay-claude", port),
    }


def existing_profiles(path, contents):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name != "nt" and (
            info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError("配置目录需由当前用户独占")
    if os.name == "nt":
        private_directory(path)
    for name, content in contents.items():
        file = path / name
        try:
            info = file.lstat()
            if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or (os.name != "nt" and (
                    info.st_uid != os.getuid() or info.st_mode & 0o077))
                    or info.st_size != len(content.encode()) or file.read_bytes() != content.encode()):
                raise ValueError("已有配置内容或权限有变化，原文件已保留：" + name)
        except FileNotFoundError:
            raise ValueError("目标目录已有内容且缺少配置文件，请选择独立的新目录") from None
    return "unchanged"


def initialize(directory, port=8771):
    """Publish all four complete files together; a repeated invocation checks the originals."""
    directory = Path(directory).absolute()
    contents = profile_files(port)
    ensure_private_dir(directory.parent, parents=True, exist_ok=True)
    if os.path.lexists(directory):
        return existing_profiles(directory, contents)
    with private_tempdir(directory.parent, prefix=".model-profiles-") as tmp:
        stage = Path(tmp) / "profiles"
        private_directory(stage)
        for name, content in contents.items():
            mode = 0o700 if name == "claude.sh" else 0o600
            with os.fdopen(os.open(stage / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode), "wb") as writer:
                writer.write(content.encode())
                writer.flush()
                os.fsync(writer.fileno())
        try:
            os.rename(stage, directory)
        except OSError as error:
            if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            return existing_profiles(directory, contents)
    return "created"


def init_result(directory, status):
    return {"status": status, "directory": str(Path(directory).absolute()), "gateway": "gateway.json",
            "required": ["RELAYDESK_MODEL_KEY", "RELAYDESK_ENABLED_MODELS"],
            "selected_route_requirements": {
                "relay-" + client: [f"RELAY_{client.upper()}_UPSTREAM_{suffix}" for suffix in ("BASE", "MODEL", "KEY")]
                for client in PROFILES}}


def _format_gateway_url(port, host="127.0.0.1"):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid gateway port")
    raw = str(host if host is not None else "127.0.0.1").strip() or "127.0.0.1"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw) or any(ch in raw for ch in ("/", "\\", "@", "?", "#")):
        raise ValueError("invalid gateway host")
    if raw == "0.0.0.0":
        raw = "127.0.0.1"
    elif raw == "::":
        raw = "::1"
    url_host = f"[{raw}]" if ":" in raw and not raw.startswith("[") else raw
    return f"http://{url_host}:{port}"


def snippet(client, model, port, *, host="127.0.0.1"):
    if not MODELS.fullmatch(model) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid model alias or port")
    url = _format_gateway_url(port, host=host)
    quoted = json.dumps(model)
    if client == "codex":
        return f"""model_provider = "relaydesk"
model = {quoted}

[model_providers.relaydesk]
name = "RelayDesk"
base_url = "{url}/v1"
env_key = "RELAYDESK_MODEL_KEY"
wire_api = "responses"
supports_websockets = false
"""
    if client == "hermes":
        return f"""model_aliases:
  relaydesk:
    provider: custom
    model: {quoted}
    base_url: "{url}/v1"
    key_env: RELAYDESK_MODEL_KEY
"""
    if client == "claude":
        # Environment is scoped to the command; do not persist or copy a gateway credential.
        return "\n".join([
            'ANTHROPIC_BASE_URL=' + shlex.quote(url) + ' \\',
            'ANTHROPIC_AUTH_TOKEN="${RELAYDESK_MODEL_KEY:?set the local model gateway key}" \\',
            'ANTHROPIC_API_KEY= \\',
            *(f'ANTHROPIC_DEFAULT_{group}_MODEL={shlex.quote(model)} ' + chr(92)
              for group in ("HAIKU", "SONNET", "OPUS")),
            "claude --model " + shlex.quote(model), ""])
    if client == "openai":
        return "\n".join([
            f'export OPENAI_BASE_URL={shlex.quote(url + "/v1")}',
            'export OPENAI_API_KEY="${RELAYDESK_MODEL_KEY:?set the local model gateway key}"',
            f'export OPENAI_MODEL={shlex.quote(model)}',
            "",
        ])
    if client == "gemini":
        return "\n".join([
            f'export GOOGLE_GEMINI_BASE_URL={shlex.quote(url + "/v1beta")}',
            'export GEMINI_API_KEY="${RELAYDESK_MODEL_KEY:?set the local model gateway key}"',
            f'export GEMINI_MODEL={shlex.quote(model)}',
            "",
        ])
    raise ValueError("unsupported client")


def pool_template():
    """Return an example BYOK multi-upstream failover + local model gateway plugin config (env vars only)."""
    return {
        "plugins": [
            {"type": "usage_metrics"},
            {"type": "privacy_guard", "mode": "mask"},
            {"type": "rate_limit", "rpm": 60},
            {"type": "model_rewrite", "rules": [
                {"match": "default-chat*", "to": "default-chat"},
                {"match": "work-pool*", "to": "smart-pool"},
            ]},
            {"type": "header_inject", "headers": {"X-Title": "Avalon-Gateway"}},
        ],
        "models": {
            "default-chat": {
                "model_env": "PRIMARY_UPSTREAM_MODEL",
                "base_url_env": "PRIMARY_UPSTREAM_BASE",
                "api_key_env": "PRIMARY_UPSTREAM_KEY",
                "protocols": ["chat", "responses"],
            },
            "claude-official": {
                "model_env": "FALLBACK_UPSTREAM_MODEL",
                "base_url_env": "FALLBACK_UPSTREAM_BASE",
                "api_key_env": "FALLBACK_UPSTREAM_KEY",
                "protocols": ["messages"],
                "translation_max_tokens": 4096,
            },
            "smart-pool": {
                "strategy": "smart",
                "stays": "auto",
                "cooldown_seconds": 60,
                "retry_statuses": [429, 500, 502, 503, 504],
                "upstreams": [
                    {
                        "name": "primary-provider",
                        "model_env": "PRIMARY_UPSTREAM_MODEL",
                        "base_url_env": "PRIMARY_UPSTREAM_BASE",
                        "api_key_env": "PRIMARY_UPSTREAM_KEY",
                        "protocols": ["chat", "responses"],
                        "weight": 2.0,
                    },
                    {
                        "name": "fallback-provider",
                        "model_env": "FALLBACK_UPSTREAM_MODEL",
                        "base_url_env": "FALLBACK_UPSTREAM_BASE",
                        "api_key_env": "FALLBACK_UPSTREAM_KEY",
                        "protocols": ["messages"],
                        "translation_max_tokens": 4096,
                        "weight": 1.0,
                    },
                ],
            },
        },
    }


# ---------------------------------------------------------------------------
# Read-only Local Agent Config Detection & Atomic Surgical Patching + Rollback
# ---------------------------------------------------------------------------

def _backup_path(config_path):
    p = Path(config_path)
    return p.with_name(p.name + ".avalon-backup")


def _created_marker_path(config_path):
    p = Path(config_path)
    return p.with_name(p.name + ".avalon-created")


def _looks_patched(path):
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
            return False
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return (
        MANAGED_BEGIN in text
        or "[model_providers.relaydesk]" in text
        or '"avalon_gateway"' in text
        or "RELAYDESK_MODEL_KEY" in text
    )


def detect_agents(home=None):
    """Read-only scan of standard local agent config files (never mutates any file)."""
    base = Path(home).expanduser().resolve() if home is not None else Path.home()
    hermes_primary = base / ".hermes" / "config.yaml"
    hermes_alt = base / ".config" / "hermes" / "config.yaml"
    hermes_path = hermes_primary if hermes_primary.exists() or not hermes_alt.exists() else hermes_alt

    candidates = {
        "codex": base / ".codex" / "config.toml",
        "claude": base / ".claude" / "settings.json",
        "hermes": hermes_path,
        "gemini": base / ".gemini" / "settings.json",
        "opencode": base / ".config" / "opencode" / "opencode.json",
    }
    found = {}
    for client, path in candidates.items():
        is_reg = path.is_file() and not path.is_symlink()
        backup = _backup_path(path)
        created = _created_marker_path(path)
        found[client] = {
            "client": client,
            "path": str(path),
            "exists": is_reg,
            "backup_exists": (backup.is_file() and not backup.is_symlink()) or (created.is_file() and not created.is_symlink()),
            "patched": _looks_patched(path) if is_reg else False,
        }
    return found


def _atomic_write(target, data, *, mode=0o600):
    target = Path(target)
    ensure_private_dir(target.parent, parents=True, exist_ok=True)
    if os.path.lexists(target) and target.is_symlink():
        raise ValueError(f"refusing to write through symlink: {target}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.avalon-tmp-", dir=target.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _patch_codex_toml(orig_text, *, model, port, env_key, host="127.0.0.1"):
    if orig_text.strip():
        try:
            tomllib.loads(orig_text)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"existing codex TOML is invalid: {exc}") from None

    lines = orig_text.splitlines(keepends=True)
    first_table = next((i for i, line in enumerate(lines) if re.match(r"^\s*\[", line)), len(lines))
    header_lines = lines[:first_table]
    rest_lines = lines[first_table:]

    def _upsert_top(block_lines, key, value_literal):
        pat = re.compile(rf"^(\s*{re.escape(key)}\s*=).*$")
        for idx, ln in enumerate(block_lines):
            if pat.match(ln):
                block_lines[idx] = f"{key} = {value_literal}\n"
                return block_lines
        return [f"{key} = {value_literal}\n"] + block_lines

    header_lines = _upsert_top(header_lines, "model_provider", '"relaydesk"')
    header_lines = _upsert_top(header_lines, "model", json.dumps(model))

    # Strip any previous [model_providers.relaydesk] section without touching other sections.
    cleaned_rest = []
    skip = False
    for ln in rest_lines:
        if re.match(r"^\s*\[", ln):
            skip = bool(re.match(r"^\s*\[\s*model_providers\.relaydesk\s*\]\s*(?:#.*)?$", ln))
        if not skip:
            cleaned_rest.append(ln)

    base_url = _format_gateway_url(port, host=host)
    provider_block = (
        "\n[model_providers.relaydesk]\n"
        'name = "RelayDesk"\n'
        f'base_url = "{base_url}/v1"\n'
        f'env_key = {json.dumps(env_key)}\n'
        'wire_api = "responses"\n'
        "supports_websockets = false\n"
    )
    combined = "".join(header_lines).rstrip("\n")
    rest_str = "".join(cleaned_rest).strip("\n")
    parts = [p for p in (combined, rest_str, provider_block.strip("\n")) if p]
    patched = "\n\n".join(parts) + "\n"
    tomllib.loads(patched)
    return patched


def _patch_json_settings(orig_text, *, client, model, port, env_key, host="127.0.0.1"):
    if orig_text.strip():
        data = json.loads(orig_text)
        if not isinstance(data, dict):
            raise ValueError(f"{client} settings file must contain a JSON object")
    else:
        data = {}

    url = _format_gateway_url(port, host=host)
    env_section = data.get("env")
    if env_section is None:
        env_section = {}
    elif not isinstance(env_section, dict):
        raise ValueError(f"{client} settings 'env' must be a JSON object")
    env_section = dict(env_section)

    if client == "claude":
        env_section["ANTHROPIC_BASE_URL"] = url
        env_section["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = model
        env_section["ANTHROPIC_DEFAULT_SONNET_MODEL"] = model
        env_section["ANTHROPIC_DEFAULT_OPUS_MODEL"] = model
        data["env"] = env_section
        data["model"] = model
        data["avalon_gateway"] = {"host": host, "port": port, "model": model, "env_key": env_key} if host != "127.0.0.1" else {"port": port, "model": model, "env_key": env_key}
    elif client == "gemini":
        env_section["GOOGLE_GEMINI_BASE_URL"] = f"{url}/v1beta"
        env_section["GEMINI_MODEL"] = model
        data["env"] = env_section
        data["avalon_gateway"] = {"host": host, "port": port, "model": model, "env_key": env_key} if host != "127.0.0.1" else {"port": port, "model": model, "env_key": env_key}
    else:
        data["base_url"] = f"{url}/v1"
        data["model"] = model
        data["api_key_env"] = env_key
        data["avalon_gateway"] = {"host": host, "port": port, "model": model, "env_key": env_key} if host != "127.0.0.1" else {"port": port, "model": model, "env_key": env_key}
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _upsert_managed_block(orig_text, managed_body):
    block = f"{MANAGED_BEGIN}\n{managed_body.rstrip()}\n{MANAGED_END}\n"
    pattern = re.compile(
        rf"{re.escape(MANAGED_BEGIN)}.*?{re.escape(MANAGED_END)}\r?\n?",
        re.DOTALL,
    )
    if pattern.search(orig_text):
        return pattern.sub(block, orig_text, count=1)
    if orig_text and not orig_text.endswith("\n"):
        orig_text += "\n"
    if orig_text.strip():
        return orig_text + "\n" + block
    return block


def patch_agent_config(
    client,
    config_path,
    *,
    model="smart-pool",
    port=8771,
    host="127.0.0.1",
    env_key="RELAYDESK_MODEL_KEY",
    create_if_missing=True,
):
    """Atomically patch an agent config file with lossless .avalon-backup rollback."""
    if client not in PATCHABLE_CLIENTS:
        raise ValueError(f"unsupported client for patching: {client}")
    if not isinstance(model, str) or not MODELS.fullmatch(model):
        raise ValueError("invalid model alias")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid gateway port")
    url = _format_gateway_url(port, host=host)
    if not isinstance(env_key, str) or not ENV.fullmatch(env_key):
        raise ValueError("invalid environment variable name")

    target = Path(config_path)
    backup = _backup_path(target)
    created_marker = _created_marker_path(target)
    for p in (target, backup, created_marker):
        if os.path.lexists(p) and p.is_symlink():
            raise ValueError(f"refusing to operate on symlink: {p}")

    existed = target.exists()
    if existed:
        if not target.is_file():
            raise ValueError(f"config path is not a regular file: {target}")
        orig_bytes = target.read_bytes()
        orig_mode = stat.S_IMODE(target.stat().st_mode) if os.name != "nt" else 0o600
        orig_text = orig_bytes.decode("utf-8")
        if not backup.exists() and not created_marker.exists():
            _atomic_write(backup, orig_bytes, mode=orig_mode)
    else:
        if not create_if_missing:
            raise FileNotFoundError(f"config file does not exist: {target}")
        orig_mode = 0o600
        orig_text = ""

    if client == "codex":
        patched_text = _patch_codex_toml(orig_text, model=model, port=port, env_key=env_key, host=host)
    elif client in {"claude", "gemini"}:
        patched_text = _patch_json_settings(orig_text, client=client, model=model, port=port, env_key=env_key, host=host)
    elif client == "hermes":
        hermes_body = (
            "model_aliases:\n"
            "  relaydesk:\n"
            "    provider: custom\n"
            f"    model: {json.dumps(model)}\n"
            f'    base_url: "{url}/v1"\n'
            f"    key_env: {env_key}\n"
        )
        patched_text = _upsert_managed_block(orig_text, hermes_body)
    else:
        if target.suffix.lower() == ".json":
            patched_text = _patch_json_settings(orig_text, client=client, model=model, port=port, env_key=env_key, host=host)
        else:
            openai_body = (
                f'export OPENAI_BASE_URL="{url}/v1"\n'
                f'export OPENAI_API_KEY="${{{env_key}:?set the local model gateway key}}"\n'
                f'export OPENAI_MODEL={json.dumps(model)}\n'
            )
            patched_text = _upsert_managed_block(orig_text, openai_body)

    _atomic_write(target, patched_text.encode("utf-8"), mode=orig_mode)
    if not existed and not backup.exists() and not created_marker.exists():
        _atomic_write(created_marker, b"avalon-created\n", mode=0o600)

    return {
        "status": "patched",
        "client": client,
        "path": str(target),
        "backup": str(backup) if backup.exists() else None,
        "created_new": created_marker.exists(),
    }


def restore_agent_config(config_path):
    """Atomically roll back a patched agent config using its .avalon-backup (or remove newly created file)."""
    target = Path(config_path)
    backup = _backup_path(target)
    created_marker = _created_marker_path(target)
    for p in (target, backup, created_marker):
        if os.path.lexists(p) and p.is_symlink():
            raise ValueError(f"refusing to operate on symlink: {p}")

    if backup.is_file():
        orig_bytes = backup.read_bytes()
        orig_mode = stat.S_IMODE(backup.stat().st_mode) if os.name != "nt" else 0o600
        _atomic_write(target, orig_bytes, mode=orig_mode)
        backup.unlink()
        return {"status": "restored", "path": str(target), "backup": str(backup)}

    if created_marker.is_file():
        if target.exists():
            target.unlink()
        created_marker.unlink()
        return {"status": "removed_created", "path": str(target)}

    raise FileNotFoundError(f"no .avalon-backup found for {target}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", nargs="?", choices=["init", "print", "pool-template", "detect"], default="print")
    parser.add_argument("--directory", type=Path, default=Path(".relay/model-profiles"))
    parser.add_argument("--client", choices=["codex", "hermes", "claude", "openai", "gemini"])
    parser.add_argument("--model")
    parser.add_argument("--port", default=8771, type=int)
    args = parser.parse_args()
    if args.operation == "detect":
        print(json.dumps(detect_agents(), ensure_ascii=False, indent=2))
        return
    if args.operation == "pool-template":
        print(json.dumps(pool_template(), ensure_ascii=False, indent=2))
        return
    if args.operation == "init":
        if args.client or args.model:
            parser.error("init 生成三个隔离配置，无需 --client 或 --model")
        print(json.dumps(init_result(args.directory, initialize(args.directory, args.port)), ensure_ascii=False, indent=2))
        return
    if not args.model:
        parser.error("print 需要 --model")
    for client in [args.client] if args.client else ["codex", "hermes", "claude"]:
        if not args.client:
            print("# " + client)
        print(snippet(client, args.model, args.port))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from None
