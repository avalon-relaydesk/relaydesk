# 本地模型网关与 API 反向代理（BYOK LLM Gateway）

本机客户端 → Avalon → 你指定的模型接口。这是一种自托管的模型 API 反代（reverse proxy）。例如，两个客户端可共用一个本地入口，通过不同路由别名选择上游。Avalon 不托管模型，不提供共享账号，也不绕过订阅限制。网关认证和上游授权各自独立。切换上游前，请确认备用端点也有权接收同一份请求内容。

同一台电脑的客户端可用一个本地地址调用机主明确配置的官方 API 或合规本地模型。本地模型网关与中继分开认证。模型请求会携带客户端提交的对话和工具描述，请只启用您拥有合法 API Key 或本地推理授权的模型端点。模型调用不产生派单、委托或完成回执。

## 在工作台接入供应商

用机主身份打开「模型 → 供应商」，也可以按 `Ctrl+K` 搜索「供应商」。[扩展 → 插件](plugin-permissions.md) 可独立使用。

填入已知的官方接口前缀后，API Key 下方可展开「获取 API Key」。Avalon 只对内置清单中的完整前缀显示说明。打开帮助前先核对网站地址。桌面可复制官方地址，网页还提供用户主动点击的外部链接。页面不会向第三方发送现有密钥、接口参数或表单内容。插件提供的名称和跳转地址不会成为官方链接。

