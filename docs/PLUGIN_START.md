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

Use **Help & feedback → Plugin proposal** to draft the behavior, permissions and rollback procedure. Once issue intake opens, agree on a focused example and acceptance test with a maintainer. Include a license and notices for any third-party code. Plugin proposals do not install anything or grant automatic review priority.
