# Contributing to Avalon · 参与开发

[Build Avalon with us · 一起建造理想乡](docs/vision.md) — tell us about a handoff you wanted to interrupt. 欢迎在脱敏提案里写下你想长期维护的方向，以及你希望一起验证的第一个问题。

Start with a reproducible problem. For example, show how a user corrected a handoff, what the receiving agent saw and whether the receipt matched. Use synthetic actors and sample text. Keep credentials, real conversations, employer details, local paths and device names private.

**Source preview** · We welcome reproducible issue reports. Contributor intake and signing are closed. Drafting a patch locally is welcome. External contributions require the published process and verified rights before merging.

## Local experiments

- **A handoff regression test** can verify that a second agent cannot see another agent's guidance. Start in [the handoff demo](desk/handoff_demo.py).
- **A community plugin** can count responses without reading or persisting their contents. Follow the [offline example](packages/avalon-plugin-sdk/examples/response_counter.py) and [plugin checklist](docs/PLUGIN_START.md).
- **A translation fix** should include the affected screen, a short before and after, and a check that the alternative language still works.

## When code contributions reopen

When issues open, use the bug, feature or plugin template. Check for an existing report. For a code change, wait for a maintainer to accept the scope, then claim the issue with `/claim`. For a new permission, data path or protocol change, agree on the design and compatibility tests before implementing. The initial review target is one issue per PR with at most five source files and 200 net source lines. Discuss larger changes first.

The maintainer reviews and merges changes manually. Disclose whether AI assisted the patch. A human should understand and test every change, including generated code. Explain relevant risks and any tests you could not run. Do not ask for a star, use a signing comment or post personal material.

## Verify the patch

Use Python 3.12 and Node.js. Run from the repository root in an isolated environment with the required dependencies. The publication check inspects the Git index as well as working files.

```sh
python -m unittest tests.test_community tests.test_turn_guidance tests.test_plugin_contract
python scripts/ci/check_license_boundary.py
python -m probes.publication_check
python -m unittest discover -s tests -v
node --test tests/telemetry-orbit.test.cjs
```

Exercise the real page for changes to the user interface. Include the viewport, locale and a sanitized reproduction. Keep scripts local and respect the content security policy. Run the desktop build checks for changes to the native shell. The optional external Python plugin loader runs trusted code in the gateway process.

## Ownership and licensing

See the [license map](docs/LICENSE_OVERVIEW.md), [individual agreement](docs/CLA.md) and [organization agreement](docs/CCLA.md). The proposed agreements preserve the contributor's copyright and permit three distribution paths, including commercial sublicensing. The final terms and receiving entity must be approved before intake. Submit identity records only to a verified private process. No bot has authority to approve a contribution.

## 中文速览

当前欢迎问题反馈，暂不接收外部代码或签署贡献协议。请先用合成数据复现问题。插件应写清读写范围、联网行为、默认权限、错误恢复和卸载方式。新功能先确认验收条件，提交时附可重复的测试、界面证据和人工复核说明。个人与企业贡献协议仍在审阅。请勿在 Issue、PR 或代码中提交签字、真实交接记录或凭据。安全问题请看[安全报告流程](SECURITY.md)。