本版核对的入口有 [OpenAI](https://help.openai.com/en/articles/4936850-where-do-i-find-my-openai-api-key)、[Anthropic](https://platform.claude.com/docs/en/get-api-key)、[Google Gemini](https://aistudio.google.com/docs/api-key)、[阿里云百炼北京](https://help.aliyun.com/zh/model-studio/get-api-key)、[Kimi 国内](https://platform.kimi.com/docs/get-api-key)、[xAI](https://docs.grok.com/developers/quickstart)、[DeepSeek](https://api-docs.deepseek.com/zh-cn/)。私有部署与其他供应商需自行核对管理入口。

1. 选预设，或点击「＋ 自定义供应商」。首次使用时请单独保存只展示一次的网关主密钥。它用于本机网关认证，供应商密钥另填。
2. 核对名称、路由别名、接口前缀、原生协议和模型 ID。可将接口前缀和密钥按两行粘贴，界面会分到地址框和密码框。地址应截止到版本前缀，省略 `/chat/completions` 等操作路径。远端使用授权 API Key。仅在可信本机上粘贴密钥，请留意剪贴板历史记录。
3. 保存后点击「测试路由」。默认只检查本机网关是否列出该别名。勾选后才发送 `ping`，可能产生费用。多节点路由按现有重试和故障转移规则执行，一次成功只能证明这条路由可用。
4. 选择「接入」查看客户端片段，按需签发限制路由的独立密钥。「模型网关 → 接入配置 → 连接与端口」显示工作台、模型 API 与协作 MCP。核对服务只检查已知的回环地址，候选地址需要另行确认。多上游池请使用路由编辑器。暂停一个池会影响整个别名，同时将它排除在自动聚合之外。

预设中的 API 前缀与协议请按账户区域及模型权限核对。通义千问默认采用[百炼北京公共地址](https://help.aliyun.com/zh/model-studio/base-url)，Kimi 采用[国内开放平台](https://www.kimi.com/help/kimi-api/api-troubleshooting)，xAI 预选 [Responses](https://docs.x.ai/developers/rest-api-reference/inference/chat)。本机订阅额度入口提供只读用量信息，订阅登录状态不会当作供应商密钥使用。

## 把现有路由组成一个入口

机主打开「模型 → 路由组」并点击「新建路由组」。例如把 `studio-a` 和 `studio-b` 依次加入 `group/daily`。点击「去接入」取得使用该别名的客户端配置，再用「预览 Agent 接入」核对目标端口、别名与文件变更。从资源库的 MCP 入口进入时，初始只预览 MCP。默认地址标为候选时，请先核实独立的 HTTP MCP 实例。未点击写入按钮前，预览不变更客户端配置。

- 每组引用 2 至 16 条不同的普通路由。每个配置最多 32 组。名称格式为 `group/` 加 1 至 64 位英文字母、数字、点、短横线或下划线，第一位应为字母或数字。支持启停、调整成员顺序及删除。已存在的同前缀普通路由保留原义，组与普通路由不能重名。
- 网关会跳过未获授权、暂停或被规则排除的成员。可选成员中先找原生支持请求协议的路由，兼容模式允许时才走协议转换。按序选第一个可用成员。轮换按密钥和当前候选序列分别计数，严格固定会话路由不能轮换。位置保存在进程内，重载、重启或缓存淘汰会重置。
- 组只保存成员名、策略和暂停状态。一次请求只进入一个成员，其内部上游池负责重试、冷却和故障转移。用量与限流记到实际成员。请求头和单路由限流也应针对成员设置。不能将改写或路由规则的目标设为组。删除成员前须先解除引用，即便引用它的组已暂停。
- 独立密钥必须同时允许组和至少一条可用成员路由。允许的成员也能被直接调用。只允许部分成员时，在已授权的子集中选择。`allowed_aliases: []` 表示无路由权限，`null` 表示全部，包括以后新增的路由。编辑无关字段时保留原授权。不要为图方便把主密钥分发给 Agent。

### 查看一次真实决策

1. 让已授权的客户端向正在运行的网关发送一次使用组别名的请求。使用计费服务时，请确认本次调用的费用。单独测试成员、检查路由清单、打开观测页面都不会产生组请求。
2. 在「模型 → 路由组」找到对应组，点「查看决策」。也可以从「观测 → 用量与日志」进入，按路由组、失败或中断、池内重试筛选。等待正在进行的请求结束后再刷新。
3. 展开某一行，先核对顺序或轮换位置、成员逐项原因和最终选择，再看请求协议、上游协议、耗时、尝试次数及用量归属。组选择一个成员，池内重试由该成员执行。客户端中途断开可能显示 499，同时保留已经登记的用量状态。
4. 面板使用当前网关进程最近 32 条已结束的决策。进程重启或热重载后清空，不持久化提示词、回复正文或令牌。配置待应用时按运行中的成员快照显示。长期用量以用量记录为准。

### 原生流中断与保护

原生 SSE 请求已收到上游响应头后，不再向其他成员或上游重试。收到错误事件、上游断流或触发下列保护时，决策与用量会记录失败。浏览器或客户端可能已收到 HTTP 200 和部分内容。请以结束事件、决策中的「上游流中断」以及用量状态共同判断。中断时只有此前已报告的用量可供核对，费用以服务商账单为准。客户端不要执行不完整的工具参数。

- 只检查 Chat 的工具参数增量（含旧式 `function_call`）、Messages 的 `input_json_delta` 和 Responses 的 `response.function_call_arguments.delta`。按选择与调用位置分别跟踪，不把 TCP 分片当成新的模型事件，最多同时跟踪 32 个调用。正文、推理文字、完整的函数调用快照和普通非流式 JSON 不参与这种判定。
- 对每个正在跟踪的工具提取最多 1 KiB 样本，寻找不超过 128 字节的完全重复周期。只有连续匹配累计达到 64 KiB，而且采样后至少 256 个独立的非空白参数事件一致时才中断。全空白周期采用 128 KiB 和 1,024 个事件的更高门槛。单个很长但有限的参数不会因为长度自动判为循环。极长且完全周期性的合法分块内容也可能达到门槛，可将这类文件改为分段传递或引用附件。
- 单行最多接收 16 MiB，超过限制时在插件处理前停止继续转发。上述保护发生时关闭本次响应，不补写成功标记。失败按一次中断入账，局部样本在请求结束时清空，不进入用量或决策记录。该保护不限制普通长文本的累计长度，也不承诺检测所有异常输出。

### 通过接口管理

增量写入接口与普通路由相同，使用 `kind: "group"` 和 `create/update/pause/resume/delete`。仅创建或修改时包含 `group`，暂停状态由单独操作管理。下面的示例要求两条成员路由已存在。

```json
{
  "revision": "<本次读取的 gateway_revision>",
  "change": {
    "kind": "group", "action": "create", "alias": "group/daily",
    "group": {"members": ["studio-a", "studio-b"], "strategy": "rotate"}
  }
}
```

## 安装和管理插件

从工作台的「扩展 → 插件」进入。首次使用可以直接安装「协作速览」打开成员、圆桌与待办概况。无需初始化、启动模型网关或持有供应商密钥。停用该页面会移除侧栏入口，原有任务和成员保持不变。

- **内置** 展示随 Avalon 提供的扩展。点击「查看网关规则」才读取模型请求限流、Agent 预算、隐私脱敏、模型名改写和请求头标签等配置与状态。用量统计常驻。涉及本机路径、第三方代码、多个同名实例等配置，请在本机配置文件中管理。在「观测 → 用量与日志」核对请求处理状态，在「脱敏」调整策略。
- **发现** 提供 [DeepSeek](https://api-docs.deepseek.com/)、[Mistral](https://docs.mistral.ai/inference/conversations/chat-completion) 和 [LM Studio](https://lmstudio.ai/docs/developer/openai-compat) 供应商模板。搜索「大肥鱼」可以启用侧栏小鲸，查看本机网关请求量、冷却和用量简报。
- **已安装** 支持按兼容性设置、启停、更新及卸载。「查看网关规则」会展开已配置的请求规则。停用或卸载供应商模板会保留已经创建的连接和密钥。停用的旧版组件需先更新再启用，更新保留停用状态。当前版本无法识别的组件只可卸载。
- **导入清单** 可从[供应商模板示例](../fixtures/avalon-provider.example.json)开始。仅接受 UTF-8 JSON、格式版本 1、`local.` 前缀的扩展 ID、三段数字版本、1 至 12 个模板，文件上限 16 KiB，最多安装 32 个扩展。请在预览中逐个核实地址。清单不允许脚本、密钥、登录状态或文件路径。
- **联网搜索** 在「发现 → 全部」选择 [GitHub](https://github.com/topics/magpie-plugin)、[npm](https://github.com/npm/registry/blob/main/docs/REGISTRY-API.md) 或[国内镜像](https://npmmirror.com/)，点击后才向所选来源提交公开搜索词。GitHub 查询带 `magpie-plugin` 话题的仓库，可查看简介和复制地址。npm 检查兼容性会再查询指定包名与版本。外部包未经审核，只有 `package.json` 中合法的 `avalon` 声明式供应商清单可以预览导入。不会下载或运行外部代码。其他宿主的插件需要单独适配。
- **翻译简介** 需要已启用的原生 Chat 路由和逐次确认。只提交所选简介和翻译指令，可能计费。失败或取消时保留原文。

### 机主接口与配置维护

工作台扩展使用独立的 `GET /api/extensions` 与 `PUT /api/extensions`，提交扩展目录返回的 `revision` 和单项 `change`。例如安装独立页面可提交 `{"revision":"<目录版本>","change":{"kind":"extension","id":"avalon.workspace","action":"install"}}`。支持 `install/update/enable/disable/uninstall`。清单校验、查询和翻译分别通过 `POST /api/extensions/manifest`、`POST /api/extensions/discover`、`POST /api/extensions/translate` 执行。翻译需要网关版本、路由和明确确认。

读取 `GET /api/gateway/config` 得到脱敏配置、`gateway_revision` 及供旧客户端使用的组合 `revision`。修改网关时向 `PUT /api/gateway/config` 提交网关版本和单项 `change`。下方示例会暂停别名 `studio`。

```json
{
  "revision": "<本次读取的 gateway_revision>",
  "change": {"kind": "route", "action": "pause", "alias": "studio"}
}
```

路由支持 `create/update/delete/pause/resume`。更新上游时用 `source_index` 指定原节点。工作台从已启用模板创建连接时还会传入该模板的 `change.template_revision`。模板已变更、停用或卸载时拒绝保存这份草稿。手动连接和旧客户端仍可不带此字段。模型请求规则使用 `kind: "plugin"`，支持 `install/configure/enable/disable/uninstall`。

版本冲突返回 HTTP 409。先保留草稿，刷新后核对最新配置再提交。保存结果标有待应用或需重启时，请先检查活动请求和网关管理方式。外部进程启动的网关由相应服务管理。热重载会尽量延续持续启用的同类插件计数，手工重复实例按执行次序对应。进程重启或重新安装后不能依赖内存计数继续执行长期预算。

控制台在状态目录的 `model-profiles` 下维护 `gateway.json`、`gateway-bridge.json`、`secrets.env` 和写锁 `gateway-edit.sqlite`。扩展单独保存在 `extensions/installed.json`，写锁为 `extensions/edit.sqlite`。首次修改时自动承接旧 `model-profiles/gateway-extensions.json`，保留原文件。新记录存在后以新记录为准。不要让旧版与新版同时写同一状态目录。请勿发布状态目录。自定义凭据文件使公开资料无法核验时，搜索、导入或翻译会保守拒绝。

## 模型指纹与质量保护

「观测 → 模型指纹」默认被动记录参数变化、节点切换、请求头处理与上游回报，无需额外模型调用。编辑路由可通过 `quality_guard` 在 `observe` 和 `strict` 之间选择。严格保护在发出前阻止关键参数或上下文丢失，回包差异只提示。机主还可以确认费用后对固定节点做合成题测试。详见[模型指纹与路由质量保护](model-fingerprint.md)。

## 可以接什么

| 客户端入口 | 上游直接支持时 | 上游只有另一种协议时 |
| --- | --- | --- |
| OpenAI Chat Completions（`/v1/chat/completions`，适用于 Hermes 及通用 IDE/CLI） | 原生 JSON 或逐段 SSE，包括原有函数工具 | 可转 Anthropic Messages 或 Gemini，支持文本、系统说明、函数定义、工具调用及工具结果 |
| Anthropic Messages（`/v1/messages`，适用于 Claude Code 等） | 原生 JSON 或逐段 SSE，保留 beta 查询、版本、能力参数及工具内容。原生支持时可计数 | 可转 OpenAI Chat 的普通文本、函数及工具历史。计数、扩展推理、缓存控制、beta 扩展需要原生协议 |
| OpenAI Responses（`/v1/responses`，适用于 Codex） | 原生 Responses POST 和 HTTP SSE | 可把兼容的无状态输入转换到 Chat Completions 或 Anthropic Messages。使用推理参数、加密历史、续接 ID 或专有工具时，请接入原生 Responses 上游并开启严格保护。 |
| Google Gemini（`/v1beta/models/*`） | 原生 JSON / SSE 与 `x-goog-api-key` 鉴权 | 按上游声明的协议路由或转译 |

原生 SSE 收到一段就转发。跨协议时，网关可能先收齐上游响应，再生成客户端要求的事件。若在意首字延迟，请优先使用同协议路由。

默认的 `protocol_compat_mode: "lenient"` 会剥离部分无法表达的高级字段，如非原生 `anthropic-beta` 头，并在 `GET /v1/gateway/status` 的 `stripped_fields` 记录脱敏计数。需要严格拒绝不兼容字段时可改为 `"strict"`。

配置多个 `upstreams` 后，连接失败或命中 `retry_statuses`（默认 `[429, 500, 502, 503, 504]`）可转到下一个健康上游，故障节点进入冷却。单上游路由只提交一次。

当前 Codex 文档只支持 `wire_api = "responses"`。Hermes 支持给自定义模型别名单独绑定地址和凭据环境变量。Claude Code 请指向提供实际 Claude 模型和原生 Messages 的授权 API，尤其是需要 beta、工具搜索和扩展推理时。Claude Code 官方说明不支持通过网关将它路由给非 Claude 模型。[Codex 配置](https://developers.openai.com/codex/config-reference/) · [Hermes 模型别名](https://hermes-agent.nousresearch.com/docs/user-guide/configuring-models) · [Claude Code 网关](https://code.claude.com/docs/en/llm-gateway) · [Claude Code 协议兼容](https://code.claude.com/docs/en/llm-gateway-protocol)

## 配置和启动

在项目根目录运行 `python3 -m desk.model_config init`，会在忽略版本管理的 `.relay/model-profiles` 一次生成四个私有文件。也可用 `--directory "<新目录>"` 指定位置。重复运行会核对原文件。目录中已有修改时命令会保留修改并报告冲突。

| 文件 | 用途 |
| --- | --- |
| `gateway.json` | 网关路由，所有供应商地址、精确模型 ID、密钥均来自启动进程的环境。 |
| `relaydesk.config.toml` | Codex 独立 profile。安装到用户 Codex 配置目录中同名的新文件后用 `codex --profile relaydesk` 选择。 |
| `hermes.yaml` | Hermes 的 `model_aliases.relaydesk` 定义，可合并到指定测试 profile，再用 `/model relaydesk` 选择。 |
| `claude.sh` | 单次 Claude Code 启动脚本，使用 `relay-claude` 别名。 |

初始化会列出所需环境变量名称。设置 `RELAYDESK_ENABLED_MODELS` 选择一项或多项，例如 `relay-hermes` 或 `relay-codex,relay-claude`。只需为启用的客户端设置 `RELAY_<客户端大写>_UPSTREAM_BASE`、`_MODEL`、`_KEY`，分别对应经确认的 API 前缀、模型 ID 和供应商签发的密钥。所有入口另需 `RELAYDESK_MODEL_KEY`。没有配置真实上游时，本机不会自动复用客户端账号或猜测模型。启动已选路由使用 `python3 -m desk.model_gateway --config .relay/model-profiles/gateway.json`。

如果需要自定义别名或多个路由共用一个上游，可使用下列手工配置。

1. 在私有目录准备 UTF-8 JSON 路由表。每个别名都要填写上游实际模型 ID、其真实支持的原生协议，以及读取地址和凭据的环境变量名。`base_url_env` 所指值是 API 前缀，到版本路径为止，例如官方 OpenAI 的 `https://api.openai.com/v1` 或 Anthropic 的 `https://api.anthropic.com/v1`。受许可的本地供应商池也可使用本机回环 HTTP 前缀。
2. 为入站凭据环境变量 `RELAYDESK_MODEL_KEY` 生成独立的高强度随机值，可用 `python3 -c "import secrets; print(secrets.token_urlsafe(32))"` 在私有终端生成。为所选上游设置它自己的 API 凭据。配置只填环境变量名。可在独立私有启动环境中注入，不必修改通用客户端的登录状态。
3. 用 `python3 -m desk.model_gateway --config "<路由文件>" --port 8771` 启动，或直接在 Avalon Web 控制面「模型网关」一键初始化并启停。默认仅监听本机回环 `127.0.0.1:8771`（OpenAI 格式基址 `http://127.0.0.1:8771/v1`、Anthropic 基址 `http://127.0.0.1:8771`、Gemini 基址 `http://127.0.0.1:8771/v1beta`）。
4. **可选私网监听与受控 Origin 白名单**：若需在同局域网或私网（如 Tailscale `100.64.0.0/10`）内供自有设备接入，可在 `gateway.json` 中显式设置 `"allow_private_network": true`（或启动时传入 `--allow-private-network`），并将 `host` 配置为私网 IP 或 `0.0.0.0`（同时允许私网 HTTP 本地推理上游）；需要浏览器跨域访问时，可通过 `"allowed_origins": ["http://127.0.0.1:8765"]` 配置精确 `http(s)` Origin 白名单（禁止通配符 `*`）。严禁将网关直接暴露至公网，亦勿向不受信任第三方分发入站密钥。

### Web 可视化控制面与按 Agent 独立多 Key

- **Web 可视化控制面**：在 Avalon 协作台「模型网关」页签可直接完成一键初始化（原子生成 `gateway.json` 与 `0600` `.relay/model-profiles/secrets.env`，主密钥默认生成 `avm_*` 高熵随机值）、进程启停与热重载、路由与故障转移池编辑、网络与 `lenient`/`strict` 兼容模式切换、端侧隐私脱敏配置，以及面向主流 IDE/CLI（Cursor、Cline、Roo Code、Windsurf、Trae、Claude Code、Codex、Hermes 等）的一键接入参数预览。控制面始终只回传脱敏提示，绝不回传上游明文密钥。
- **按 Agent 独立多 Key（`avk_*`）**：除主密钥 `RELAYDESK_MODEL_KEY` 外，网关支持在 `.relay/model-profiles/keys.json`（仅落盘加盐哈希，`avk_*` 明文仅在签发当次展示一次）中为每个外部 Agent 单独签发独立 API Key，可绑定 `agent_id`、限定允许调用的路由别名、配置独立 RPM 与每日 Token 预算，并支持随时一键吊销而不影响其他 Agent。

以下为两个独立别名的模板。可按实际可用的 API 只保留一项。新 API 密钥与现有合法供应商池都使用同一契约。对方有正式、获许可的 API 才登记。网关不会导入订阅登录态。 `translation_max_tokens` 仅用于转 Anthropic 而原请求没给输出上限时。省略这项后，此类请求需明确给出上限。

```json
{
  "models": {
    "writer": {
      "model": "replace-with-provider-model-id",
      "base_url_env": "WRITER_API_BASE",
      "api_key_env": "WRITER_API_KEY",
      "protocols": ["chat", "responses"]
    },
    "claude-native": {
      "model": "replace-with-claude-model-id",
      "base_url_env": "CLAUDE_API_BASE",
      "api_key_env": "CLAUDE_PROVIDER_API_KEY",
      "protocols": ["messages"],
      "translation_max_tokens": 4096
    }
  }
}
```

### 常见合规标准上游端点示例（BYOK / 本地推理）

所有远程 HTTPS 路由均要求机主通过环境变量或本机 `0600` `secrets.env` 提供供应商官方签发的 API Key；网关绝不导入、复用或逆向任何消费级网页/订阅登录态。常见标准协议端点示例：

| 上游类型 | 标准 `base_url` 前缀示例 | 支持的原生协议 `protocols` |
| --- | --- | --- |
| **OpenAI 官方 API** | `https://api.openai.com/v1` | `["chat", "responses"]` |
| **Anthropic 官方 API** | `https://api.anthropic.com/v1` | `["messages"]` |
| **Google AI Studio / Gemini 官方 API** | `https://generativelanguage.googleapis.com/v1beta` | `["gemini"]` |
| **Ollama（本机回环推理）** | `http://127.0.0.1:11434/v1` | `["chat"]` |
| **vLLM / llama.cpp / LM Studio（本机回环）** | `http://127.0.0.1:8000/v1` | `["chat"]` |
| **企业自建合规标准网关** | 企业内部 HTTPS 标准前缀（按实际接口声明） | 按实际核验的 `chat` / `responses` / `messages` / `gemini` 声明 |

请仅接入您拥有合法授权的标准端点并遵守上游厂商服务条款（ToS），详见根目录 [LEGAL_AND_COMPLIANCE.md](../LEGAL_AND_COMPLIANCE.md)。机主显式配置地址、模型与凭据并启动网关之前，不会发出任何真实上游请求。

## 给三个客户端出配置

| 客户端 | 命令 | 结果 |
| --- | --- | --- |
| Codex | `python3 -m desk.model_config --client codex --model writer` | 生成独立的用户级配置文件内容。另存为用户 Codex 配置目录中的 `relaydesk.config.toml`，用 `codex --profile relaydesk` 选择 |
| Hermes | `python3 -m desk.model_config --client hermes --model writer` | 生成 `model_aliases` 中的一项，合并后在当前会话输入 `/model relaydesk` 即可选择 |
| Claude Code | `python3 -m desk.model_config --client claude --model claude-native` | 输出仅作用于单次命令的环境设置，选择本路由并使用本地入站凭据 |

生成器只输出文本。合并到已有配置时，保留已有 provider、别名与登录信息。生成器和 HTTP API 均不返回上游密钥。支持 `GET /v1/models` 列出已配置别名。生成配置需使用列表中的精确名称。默认未配置路由时不会启动模型网关。

## 复验

```sh
python3 -m unittest discover -s tests -p 'test_model*.py' -v
```

合成测试覆盖授权检查、接口分派、实际 HTTP 请求与响应格式、原生 Responses SSE、Anthropic beta 与计数、双向文本与工具、拒绝未支持的字段和独立客户端配置。验证生产路由需要真实上游的 API 授权和可达地址，再分别在目标客户端用一条公开问题、一轮函数调用完成验收。配置片段和合成协议测试只能证明各自覆盖的部分。


## 多上游故障转移池与本地网关插件

每个路由别名除了兼容单上游写法外，还支持配置 `upstreams` 故障转移池（按顺序优选健康上游；在返回 `retry_statuses` 默认 `[429, 500, 502, 503, 504]` 或连接失败时自动切换至下一个上游，并将故障上游冷却 `cooldown_seconds` 秒）。运行 `python3 -m desk.model_config pool-template` 可生成完整多上游 + 本地网关插件模板（包含中性别名 `default-chat`、独立原生路由 `claude-official` 及多上游故障转移池 `smart-pool`）。

顶层 `plugins` 数组支持按顺序启用内置本地模型网关插件，或通过显式白名单 `plugin_dir` 加载本地 Python 插件（导出 `create_plugin(options) -> GatewayPlugin`；本地自定义插件由机主自行审核并确保符合上游厂商条款）：

| 插件名 | 作用 |
| --- | --- |
| `model_rewrite` | 按精确值或通配符（如 `default-chat*`、`work-pool*`）改写客户端传入的逻辑模型别名到本机路由（请确保客户端与目标上游协议及条款匹配，避免将 Claude Code 路由至非 Claude 上游） |
| `usage_metrics` | 统计各别名请求数、成败数、Token 用量与平均延迟，并写入本地用量账本，通过 `GET /v1/gateway/status` 查看 |
| `rate_limit` | 按全局或分别名设置每分钟请求上限（RPM），在触发供应商额度窗口前返回 HTTP 429 |
| `privacy_guard` | 出站前在端侧扫描凭据与 PII，支持 `block`（拦截）、`redact`（不可逆脱敏）与可逆语义假名化 `mask`（基于本地 `0600` `.relay/model-profiles/privacy-seed.key` 持久 HMAC Seed，保证多轮 Prompt Cache 稳定命中）。支持 **L1 确定性引擎**（正则/校验和/自定义词表/白名单）与可选 **P1/L2 端侧小模型**（通过独立子进程调用本地 `.relay/models/` 轻量 ONNX INT8 CPU 模型或本机回环 Ollama 识别中文姓名/住址/机构等上下文 PII，支持超时自动回退 L1 且零数据外传） |
| `header_inject` | 为指定路由附加显式非凭据请求头（严禁覆盖 `Authorization` / `x-api-key` / `User-Agent` / `Origin` 等认证与客户端身份头） |
| `audit_log` | 仅落盘元数据 JSONL（时间、别名、协议、上游、状态码、耗时），绝不记录原始提示词或密钥 |
| `agent_budget` | 按 Agent 标识（`X-Avalon-Agent` / 多 Key 绑定）及按 Key 实施滑动 60 秒 RPM 限流、每日 Token 预算熔断与已吊销密钥拦截 |

运维接口：`GET /healthz`（服务存活检查）、`GET /v1/gateway/status`（鉴权后的上游池健康度、故障转移次数、`stripped_fields` 兼容统计与 7 个插件运行指标，不含任何密钥）、`POST /v1/gateway/reload` 或向进程发送 `SIGHUP`（原子热重载路由、多 Key 与插件配置）。通用 OpenAI 兼容客户端可用 `python3 -m desk.model_config --client openai --model <别名>` 输出环境变量。

## 插件兼容性与数据边界

**写第一个插件**　参考[计数器示例](../packages/avalon-plugin-sdk/examples/response_counter.py)与[插件 SDK](../packages/avalon-plugin-sdk/README.md)。此源码快照的网关与 SDK 0.1.0 共用 `GatewayPlugin`、`PluginContext` 和 `PluginError`。新插件可从 `avalon_plugin_sdk` 导入接口并提供 `create_plugin(options)`。已有的 `desk.model_plugins` 导入仍可用。

默认保持工具调用参数脱敏。只有在可信的隔离环境中明确选择 `unmask_in_tool_calls: true` 才允许恢复这些字段。网关启动参数 `--disable-external-plugins` 或 `AVALON_DISABLE_EXTERNAL_PLUGINS=1` 可以阻止外部 Python 插件加载。`--disable-admin-routes` 关闭管理接口。`run_budget` 为每次运行设置预算，和按成员、密钥设置的额度分别生效。
