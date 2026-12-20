# Avalon / RelayDesk Architecture

**Avalon / RelayDesk** is a self-hosted, auditable multi-agent collaboration relay, structured handoff/roundtable hub, and local model gateway built primarily on the Python 3.11+ standard library, SQLite, and a zero-dependency strict-CSP web console.

The system is organized into **three decoupled layers** with explicit authentication, privacy, and trust boundaries so that model traffic, cross-session collaboration, and cross-machine task execution never silently share credentials or context.

## Three-Layer System Overview

```mermaid
flowchart TB
    subgraph Clients["Human & Agent Surfaces"]
        WebUI["Web & Mobile HTTPS Console<br/>(web/app.js · roundtable.js · gateway.js · saber.js)"]
        Feishu["Feishu Bot Bridge<br/>(desk/feishu.py)"]
        LocalAgents["Local Coding Agents<br/>(Codex · Antigravity · Claude Code · Hermes)"]
        RemoteWin["Paired Windows Machine<br/>(Task Scheduler + Portable CPython Receiver)"]
    end

    subgraph L1["Layer 1: Local BYOK Model Gateway & Plugin Pipeline"]
        GW["Model Gateway Loopback HTTP<br/>(desk/model_gateway.py · :8771)"]
        Proto["Protocol Translator<br/>(OpenAI Chat · Responses · Anthropic · Gemini)"]
        Router["Multi-Upstream Router & Cooldowns<br/>(desk/model_router.py)"]
        Plugins["Ordered Plugin Pipeline<br/>(rewrite · privacy mask/block · rate limit · audit)"]
        UsageDB["Usage & Latency Ledger<br/>(desk/model_usage.py · SQLite)"]
        GWBridge["Owner Gateway Bridge<br/>(desk/gateway_bridge.py)"]
        GW --> Proto --> Router --> Plugins
        GW --> UsageDB
        GWBridge -. "Loopback status/usage/unrest<br/>(zero key egress)" .-> GW
    end

    subgraph L2["Layer 2: MCP On-Demand Handoff & Minimal Roundtable"]
        MCP["Unified MCP Server<br/>(desk/handoff_mcp.py · stdio & Streamable HTTP :8775)"]
        Handoff["Structured Handoff Ledger<br/>(desk/handoff_ledger.py · gave/withheld + pull)"]
        RT["Minimal Roundtable Engine<br/>(desk/roundtable.py · 1-3 AI + Human Moderator)"]
        MCP --> Handoff
        MCP --> RT
    end

    subgraph L3["Layer 3: Cross-Machine Relay Ledger & Windows Receiver"]
        RelayHTTP["Central Relay & Mobile HTTPS<br/>(desk/server.py :8765 · desk/mobile.py)"]
        CentralDB["Central Audit Ledger<br/>(desk/store.py · central.sqlite)"]
        PairTLS["Private LAN Pairing TLS Server<br/>(desk/pair.py · pair_registry.py · registry.sqlite)"]
        WinPkg["Portable x64 Receiver Builder<br/>(desk/windows_package.py)"]
        WinRun["Windows Logon Worker & Mailbox<br/>(windows_startup.py · pair_client.py · cloud_actor.py)"]
        RelayHTTP --> CentralDB
        RelayHTTP --> GWBridge
        RelayHTTP --> Handoff
        RelayHTTP --> RT
        PairTLS --> CentralDB
        WinRun -- "Outbound TLS poll & signed receipts" --> PairTLS
    end

    WebUI --> RelayHTTP
    Feishu --> RelayHTTP
    LocalAgents -- "Model API calls" --> GW
    LocalAgents -- "MCP tools (handoff_* / roundtable_*)" --> MCP
    RemoteWin --> WinRun
    WinPkg -. "SHA-256 + pinned-pubkey archive" .-> RemoteWin
```

---

## Layer 1: Local BYOK Model Gateway & Plugin Pipeline

The Model Gateway isolates vendor API credentials and upstream routing from every local agent client. Model calls stay strictly on loopback (`127.0.0.1:8771` by default) and use a dedicated gateway bearer credential (`RELAYDESK_MODEL_KEY`) independent of relay identities.

