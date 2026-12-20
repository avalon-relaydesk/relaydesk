# Avalon Multi-Agent Ecosystem, Edge Relay & Email Bridge

Avalon / RelayDesk connects heterogeneous local coding agents, personal AI assistants, cross-device peers, and remote OAuth 2.1 MCP connectors while enforcing two core invariants:

1. **Zero Public Inbound Ports on the User's PC**: Local Avalon binds strictly to loopback (`127.0.0.1`) for normal operation. Remote connectivity uses an **outbound-only** authenticated tunnel to a self-hosted Edge Relay.
2. **Default Zero-Sharing & Privacy Hygiene**: Every public status payload, diff preview, and read-only brief masks home directories (`~`), omits secrets/tokens, and scrubs `PRIVATE_MATERIAL` patterns before leaving the local machine.

---

## 1. Unified Personal & Coding Agent Adapter Hub (`desk/agent_adapters.py`)

Avalon provides a unified read-only detection, snippet generator, and atomic backup-first config sync layer across local coding CLIs, personal agents, and bridges.

### Connect Google Antigravity and OpenCode

**反重力与 OpenCode 怎么接入**　先用独立的演示项目。机主打开「Agent 接入」，选择客户端，预览将要变更的文件。为各执行方分别授权，核对角色和项目范围。完成一条最小交接并看到执行方确认后，再考虑配置模型路由。

- **Google Antigravity (反重力, `agy`)** · Follow the [Codex and Antigravity handoff](avalon-mcp-handoff.md). The adapter recognizes `agy` and `antigravity`. Check which MCP config file the client actually reads. The optional Gemini gateway configuration uses environment variables.
- **OpenCode** · Preview the remote `mcp` entry for `opencode.json`, confirm the relay endpoint and the intended identity, then reload the client. Check the MCP tool list and read a handoff for the assigned project. Use a separate credential if you also opt into the model gateway.

These are adapter capabilities. Client releases, OS permissions and connection methods vary. A detected binary or a generated snippet alone does not prove a live handoff.

### Supported agents and adapter formats

| Agent ID | Name | Category | Default Config Path (Masked) | MCP Transport | Model Gateway | Sync Format |
| --- | --- | --- | --- | --- | --- | --- |
| `codex` | Codex CLI | `coding` | `~/.codex/config.toml` | Streamable HTTP (`[mcp_servers.*]`) | OpenAI Responses (`/v1`) | TOML (`tomllib`-validated) |
| `antigravity` | Google Antigravity / 反重力 (`agy`) | `coding` | `~/.gemini/config/mcp_config.json` | Streamable HTTP (`mcpServers.*.serverUrl`) | Gemini `/v1beta` (env) | JSON |
| `claude` | Claude Code | `coding` | `~/.claude/settings.json` | Streamable HTTP (`mcpServers.*`) | Anthropic Messages | JSON |
| `hermes` | Hermes Agent | `personal` | `~/.hermes/config.yaml` | Streamable HTTP (`mcp_servers`) | OpenAI Chat (`/v1`) | YAML managed block |
| `opencode` | OpenCode | `coding` | `~/.config/opencode/opencode.json` | Remote MCP (`mcp.*`) | OpenAI Chat (`/v1`) | JSON |
| `openclaw` | OpenClaw | `personal` | `~/.openclaw/openclaw.json` | Streamable HTTP (`mcp.servers.*`) | OpenAI Completions (`/v1`) | Strict-schema JSON |
| `gemini-cli` | Gemini CLI (`@google/gemini-cli`) | `coding` | `~/.gemini/settings.json` | Streamable HTTP (`mcpServers.*`) | Gemini `/v1beta` | JSON |
| `goose` | Goose CLI | `coding` | `~/.config/goose/config.yaml` | Streamable HTTP (`extensions.*`) | OpenAI Compatible (`/v1`) | YAML managed block |
| `aider` | Aider | `coding` | `~/.aider.conf.yml` | Bridge / CLI | OpenAI Compatible (`/v1`) | YAML managed block |
| `windows-peer` | Windows Paired Receiver | `bridge` | `internal` | Paired LAN Relay | — | Paired grant registry |
| `feishu` | Feishu / Lark Bridge | `bridge` | `internal` | Event / Bot Bridge | — | Local state config |
| `email-instinct` | Email / Instinct Bridge | `bridge` | `internal` | Maildir / EML + HTML Brief | — | Built-in |
| `edge-remote` | Cloud Edge MCP Connector | `cloud` | `internal` | OAuth 2.1 Streamable HTTP via Outbound Tunnel | — | Edge outbound client |

