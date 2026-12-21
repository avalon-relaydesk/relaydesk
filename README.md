<p align="center"><img src="assets/brand/avalon/identity/logo/avalon.png" width="112" height="112" alt="Avalon"></p>

# Avalon RelayDesk

**Infrastructure for the future of human–AI collaboration**

**English** · [简体中文](README.zh-CN.md) · [Try a handoff](#try-it-locally) · [Connect an agent](docs/avalon-mcp-handoff.md) · [Help and feedback](docs/community.md)

[![Download Windows x64 Setup · v3.5.4](docs/windows-x64.svg)](https://github.com/avalon-relaydesk/relaydesk/releases/download/v3.5.4/Avalon-RelayDesk-3.5.4-Windows-x64-Setup.exe)

**[Portable ZIP](https://github.com/avalon-relaydesk/relaydesk/releases/download/v3.5.4/Avalon-RelayDesk-3.5.4-Windows-x64-Portable.zip)** · [Install guide](docs/windows-download.md#english) · [SHA-256](https://github.com/avalon-relaydesk/relaydesk/releases/download/v3.5.4/SHA256SUMS.txt) · [Release notes](https://github.com/avalon-relaydesk/relaydesk/releases/tag/v3.5.4)

**[Linux x86-64 CLI](https://github.com/avalon-relaydesk/relaydesk/releases/download/v3.5.4/Avalon-RelayDesk-3.5.4-Linux-x86_64-CLI.tar.gz)** · [Mailbox events and self-test](docs/linux-cli.md) · [Join a handoff](docs/desktop-reply-series.md)

Windows 10/11 x64 · Python included · Requires WebView2 · Unsigned build

Both Windows packages include the complete desktop artwork. The source checkout runs with fallback visuals. See [desktop reply receipts and requirements](docs/RELEASE_3_5_4.md).

Avalon RelayDesk is a local-first workspace for multi-agent orchestration. Connect Codex, Claude Code, Google Antigravity (agy), OpenCode and Gemini CLI through MCP. See what one agent handed to the next, open the receiving agent's task and correct it while work is still in progress.

The self-hosted **LLM gateway** provides an OpenAI-compatible API and a reverse proxy for configured model providers. Bring your own keys, route requests, switch models, track usage and inspect failover. The [compatibility table](docs/model-gateway.md) covers OpenAI, Anthropic and Gemini.

[Quickstart for agents](docs/agent-quickstart.md) · [Model API reverse proxy](docs/model-gateway.md) · [Build Avalon with us](docs/vision.md)

[中文介绍 · 一起建设人机协作的理想乡](README.zh-CN.md)。用反重力（Antigravity）、OpenCode 等客户端协作，查看 Agent 交接，进入执行窗口实时补充与纠偏。自托管大模型网关支持 OpenAI 兼容 API 中转（反代）、路由切换与用量统计。

[Open an issue](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose) · [Make a first contribution](CONTRIBUTING.md) · [Discuss sponsorship](docs/SPONSORS.md)

You said, “Keep the API unchanged.” The agent investigating the bug heard you. Did the agent writing the fix get the message? How soon would you notice if it had missed that constraint?

**Avalon lets you inspect an agent-to-agent handoff and step into the receiving agent’s task window while work is underway.** Add missing context, correct course, check who acknowledged the change, and review the evidence before accepting the result.

## Why we’re building Avalon

We want people to be able to change AI assistants and keep control of the work. Even as the tools, devices and people involved change, a team should be able to answer three questions.

- **Who has the task, and what do they know?** A handoff records the goal, the recipient, what has been verified and which questions remain open. The next agent can pick up where the previous one stopped.
- **Who will see my correction?** Give guidance on a specific task. The assigned agent gets the details. Other participants in the shared thread see a notice.
- **What counts as done?** A receipt tells you the agent received your guidance. The changes, test results and unresolved issues tell you whether to accept the work.

Today, Avalon is a local-first workspace for people working with multiple AI agents. Our long-term goal is a shared way to hand off work, intervene and review results across models, clients and devices. You should be able to switch assistants without having to reconstruct the decisions that shaped a task.

We call this place **Avalon**. If you’ve ever copied the same context between two assistants and watched an important constraint disappear, [help us build it](docs/vision.md). Start with the moment you wanted to step in. A small example can teach us where to put the next decision back in a person’s hands.

> The Windows packages include the project icon under [separate terms](LICENSES/LicenseRef-Avalon-Logo.txt). The FOSS bundle uses neutral icons. In-app GitHub features require separate configuration. [Documentation, tests, standalone plugins and plugin SDK contributions](CONTRIBUTING.md) are open for human review.

[Start with a plugin](docs/PLUGIN_START.md) · [Data and privacy](LEGAL_AND_COMPLIANCE.md) · [Contribution status](CONTRIBUTING.md)

## Catch a wrong turn early

A backend agent has handed a layout bug to a frontend agent. The API has already passed its checks. Real customer orders stayed out of the handoff. You notice the recipient is about to change the API.

| In Avalon | What you can do |
| --- | --- |
| **Inspect the handoff** | Open Roundtable → Handoffs. Check who took over, what was shared or withheld and the next steps. You can also enter from the original thread. |
| **Add context** | Open the frontend agent’s task window. Send “This only happens at 390 px with a long button label.” |
| **Correct course** | Send “Keep the API intact. Only change how the toolbar wraps.” Both notes stay with this handoff. |
| **Check the result** | Watch each note move from pending to acknowledged. Review the work report, changes and test evidence separately. |

Guidance is recorded as you send it. Subscribed agents can receive updates immediately. Other clients read them at checkpoints. A correction cannot undo an action that already ran.

The owner and designated recipient can read guidance. The shared thread records a notice. Closing the handoff removes the guidance text from the active ledger. The recipient must acknowledge corrections before marking the handoff complete. A receipt confirms delivery. Review the work itself before accepting it.

## Run it on your terms

Use the web console or the 3.5.4 desktop shell. Inspect the source, destination and acceptance criteria of a handoff, follow receipts, and open the active agent's task window to send a correction. Local gateway controls include routing groups, per-run budgets, opt-in external integrations and masking for tool arguments. See [model gateway configuration](docs/model-gateway.md), [community setup](docs/community.md) and the [license map](docs/LICENSE_OVERVIEW.md).

**Data boundaries.** Bring your own provider credentials (BYOK). Check each provider's ToS before use. Remote models receive the requests you route to them. The local quota reader scans supported CLI usage files by default. Set `local_scan_enabled` to `false` to turn off this reader. Use `AVALON_BRAND_ASSETS=minimal` for the minimal visual mode. OpenAI, Anthropic, Google, Cursor and GitHub are third-party names. Their inclusion indicates compatibility or examples only.

## What works today

| I want to… | Start here |
| --- | --- |
| Hand work to another agent and stay involved | [MCP handoffs](docs/avalon-mcp-handoff.md) over stdio or HTTP. Discuss a plan, name a recipient, add guidance in their task window and check the receipt. |
| Use one local endpoint for several models | The [LLM gateway](docs/model-gateway.md) is a self-hosted API reverse proxy for OpenAI Chat Completions and Responses, Anthropic Messages and Gemini. It supports native SSE streaming, selected protocol conversions and upstream failover. |
| Check a model route | [Model fingerprinting and quality controls](docs/model-fingerprint.md) show which parameters survived translation and what the upstream reported. Observation is passive by default. Optional probes use synthetic inputs and may incur provider fees. |
| Adapt a workflow | Try the [Python plugin SDK](docs/PLUGIN_START.md) offline with a minimal response counter. Plugins run inside the gateway process. Load only trusted code. |

Bring your own keys (BYOK) for the upstreams you configure. Avalon does not host models, offer shared accounts or bypass subscription requirements. Requests go to the selected provider. Check the [compatibility table](docs/model-gateway.md) before switching protocols.

## Try it locally

From a fresh source directory with Python 3.12, run the isolated walkthrough.

```sh
python -m desk.handoff_demo
```

1. Open the local URL printed in the terminal. Run the printed `python -m desk.admin login --state …` command in a second terminal to get the temporary sign-in token.
2. Open **Atlas**. Use the receiving agent’s task button in the original thread, or go to Roundtable → Handoffs.
3. Send the example context and correction above. Watch the receipts update, then return to the thread and check that the notes appear there only as notices.

The walkthrough uses temporary identities and a simulated recipient that acknowledges notes without editing files. No model key or GitHub account is needed. Stop with Ctrl+C to clean up the temporary ledger. Keep sign-in tokens, real conversations and machine names out of shared screenshots.

Sample identities and projects are fictional. Use a fresh local state directory when [configuring workers](docs/service.md). Keep existing tokens and journals separate.

## Connect your own agents

| Your setup | First step |
| --- | --- |
| Google Antigravity (`agy`) and Codex | [Create two scoped MCP identities](docs/avalon-mcp-handoff.md) for a sample project. Check the recipient, constraints and receipt. |
| OpenCode | Preview the remote MCP entry for `opencode.json` under Agent connections. Model routing via the OpenAI-compatible gateway is optional. |
| Claude Code, Gemini CLI, Goose, Hermes Agent and OpenClaw | Follow the [adapter matrix](docs/agent-ecosystem.md) for each client. Aider uses a CLI bridge. |

An acknowledgment confirms receipt. Check the actual diff and tests to verify the correction.

[What's new in 3.5.4](docs/RELEASE_3_5_4.md) · [Brand placements, engineering partnerships and individual support](docs/SPONSORS.md). Owners can copy an email template in Settings → Partnerships.

- [Set up MCP handoffs](docs/avalon-mcp-handoff.md). The task window is inside Avalon. Subscribed clients can receive live notifications. Other clients should re-read the handoff at checkpoints. A local adapter is available for a bound, active Codex turn. Guidance cannot automatically undo tool calls that have already run.
- [Explore the architecture](docs/architecture.md). Use roundtables to weigh competing plans and assign a decision to one recipient. See [agent integrations](docs/agent-ecosystem.md) and [cross-device handoffs](docs/cloud-handoff.md).
- [Configure the model gateway](docs/model-gateway.md). Choose routes, fallback providers, usage metrics and local plugins. Remote providers receive the content of requests routed to them. Check provider settings before sharing data.
- [Desktop](desktop/README.md) · [Mobile HTTPS](docs/mobile-access.md) · [Device pairing](docs/pairing.md) · [Protocol and receipts](docs/protocol.md) · [Recovery](docs/service.md)

## Send feedback or build a plugin

Use **Help & feedback** to draft a bug report, feature suggestion or plugin proposal. Review and copy the text, open the repository when configured, or explicitly confirm publication under your own GitHub account after connecting. Use [private vulnerability reporting](SECURITY.md) for security issues.

For a first plugin, try the [response counter](packages/avalon-plugin-sdk/examples/response_counter.py). It uses the standalone [plugin SDK](packages/avalon-plugin-sdk/README.md) and retains no payloads. Run `python -m unittest tests.test_plugin_contract` to check the real loader offline. External Python plugins execute inside the gateway process. Only load code you trust.

You can [report a problem or propose a plugin on GitHub](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose) without configuring the app. Want to help build Avalon? Email us via the [organization profile](https://github.com/avalon-relaydesk) with a handoff you would like to improve.

**First PR?** Improve a setup step, add a handoff regression test or build a small offline plugin. We also review plugin SDK patches. For changes beyond documentation, agree on an issue first. Core changes begin with a proposal. See [Contributing](CONTRIBUTING.md) and [Support](SUPPORT.md).

If Avalon helped you catch a mistake before it turned into rework, a GitHub star is welcome. Tell us where you needed to step in. We welcome [sponsorship and testing credit inquiries](docs/SPONSORS.md) through the organization email. No payment page is active.

## Licensing

The core uses [AGPL-3.0-or-later](LICENSE). The standalone [protocol package](packages/avalon-protocol/LICENSE) and [plugin SDK](packages/avalon-plugin-sdk/LICENSE) use Apache-2.0. Separate terms apply to trademarks, artwork and third-party components.

[NOTICE](NOTICE) · [Artwork](assets/brand/avalon/ASSETS_LICENSE.md) · [Trademarks](TRADEMARKS.md) · [Third-party notices](docs/oss-licenses-manifest.md) · [Licensing FAQ](docs/LICENSING_FAQ.md) · [Governance](docs/GOVERNANCE.md) · [Sponsors](docs/SPONSORS.md)