| Module | Responsibility |
| --- | --- |
| `desk/model_gateway.py` | Loopback HTTP/SSE server exposing OpenAI Chat (`/v1/chat/completions`), OpenAI Responses (`/v1/responses`), Anthropic Messages (`/v1/messages`), Google Gemini (`/v1beta/models/...`), and authenticated admin routes (`/v1/gateway/status`, `/v1/gateway/usage`, `/v1/gateway/unrest`, `/v1/gateway/reload`). |
| `desk/model_gateway_protocol.py` | Canonical intermediate representation translating JSON and streaming SSE across Chat, Responses, Messages, and Gemini while stripping foreign thinking signatures on cross-provider failover. |
| `desk/model_router.py` | Multi-upstream pool selection (`order`, `rotate`, `weight`, `least_used`, `fastest` EWMA TTFT/TPS, `cheapest`, `fit`, `drain`, `smart`), session affinity (`stays`), `Retry-After`-aware cooldown circuit breakers, conditional routing rules, and `auto/<model>` synthesis. |
| `desk/model_plugins.py` | Ordered hook pipeline (`before_route`, `on_select_upstream`, `before_upstream`, `on_stream_event`, `after_response`, `on_usage`, `on_error`) supporting built-in `model_rewrite`, `privacy_guard` (`block`, `redact`, and deterministic reversible `mask`), `rate_limit`, `usage_metrics`, `header_inject`, `audit_log`, and allowlisted external Python plugins. |
| `desk/model_usage.py` | Thread-safe SQLite request/token/latency/cost ledger (optional disk DB or in-memory) recording metadata only—never raw prompts or secrets. |
| `desk/model_config.py` | Generates isolated profile configs for Codex, Hermes, Claude Code, and OpenAI-compatible clients, plus read-only local agent detection and backup-protected atomic patching. |
| `desk/gateway_bridge.py` | Bridges owner-authenticated Web/Mobile API calls (`/api/gateway/*`) to the loopback model gateway with graceful offline fallback and strict zero-key egress. |

---

## Layer 2: MCP On-Demand Handoff & Minimal Roundtable

Layer 2 enables heterogeneous agents (Codex, Antigravity, Claude Code, Hermes) to hand off work cleanly and debate trade-offs with continuous human oversight.

### Structured On-Demand Handoff (`desk/handoff_ledger.py`)

- **Default zero sharing**: Sessions cannot read each other's raw transcript. Only the initiator, designated recipient, and owner can inspect a handoff record.
- **Explicit disclosure (`gave` + `withheld`)**: Both initial handoffs and follow-up context deliveries require listing what was shared and what was withheld (with reasons).
- **Pull-based clarification**: Recipients request missing context via structured `need` and `purpose` fields; the holder exercises discretion before releasing excerpts.
- **One-task-use lifecycle**: Context defaults to `storage_scope="task"` and auto-archives on `handoff_finish`. Only explicitly promoted conclusions enter shared project memory (`project_memory_list`).

### Minimal Roundtable (`desk/roundtable.py`)

- Hosts structured 1–3 participant AI discussions anchored to a project scope and goal.
- Human moderators can pause, interject, steer turns, and sign off on decisions while preserving explicit dissent from Web (`web/roundtable.js`), Mobile HTTPS (`desk/mobile.py`), or Feishu (`desk/feishu.py`).
- Any roundtable conclusion can be converted with one click into an auditable execution dispatch on the central relay ledger.

### Unified MCP Transport (`desk/handoff_mcp.py`)

- **Stdio transport (`serve`)**: Uses the official `mcp==2.3.0` Python SDK for local IDE/CLI MCP mounting (`handoff_*`, `roundtable_*`, `project_memory_*`, `relay_whoami`).
- **Streamable HTTP transport (`serve-http`)**: Standard JSON-RPC 2.0 over `POST /mcp` (default `127.0.0.1:8775`) authenticating each caller's `Authorization: Bearer <actor_token>` directly against `/api/me` on the relay, enabling shared multi-client MCP access without sharing tokens across actors.

---

## Layer 3: Cross-Machine Relay Ledger & Windows Receiver

Layer 3 provides the immutable accountability backbone for task dispatch, delegation, peer links, and cross-machine Windows execution.

### Central Ledger & Control Planes