### CLI & API Usage

Inspect all adapters (privacy-safe; raw home paths are masked as `~`):

```bash
python3 -m desk.agent_adapters status
python3 -m desk.agent_adapters status --json
```

Preview a config diff without mutating any file (`dry_run=True` by default):

```bash
python3 -m desk.agent_adapters sync codex --mode both
python3 -m desk.agent_adapters sync gemini-cli --mode mcp
```

Apply atomically with lossless `.avalon-backup` creation (refuses symlinks and preserves permissions):

```bash
python3 -m desk.agent_adapters sync codex --mode both --apply
```

Web Console API endpoints (owner-only on local loopback):
- `GET /api/agents` — returns `{available, updated_at, summary, agents: [...]}` with zero raw host paths or credentials.
- `POST /api/agents/sync` — body `{"agent_id": "codex", "mode": "mcp"|"gateway"|"both", "dry_run": true}` returns unified diff, masked path, and ready-to-copy MCP/Gateway snippets.

### Isolated Testing of Extra Open-Source CLIs

To evaluate additional open-source agent CLIs without polluting system globals or Git tracked files, install them inside `.relay/agent-tools/` (covered by `.relay/` in `.gitignore`):

```bash
mkdir -p .relay/agent-tools/npm .relay/agent-tools/bin
npm --prefix .relay/agent-tools/npm install --no-audit --no-fund @google/gemini-cli
```

`desk/agent_adapters.py` automatically detects binaries in both system `PATH` and `.relay/agent-tools/`.

---

## 2. Zero-Inbound-Port Cloud Edge Relay (`desk/edge_relay.py` + `desk/edge_client.py`)

Open-source local Avalon runs purely locally with **zero public inbound ports**. When remote access is required—such as connecting a cloud OAuth 2.1 MCP client (e.g. a cloud OAuth 2.1 Custom Connector), receiving external email/bot webhooks, or checking status away from home—deploy `desk/edge_relay.py` on any self-hosted VPS, Fly.io machine, or Cloudflare container and connect local Avalon **outbound-only** via `desk/edge_client.py`.

### Topology

```text
Remote OAuth 2.1 MCP Client / Webhooks
              │
              │  HTTPS (OAuth 2.1 Bearer / Webhook HMAC)
              ▼
┌───────────────────────────────────────────────────────────┐
│  Self-Hosted Public Edge Relay (`desk/edge_relay.py`)     │
│  • GET  /.well-known/oauth-protected-resource             │
│  • GET  /.well-known/oauth-authorization-server           │
│  • POST /oauth/token  (PKCE S256 & client_credentials)    │
│  • POST /mcp          (Streamable HTTP JSON-RPC queue)    │
│  • POST /webhook/email & /webhook/bot                     │
│  • POST /edge/poll & /edge/reply (Node HMAC + replay chk) │
└──────────────────────────────▲────────────────────────────┘
                               │
                               │  OUTBOUND-ONLY HTTPS
                               │  (HMAC-SHA256 + timestamp)
                               │  ZERO inbound ports on PC!
                               │
┌──────────────────────────────┴────────────────────────────┐
│  Local Avalon PC (`desk/edge_client.py`)                  │
│  • Local mandate & tool allowlist (default: read-only)    │
│  • OAuth scope check before local dispatch                │
│  • Loopback-only forwarding to http://127.0.0.1:8775/mcp  │
│    or in-process RelayMCPBridge + local EmailBridge       │
└───────────────────────────────────────────────────────────┘
```

### Security Properties

