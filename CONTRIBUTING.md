# Contributing to Avalon · 参与开发

**We review documentation, regression tests, independent plugin examples and plugin SDK patches.** Start with a small change you can explain and verify. Maintainers may delegate routine documentation reviews and merges to Warden. [中文流程](#中文流程) · [Why Avalon](docs/vision.md) · [Report a problem](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose)

## Pick a first contribution

| Idea | Where to work | What a reviewer can verify |
| --- | --- | --- |
| Improve a setup step | [Agent quickstart](docs/agent-quickstart.md) or a translated guide under `docs/translations/` | A new user can reproduce the result without credentials. Include the OS and Python version. |
| Check a handoff | [Handoff tests](tests/test_handoff_ledger.py) or a new `tests/test_*.py` | An instruction reaches the intended agent, a different agent cannot read it and the sender can check the receipt. |
| Build a small plugin | [Standalone examples](packages/avalon-plugin-sdk/examples/response_counter.py) | Count failed requests without storing prompts or credentials. Check success, failure and disabled behavior with synthetic data. |
| Clarify a plugin hook | [Plugin SDK](packages/avalon-plugin-sdk/README.md) | Document a hook's inputs, preserve the public contract and add a focused test. |

## Submit a patch

1. Documentation fixes, including the [SDK README](packages/avalon-plugin-sdk/README.md), can go directly to a focused PR against `main`. If the patch includes tests, plugin code or SDK code, [open or find an issue](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose) and agree on scope and expected results with a maintainer first. Link it in the PR description on its own line, such as `Refs #123`. Use the real number.
2. Work on a branch in your fork. Keep the change easy to review. Aim for one issue, at most five source files and 200 net source lines. Discuss larger changes in advance. The scope check reads at most 100 changed paths per PR.
3. Use fictional examples. Keep tokens, device names, private conversations, personal paths, identifiable screenshots, employer records and signatures out of submissions. Check your public Git author and email settings before pushing. Report security issues [privately](SECURITY.md).
4. Run the relevant checks below. Explain the results and remaining risks. For plugins, explain the data read and retained, file and network access, and how to disable the plugin. An external plugin runs with the gateway process's permissions.
5. Complete the PR template. Choose one AI disclosure and confirm your own review and the right to contribute. A human must understand all changes. No prompt transcripts are needed. A passing metadata check only establishes eligibility for review. For routine documentation-only PRs, Warden may review the full diff, verify the claims and merge on behalf of maintainers. Its GitHub review identifies the automation. Changes to code, tests, security, licenses or governance require human review. See [governance](docs/GOVERNANCE.md).

## Scope and licensing

| Accepted paths | Contribution terms |
| --- | --- |
| `README.md` and its translations, ordinary user guides in `docs/`, `docs/PLUGIN_START.md`, and Markdown files directly under `docs/guides/` or `docs/translations/` | [AGPL-3.0-or-later](LICENSE) |
| `test_*.py` and `*.test.cjs` directly under `tests/` or `tests_e2e/`, except checks governing publication, licensing and contribution scope | [AGPL-3.0-or-later](LICENSE) |
| `packages/avalon-plugin-sdk/README.md` and Python files immediately under its `examples/` or `avalon_plugin_sdk/` directories | [Apache-2.0](packages/avalon-plugin-sdk/LICENSE) |

Use regular non-executable files. For new guides use short names with letters, numbers and hyphens. Put standalone plugins under `packages/avalon-plugin-sdk/examples/` and use the public SDK without importing core internals. A change spanning two license areas must respect both. Authors retain copyright. By submitting for inclusion, you confirm that you can provide the work under the applicable terms above. Obtain authorization from any other rights holder and identify third-party code, licenses and notices.

**Propose core changes in an issue first.** The core, protocol package, build and release configuration, dependency metadata, brand artwork, governance, legal texts and security policies remain under maintainer review outside this PR process. Describe the need and a synthetic reproduction. Wait for explicit scope and rights clearance before sending core code. The [individual](docs/CLA.md) and [corporate](docs/CCLA.md) agreements remain unsigned drafts. This checklist grants no separate proprietary license or copyright assignment. See the [license map](docs/LICENSE_OVERVIEW.md) and [governance](docs/GOVERNANCE.md).

## Verify the patch

Use Python 3.12 and Node.js in an isolated environment. From the repository root, choose checks relevant to your change. Include the exact commands and any skipped tests in your PR.

```sh
python -m unittest tests.test_handoff_ledger tests.test_turn_guidance tests.test_plugin_contract
python scripts/ci/check_license_boundary.py
python -m probes.publication_check
python -m unittest discover -s tests -v
node --test tests/telemetry-orbit.test.cjs
node --test tests/community-scope.test.cjs
```

The publication scan checks both the working tree and Git index. For documentation, follow the revised steps in a fresh checkout and check links. [Plugin contributors](docs/PLUGIN_START.md) can test the loader offline.

## 中文流程

**现在可以提交文档、回归测试、独立插件示例和插件 SDK 的 PR。** 例如补充一个首次接入步骤，验证纠偏消息只交给指定执行者，或写一个不保存请求内容的错误计数插件。

1. 只改文档（包括 [SDK README](packages/avalon-plugin-sdk/README.md)）可以直接向 `main` 提交 PR。涉及测试、插件代码或 SDK 代码时，请先[登记或查找 Issue](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose)，与维护者确认范围和验收方式。在 PR 正文单独写一行 `Refs #123`，将数字换成实际编号。
2. 在自己的 Fork 上建分支，尽量一次只解决一个问题。用虚构数据复现，说明实际执行的测试、结果和未覆盖项。插件请列出读取、保留和传输的数据，以及关闭和回退方式。
3. 只选一项 AI 辅助声明，确认本人读懂全部改动且有权提交。无需公开姓名、签名、合同或聊天原文。检查 Git 提交署名和邮箱。安全问题请走[私密通道](SECURITY.md)。
4. 文档和测试按 AGPL-3.0-or-later 接收，独立插件 SDK 及其示例按 Apache-2.0 接收。作者保留版权。清单不授予额外的闭源商业再许可权，也不签署 CLA。必需检查通过后，维护者可委托 Warden 核对普通纯文档 PR 的完整差异、来源、授权、隐私和验证结果，审核通过后自动合入。审核记录会注明由 Warden 代审。代码、测试、安全、许可和治理变更仍需人工审核。
5. 核心功能和协议变更先提需求，等范围与额外授权确认后再开放代码合入。治理、发布、安全和品牌文件由维护者单独处理。赞助、Star 和组织成员资格不影响评审。
