# 从第一个插件开始 · First plugin

[贡献指南](../CONTRIBUTING.md) · [独立 SDK](../packages/avalon-plugin-sdk/README.md) · [可运行示例](../packages/avalon-plugin-sdk/examples/response_counter.py)

从一个可检验的小目标开始。统计响应次数，不记录输入正文、响应正文、模型凭据或设备信息。先读示例，再从仓库根目录运行加载器测试。

```sh
python -m unittest tests.test_plugin_contract -v
```

测试用合成请求验证示例。它不需要真实模型账号。扩展插件前先写下成功、异常和停用三种情况，检查对其他 Agent 的影响。

| 提案要回答什么 | 示例 |
| --- | --- |
| 谁会用 | 想核对网关使用情况的工作台所有者 |
| 在哪里运行 | 本地网关进程，手动启用 |
| 读取什么 | 响应是否完成 |
| 保留什么 | 进程内计数，关闭后清空 |
| 是否联网或申请密钥 | 否 |
| 如何回退 | 移除插件配置并重启，或使用 `--disable-external-plugins` |
| 怎么验证 | 连续两次成功请求、异常请求、关闭后的基线请求 |

外部 Python 插件能使用网关进程的权限。只安装你已审阅且信任的代码。高权限、文件写入和联网插件应单独讨论隔离方案。请勿在插件中绕过脱敏。协议和 SDK 包的 Apache-2.0 许可范围见[许可说明](LICENSE_OVERVIEW.md)。

## 提交独立插件 · Submit an independent plugin

1. 先用[插件提案模板](https://github.com/avalon-relaydesk/relaydesk/issues/new?template=plugin_proposal.yml)确认要解决的问题、需要的钩子、权限和停用方式。写清楚预期结果。
2. 在 `packages/avalon-plugin-sdk/examples/` 新增一个独立的 Python 文件。只依赖公开的 SDK 和标准库。需要核心改动或其他依赖时先在 Issue 讨论。示例按 SDK 的 [Apache-2.0 条款](../packages/avalon-plugin-sdk/LICENSE) 接收。
3. 在 `tests/test_*.py` 添加不依赖真实账号的回归测试，覆盖成功、失败和停用。测试目录按项目的 AGPL-3.0-or-later 接收。把实际运行结果和关联 Issue 写进 PR。

Use **Help & feedback → Plugin proposal** to agree on behavior, permissions, rollback and an offline test. Submit an independent Python example under `packages/avalon-plugin-sdk/examples/` with a focused test. Identify third-party material and notices. A maintainer reviews the change. Submitting a plugin never activates it on user machines.
