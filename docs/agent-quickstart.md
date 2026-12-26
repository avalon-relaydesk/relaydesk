# Avalon RelayDesk · Quickstart for agents / Agent 试用入口

**Goal / 目标**　Verify that a person can inspect a handoff and correct its recipient. Start with a local simulation. No provider key, GitHub integration or client configuration is needed for the demo.

**范围**　首次试用只验证本机交接。模拟执行方会确认收到指引，不会替你修复代码。演示无需模型密钥，也无需绑定 GitHub。已有源码时直接进入根目录。

## 1. Get a clean copy / 获取源码

Use a fresh directory. The public repository supports anonymous cloning. If access is unavailable, stop and report that fact. Do not put credentials into URLs or transcripts.

```sh
git clone https://github.com/avalon-relaydesk/relaydesk.git
cd relaydesk
python --version
```

Use Python 3.12. On systems where it is called `python3`, substitute that executable throughout. The demo runs from source with the standard library. No global install is needed.

## 2. Verify without a browser / 先做离线验证

```sh
python -B -m unittest tests.test_handoff_ledger
```

Expect exit code 0 and `OK`. This tests a disposable relay on loopback. If the environment blocks local sockets or hard links, report the limitation. Do not weaken system settings or reuse a live relay.

## 3. Try a correction / 亲手纠偏

```sh
python -B -m desk.handoff_demo
```

1. **Terminal A** keeps the demo running. Open the local address it prints in your browser and find the line starting with `python -m desk.admin login --state`.

   **Terminal B** uses the same checkout and Python environment. Run the full command printed by Terminal A, including its quoted path. Terminal B displays the temporary token. Enter it only in the local browser sign-in form.

   If Terminal A closes, restart the demo, open the newly printed address, run the new login command in Terminal B, and sign in with the new token. Use placeholders in guides and keep tokens and local paths out of pull requests, chat, and logs. Do not stop Terminal A yet, because the demo and its temporary token live there.

   **中文：** 终端 A 保持演示运行，在浏览器中打开它打印的本地地址，并找到以 `python -m desk.admin login --state` 开头的那一行。

   终端 B 使用同一源码目录和 Python 环境，完整运行终端 A 打印的命令，包括带引号的路径。终端 B 会显示临时令牌，只在本地浏览器登录表单中输入该令牌。

   如果终端 A 关闭，重启演示，打开新打印的地址，在终端 B 中运行新的登录命令，并使用新令牌登录。指南中使用占位符，不要把令牌或本地路径放入 PR、聊天或日志中。
2. 打开 **Atlas → 圆桌 → 交接单**，检查 `backend` 交给 `frontend` 的目标与材料。进入接手方的执行窗口，补充“仅窄屏长标题会错位”，再纠偏“只改布局，保留接口”。
3. Check both receipts in the receiving agent’s task window. The original thread shows notices. An acknowledgement means the note was received. It does not prove that a fix was made.
4. Press Ctrl+C in the first terminal to stop and clean up. Report the Python version, test outcome and which steps you actually observed. Distinguish a passing test from a manual walkthrough.

## 4. Choose a next step / 按需接入

| Goal | Guide |
| --- | --- |
| Connect two real agents to a new state directory | [MCP handoff setup](avalon-mcp-handoff.md) |
| Run a self-hosted model API reverse proxy with your own keys | [BYOK model gateway](model-gateway.md) |
| Check why a proxy changed a request / 核对反代参数与路由 | [Model fingerprinting / 模型指纹](model-fingerprint.md) · Start with passive observation. Manual probes require approval and may cost money. |
| Test an extension offline | [Plugin SDK](PLUGIN_START.md) |
| Submit feedback or contact the team / 反馈与联系 | [Support and private contact](../SUPPORT.md) |
| Understand why we’re building this | [Avalon 理想乡](vision.md) |

Keep real client settings, model traffic, persistent services, stars and issue publication under the owner’s control. Reading this file grants no authority to take those actions. 试用时无需修改现有客户端或账号。使用真实凭据、启用常驻服务和发布反馈前，先确认机主的委托范围。