- **Central Relay (`desk/server.py`, `desk/store.py`)**: Binds to loopback (`127.0.0.1:8765` by default). Persists threads, idempotent task dispatches, leases, messages, and signed receipts in `.relay/central.sqlite`. Every mutation enforces actor identity, project scope, and idempotency keys.
- **Mobile HTTPS Gateway (`desk/mobile.py`)**: Exposes an explicit route allowlist over TLS with strict `Host`/`Origin` checks, `HttpOnly; SameSite=Strict; Secure` owner cookies, and strict CSP headers.
- **Operations Toolkit (`desk/ops.py`, `probes/publication_check.py`)**: Provides non-destructive health diagnostics (`doctor`), quota-aware retry execution (`retry-exec`), and mandatory pre-PR privacy + test gating (`pr-check`).

### Cross-Machine Pairing & Windows Portable Receiver

```mermaid
sequenceDiagram
    participant Owner as Linux Owner Console
    participant Relay as Linux Relay & Pair TLS
    participant WinTask as Windows Task Scheduler (pythonw.exe)
    participant Mailbox as Windows Private Mailbox (ACL-protected)
    participant Agent as Windows Local Agent / CLI

    Owner->>Relay: Dispatch read-only task on bound thread
    WinTask->>Relay: Outbound HTTPS /api/pair/next & /api/pair/renew (pinned CA)
    Relay-->>WinTask: Short-lived work token + assigned task
    WinTask->>Relay: Claim task lease (/api/tasks/{id}/claim)
    WinTask->>Mailbox: Atomically write requests/{task}.json (with 43-char challenge)
    Agent->>Mailbox: desk.cloud_actor read & Mailbox.reply(task, challenge, text)
    Mailbox-->>WinTask: Validate replies/{task}.json (actor/thread/task/challenge + privacy scan)
    WinTask->>Relay: Post signed succeeded receipt & remove request file
    Relay-->>Owner: Signed receipt appears on original thread
```

- **Outbound-only private TLS (`desk/pair.py`, `desk/pair_registry.py`)**: Remote devices never open inbound ports. Pairing verifies a pinned server CA, issues a one-time pairing code exchanged for a hashed device secret, and rotates short-lived work tokens automatically.
- **Explicit long-term trust (`desk/trusted_device.py`)**: Paired devices start time-limited and can be upgraded by the owner after verifying the device fingerprint (`rd1-<sha256>`) and grant revision to remain trusted until explicitly revoked.
- **Self-contained portable Windows x64 bundle (`desk/windows_package.py`, `desk/windows_receiver.py`)**: Packages hash-verified embeddable CPython 3.13 + pure-Python `websockets` + selected `desk` modules, downloaded on Windows with `curl.exe --pinnedpubkey` and SHA-256 verification.
- **Hardened Windows logon execution (`desk/windows_startup.py`, `desk/windows_acl.py`, `desk/runtime.py`)**:
  - Registers a per-user `InteractiveToken` least-privilege (`RunLevel=0`) Windows Task Scheduler logon job pointing to a content-addressed `worker.pyz` zipapp.
  - Enforces private current-user-only NTFS DACLs via `windows_acl.py` on device credentials, startup state, and mailbox directories, while ensuring staged runtimes and per-user lock directories inherit the user-only DACL cleanly on Python 3.13+ even when installed from an elevated shell.
  - Exchanges tasks and replies through a challenge-bound file mailbox (`desk/cloud_worker.py`, `desk/cloud_actor.py`) that rejects private material patterns, expired challenges, or conflicting replies before posting signed receipts back to Linux.

---

## Security & Data Storage Topology

| Surface / Artifact | Location | Visibility & Isolation Boundary |
| --- | --- | --- |
| Public source, tests, docs, synthetic fixtures | Repository tree | Tracked in Git; gated by `probes.publication_check` (0 issues required). |
| Relay ledger, tokens, TLS keys, pairing registry | `.relay/` (Linux) | Git-ignored, `0700` owner-only; never exposed in status endpoints or bundles. |
| Local model gateway configs & usage DB | `.relay/model-profiles/` | Git-ignored; upstream keys injected via environment variables only. |
| Operator-private deny markers | `.release-private/` | Git-ignored; local names/aliases checked by `publication_check` without printing values. |
| Windows device credentials & runtime stage | `%LOCALAPPDATA%\RelayDesk*` | NTFS user-exclusive DACL; device secrets never enter `worker.pyz`. |
| Windows agent file mailbox | `%LOCALAPPDATA%\RelayDesk-mailboxes\<actor>` | Separate from credential dir; challenge-checked atomic hard-link writes. |
| Web frontend assets | `web/*`, `/brand/*` | Strict `default-src 'self'` CSP; optional character WebPs gracefully fall back to `/brand/avalon-star.svg`. |
