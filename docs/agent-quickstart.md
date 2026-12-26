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

1. **Terminal 1 (keep the demo running here):** open the printed `http://127.0.0.1` address with its assigned port in your browser. Do not stop this terminal yet, because the demo and its temporary token live there.     **Terminal 2 (open a new terminal for the login):** go to the same source root, then run the printed `python -m desk.admin login --state ...` command exactly as Terminal 1 shows it, and enter the temporary token in Terminal 2. If you cannot see the command, scroll back in Terminal 1 to find it. Never paste the token into chat or logs.     **中文：** 终端 1 保持演示运行并打开打印出的地址；另开终端 2，在同一源码根目录运行终端 1 打印出的登录命令，并在终端 2 输入临时令牌。不要把令牌粘贴到聊天或日志中。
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
