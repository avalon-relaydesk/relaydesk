# Legal, Open-Source Compliance & Privacy Transparency Notice

> **说明**：本文件旨在清晰披露 **Avalon / RelayDesk** 的软件定位、BYOK（Bring Your Own Key）边界、上游服务条款（ToS）合规责任、本地遥测隐私边界与开源三层许可架构，不构成执业律师出具的正式法律意见（Legal Advice）。商业部署或大规模再分发前，建议结合自身业务场景及所在司法辖区法规咨询专业法律顾问。

---

## 1. 软件定位与 BYOK（Bring Your Own Key）原则

**Avalon / RelayDesk** 是一款面向个人与团队自托管的 **Local-First 多 Agent 协作中继、结构化按需交接/圆桌枢纽与本地模型网关（Local BYOK Model Gateway）**。

- **仅支持合法自有凭据与标准接口**：内置本地模型网关（`desk/model_gateway.py`）仅通过用户自主配置的环境变量或本机 `0600` 凭据文件转发请求至：
  - 官方文档公开的标准商业模型 API（如 OpenAI Official API、Anthropic Official API、Google AI Studio / Gemini Official API、Azure OpenAI、AWS Bedrock / Google Vertex AI 等企业授权标准接口）；
  - 本机或受控私网自托管的标准本地推理引擎（如 Ollama、vLLM、llama.cpp、LM Studio）；
  - 企业内部自建且持有合法上游授权的标准兼容网关。
- **明确不支持且严禁的用途**：
  - 本项目**不内置、不维护、不推荐、不协助**任何消费级订阅逆向代理、网页端 Cookie / OAuth 会话窃取、官方客户端指纹/User-Agent 伪装、反爬虫或验证码绕过，以及突破上游厂商速率/配额技术保护措施的行为；
  - 网关内置插件 `header_inject` 严格禁止覆盖认证头及客户端身份头（如 `Authorization`、`x-api-key`、`x-goog-api-key`、`Cookie`、`User-Agent`、`Origin` 等）；
  - 通过 `plugin_dir` 加载的本地外部插件完全由部署者自行编写与审核，不得用于违约绕过或侵权用途。
- **自动化 / 高频协作建议**：当使用 `desk/discussion.py` 或多方圆桌开展高频/无人值守自动化协作时，请优先使用通用的 **`openai_compat`** 适配器并接入用户自有官方按量 API Key（经本地 BYOK 模型网关或官方标准端点），避免触发第三方消费级订阅计划的自动化风控条款。

---

## 2. 非公网托管运营声明与用户合规责任

- **纯本地自托管开源软件**：Avalon / RelayDesk 项目作者与维护者**仅发布开源软件代码与桌面安装包**，**不运营**任何公网 API 转发服务、商业代理节点、共享账号池或用户对话数据中转服务器。
- **部署者与使用者责任**：
  - 您有责任自行核实并遵守所接入各上游模型服务商的服务条款（Terms of Service）、可接受使用政策（Acceptable Use Policy）及数据使用政策；
  - 在企业或跨境环境部署时，部署者须自行履行所在司法辖区关于数据隐私保护、个人信息出境、内容安全与审计留痕的法定义务。

---

## 3. 默认关闭的可选实验连接器

- `desk/magpie_binding.py` 与 `desk/pages_bridge.py` 属于历史兼容/特定生态的可选实验连接器，**默认处于关闭状态**（`is_experimental_bridge_enabled() == False`）。
- 仅当运维者在受控本机环境显式设置环境变量 `AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1` 并确认符合相关服务条款时，上述实验连接器方可激活。
- 标准日常部署请使用一等通用 **`openai_compat`** 适配器、本地 BYOK 模型网关及官方 MCP 协议接口（`desk/handoff_mcp.py`）。

---

## 4. 数据流与控制

- 本机额度读取器默认启用（`local_scan_enabled`），会访问受支持 CLI 的本地日志或用量数据库，汇总用量、费用估算等信息。可将此项设为 `false`。关闭它不影响主动提交的模型请求。
- 交接资料对有权限的参与方可见。补充与纠偏内容随当前交接交给指定接收方。共享讨论会保留通知。交接关闭后，活动台账移除指引正文。接收方、备份和外部工具可能留有副本。
- 模型请求发送到用户配置的上游。脱敏和访问控制不能替代事前审查。外部 Python 插件拥有宿主进程权限，应先审查其代码和依赖。
- GitHub 反馈支持本地编辑和复制。连接 GitHub 时会向该服务提交必要的授权请求。发布 Issue 会发送确认过的标题和正文，公开仓库的内容可能公开可见。Star 需自愿确认。未配置的外部通道保持关闭。详见[社区设置](docs/community.md)。

## 5. 许可与品牌

核心采用 AGPL-3.0-or-later。独立协议与插件 SDK 采用 Apache-2.0。许可范围见[文件说明](docs/LICENSE_OVERVIEW.md)。此前授出的美术许可按原条款处理。

标准源码包含一份项目标识 `assets/brand/avalon/identity/logo/avalon.png`，依 [LicenseRef-Avalon-Logo](LICENSES/LicenseRef-Avalon-Logo.txt) 单独保留权利。本声明不授予额外的图像使用权或商标权，也不声明商标注册状态。

纯开源发行包应剔除这张图片及由它生成的图标。桌面构建请在干净目录中设置 `AVALON_FOSS_BRAND=1` 并重新生成中性图标。`AVALON_BRAND_ASSETS=minimal` 只控制可选美术资源，仍可加载应用标识。详见[打包与核验](assets/brand/avalon/ASSETS_LICENSE.md#building-without-the-logo)。

## 6. 第三方商标非关联声明与免责条款

- 本项目为独立开源软件，与 OpenAI、Anthropic、Google、GitHub、Cursor、Windsurf、DeepSeek、Alibaba Cloud（Qwen/DashScope）、Moonshot（Kimi）、Zhipu（GLM）、MiniMax、Pixiv（VRoid Studio）、Type-Moon 等任何第三方权利人均无隶属、赞助或官方背书关系。详见 [TRADEMARK_POLICY.md](TRADEMARK_POLICY.md) 与 [NOTICE](NOTICE)。
- 本软件依据 GNU AGPL-3.0 第 15–16 条按“现状（AS IS）”提供，不附带任何明示或默示担保。如您认为本仓库存在知识产权、商标或合规风险，请通过仓库 Issue 或维护者渠道反馈以便及时核查处理。
