# 准备公开源码

运行 `python3 -m probes.publication_check`，在项目根目录检查正常 `git add` 会纳入的候选，以及已有暂存版本。检查结果只报告文件位置和原因。使用 `git -c core.quotePath=false status --short` 核对将要包含的文件。

公共仓库可包含源码、面向安装者的说明，以及可重建的合成样例。本机部署状态保存在 `.relay/`，成员邮箱保存在 `.agent-mailboxes/`。原始任务书、验收截图和旧版现场记录均按路径排除。混合文档的历史原件保存在本机的 `.release-private/operator-originals/`。安装者可以在 `.release-private/publication-markers.txt` 逐行列出自己的账号别名、内部地址或其他需要拦截的标记。

公开说明中引用可重现步骤、匿名结论和公开资料。需要向指定合作方出示证据时，由相应主体提供经过授权的摘录。设备接入包包含该部署的连接配置，单独分发给获准设备。

自动检查覆盖常见密钥格式、原生标识、二进制文件、已知本机机主标记以及已登记的私网地址。提交前仍需人工审阅变更内容，并核对第三方素材来源。核心源代码采用 GNU AGPL-3.0-or-later，两个独立包采用 Apache-2.0，详见[许可说明](LICENSE_OVERVIEW.md)，治理与合并闸门见 [开源治理与 AI 运维规范](GOVERNANCE.md)。
