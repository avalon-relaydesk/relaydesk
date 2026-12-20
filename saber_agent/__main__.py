"""CLI entry point for Saber Personal Coordinating Agent Sidecar (`python -m saber_agent`)."""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import signal
import sys
import threading

from desk.runtime import OwnerBusy
from .agent import HAS_GOOGLE_ADK, SaberRuntime, agent_card_to_dict, build_a2a_agent_card
from .config import SaberConfig
from .daemon import SaberDaemonServer
from .guardrails import ALL_BUILTIN_TOOLS
from .skills_loader import SkillsRegistry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m saber_agent",
        description="Avalon v3.1 Saber Personal Coordinating Agent Sidecar (Google ADK + A2A v1.0).",
    )
    parser.add_argument("--state", type=Path, default=Path(".relay"), help="Avalon state directory")
    parser.add_argument("--db", type=Path, default=None, help="Override Saber SQLite DB path")
    parser.add_argument("--actor", default="saber", help="RelayDesk actor identity for Saber")
    parser.add_argument("--form", default="knight", help="Saber persona role or custom 2-32 char slug")
    parser.add_argument("--node-id", default="", help="Federated Avalon node identifier")
    parser.add_argument("--node-name", default="", help="Federated Avalon node display name")
    parser.add_argument("--persona-file", type=Path, default=None, help="Optional JSON file with custom persona definitions")
    parser.add_argument("--display-name", default="", help="Optional custom persona display name")
    parser.add_argument("--role-title", default="", help="Optional custom persona role title")
    parser.add_argument("--persona-prompt", default="", help="Optional custom persona system prompt")
    parser.add_argument("--visual-preset", default="", help="Fallback visual preset (knight|scholar|traveler|explorer|poet)")
    parser.add_argument("--token-file", type=Path, default=None, help="Path to Saber bearer token file")
    parser.add_argument("--relay-url", default="http://127.0.0.1:8765", help="RelayDesk loopback URL")
    parser.add_argument("--mcp-url", default="http://127.0.0.1:8775/mcp", help="Avalon MCP HTTP endpoint")
    parser.add_argument("--enable-mcp", action="store_true", help="Attach ADK McpToolset when reachable")
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8771/v1", help="Avalon Model Gateway base URL")
    parser.add_argument("--gateway-key-env", default="RELAYDESK_MODEL_KEY", help="Env var for gateway API key")
    parser.add_argument("--model", default="smart-pool", help="Model alias routed through Avalon Model Gateway")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback bind host (127.0.0.1/localhost/::1)")
    parser.add_argument("--port", type=int, default=8779, help="Loopback HTTP daemon port")
    parser.add_argument(
        "--remote-a2a",
        action="append",
        default=[],
        help="Optional remote A2A peer base URL or card URL (repeatable)",
    )
    parser.add_argument("--remote-a2a-ca", type=Path, default=None, help="Optional private CA PEM for RemoteA2aAgent")
    parser.add_argument("--remote-a2a-token-env", default="", help="Optional env var holding Bearer token for RemoteA2aAgent")
    parser.add_argument("--no-sse", action="store_true", help="Disable background Relay SSE reactor")
    parser.add_argument("--no-gateway", action="store_true", help="Force deterministic fallback LLM")
    parser.add_argument(
        "--native-lite",
        action="store_true",
        help="Force zero-dependency stdlib native-lite kernel even when google-adk is installed",
    )
    parser.add_argument(
        "--print-card",
        action="store_true",
        help="Print Saber's A2A AgentCard JSON and exit without starting the HTTP server",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if sys.stdout is None or sys.stderr is None:
        from desk.fs_compat import ensure_headless_stdio

        ensure_headless_stdio(args.state / "saber.log")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config = SaberConfig(
        state_dir=args.state,
        db_path=args.db,
        actor=args.actor,
        form_id=args.form,
        node_id=args.node_id,
        node_name=args.node_name,
        persona_file=args.persona_file,
        display_name=args.display_name,
        role_title=args.role_title,
        persona_prompt=args.persona_prompt,
        visual_preset=args.visual_preset,
        token_file=args.token_file,
        relay_url=args.relay_url,
        mcp_url=args.mcp_url,
        gateway_url=args.gateway_url,
        gateway_key_env=args.gateway_key_env,
        model=args.model,
        host=args.host,
        port=args.port,
        remote_a2a_urls=tuple(args.remote_a2a or ()),
        remote_a2a_ca_file=args.remote_a2a_ca,
        remote_a2a_token_env=args.remote_a2a_token_env,
        enable_mcp=bool(args.enable_mcp),
        enable_sse=not bool(args.no_sse),
        prefer_gateway=not bool(args.no_gateway),
    )

    if args.print_card:
        skills_reg = SkillsRegistry(repo_root=config.workspace_root, state_dir=config.state_dir)
        tools_list = sorted(ALL_BUILTIN_TOOLS)
        mode = "native-lite"
        card = build_a2a_agent_card(
            config,
            force_native_lite=True,
            skills_registry=skills_reg,
            supported_tools=tools_list,
        )
        print(
            json.dumps(
                agent_card_to_dict(
                    card,
                    config=config,
                    skills_registry=skills_reg,
                    supported_tools=tools_list,
                    runtime_mode=mode,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    try:
        runtime = SaberRuntime(config, force_native_lite=bool(args.native_lite))
        daemon = SaberDaemonServer(runtime)
    except OwnerBusy as exc:
        print(f"Saber 启动失败：{exc}", file=sys.stderr, flush=True)
        return 2
    stop_once = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        if stop_once.is_set():
            return
        stop_once.set()
        logging.getLogger("saber_agent").info("Received signal %s; shutting down Saber sidecar...", signum)
        threading.Thread(target=daemon.close_cleanly, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except ValueError:
            pass

    logging.getLogger("saber_agent").info(
        "Saber sidecar (%s) listening on %s (actor=%s, relay=%s, journal=%s)",
        runtime.runtime_mode,
        daemon.base_url,
        config.actor,
        config.relay_url,
        runtime.session_service.journal_mode,
    )
    try:
        daemon.serve_until_stopped()
    except OwnerBusy as exc:
        print(f"Saber 启动失败：{exc}", file=sys.stderr, flush=True)
        return 2
    except KeyboardInterrupt:
        daemon.close_cleanly()
    return 0


if __name__ == "__main__":
    sys.exit(main())