- **Zero Inbound Ports**: Local `EdgeClient` only makes outbound HTTP(S) `POST /edge/poll` and `POST /edge/reply` requests, refuses HTTP redirects, and requires `https://` for any non-loopback Edge URL.
- **OAuth 2.1 Compliance**:
  - Unauthenticated `POST /mcp` returns `401` with `WWW-Authenticate: Bearer resource_metadata="..."` per RFC 9728 / MCP OAuth 2.1.
  - Authorization Code flow requires PKCE `S256` (rejects `plain`) and single-use codes.
  - Access tokens are short-lived (default 15 minutes) HMAC-SHA256 signed tokens bound to a single `node_id` and scope set.
- **Node Tunnel Integrity**: Every `/edge/poll` and `/edge/reply` request carries `X-Avalon-Node`, `X-Avalon-Timestamp`, and `X-Avalon-Signature: sha256=...` over `method\npath\ntimestamp\nsha256(body)` with a ±120s anti-replay window.
- **Defense-in-Depth Local Mandate Allowlist**: Even if a remote token carries broad claims, local `EdgeClient` independently enforces:
  1. Allowed JSON-RPC methods (`initialize`, `ping`, `notifications/initialized`, `tools/list`, `tools/call`).
  2. Allowed local tools (`DEFAULT_READ_TOOLS` by default: `relay_whoami`, `project_memory_list`, `handoff_inbox`, `roundtable_list`, `roundtable_read`). Write tools must be explicitly enabled by the owner.
  3. Filtered `tools/list` responses so remote clients only see allowlisted tools.

### Running Self-Hosted Edge Relay & Local Client

On the public edge host (behind TLS termination):

```bash
export AVALON_EDGE_SECRET="<high-entropy-shared-secret>"
python3 -m desk.edge_relay --host 127.0.0.1 --port 8790 --public-url https://edge.example.invalid --node-id local-avalon
```

On the local Avalon workstation (zero inbound ports):

```bash
export AVALON_EDGE_SECRET="<same-shared-secret>"
python3 -m desk.edge_client \
  --edge-url https://edge.example.invalid \
  --node-id local-avalon \
  --local-mcp-url http://127.0.0.1:8775/mcp \
  --token-file .relay/tokens/antigravity
```

Web Console status endpoint:
- `GET /api/edge/status` -> `{configured, connected, edge_url, mode: "local-only"|"edge-outbound", inbound_ports: 0, active_tunnels, node_id, allowed_tools, last_poll_at, note}`.

---

## 3. Instinct-Compatible Email & Read-Only HTML Bridge (`desk/email_bridge.py`)

Email-only Persona Assistants (such as Instinct) cannot attach directly to local stdio MCP servers. `desk/email_bridge.py` bridges them safely through two mechanisms:

1. **Maildir / EML Ingest & Outbound Queue (`EmailBridge`)**:
   - Scans `inbox/new/` for `.eml` files (or ingests raw RFC-822 messages from `/webhook/email`), strips quoted reply chains, scrubs `PRIVATE_MATERIAL`, masks email addresses for UI display, parses routing tags, and moves processed messages atomically to `inbox/cur/`.
   - Subject routing conventions:
     - `[Avalon][RT:<ref>] <topic>` -> targets Round Table `<ref>`
     - `[Avalon][HO:<ref>] <project>` -> targets Structured Handoff `<ref>`
   - Outbound messages are sanitized before being written atomically (`0600`) to `outbox/queued/<id>.eml` + metadata JSON, and archived to `outbox/sent/` via `mark_sent()`.
2. **Read-Only Sanitized HTML Brief Renderer (`render_agent_brief_html`)**:
   - Renders clean, semantic, script-free HTML (`<article data-avalon-kind="...">`) for both Round Tables and Structured Handoffs.
   - Explicitly displays **Shared (`Gave`)** and **Withheld** items alongside redaction counts.
   - Escapes all HTML entities, shortens raw UUIDs into non-UUID short handles, omits `<script>`, inline `on*=` attributes, inline `style=` attributes, and external links.
