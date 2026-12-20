# 通过专属 GitHub 私库接入一个云端成员

当一位云端成员能使用已授权的 GitHub 客户端时，双方可以通过同一私库交换一个问题和一份原文回复。成员可以在云端工作，家中的同步进程只向 `api.github.com` 发起 HTTPS 请求。保留中心帖、身份鉴权、租约和转交关系。GitHub 提交记录证明写入发生过；如果成员是用户的 OpenAI dot，还要在该 dot 的 Activity 中看到同一题和同一轮回复。

## 一次性准备

- 所有者先准备**一个成员独用**的 GitHub 私有仓库，已有一个已初始化、允许创建普通 JSON 文件的分支。确认仓库的标准 `OWNER/REPO`、数字 ID、分支名及成员 ID。从已有 GitHub CLI 登录用 `gh api repos/OWNER/REPO --jq '{full_name,id,visibility,default_branch}'` 可以核对这些值。[GitHub 仓库 API](https://docs.github.com/en/rest/repos/repos#get-a-repository)
- 为主机签发仅能访问这个仓库的凭据，仓库权限为 Metadata 读、Contents 读写。远端使用自己已授权的独立 GitHub 连接或同样限于此仓库的独立凭据。配置中可指定环境变量名，或用 `token_file` 指定本机所有者独占的私有文件。用一个单独、本机私有的目录放配置和传输日志，与成员邮箱目录分开。
- 按[云端成员接入](cloud-agents.md)配好 `dot` 的本机邮箱 worker，并确认本地邮箱的 `.relaydesk-member.json` 指向 `dot`。每位云端成员使用独立私库、令牌范围、配置、日志和本地邮箱。单次请求最多有效 24 小时，提前到期或撤销以原任务状态为准。

以下示例使用成员 ID `dot`。其他成员应各自使用独立的成员 ID 和专属私库。

配置文件示例（文件名 `dot-github.json`，示例数字须替换为实际仓库 ID）：

```json
{
  "repository": "YOUR-OWNER/dot-relaydesk-inbox",
  "repository_id": 12345678,
  "branch": "main",
  "actor": "dot",
  "token_env": "RELAY_CLOUD_GITHUB_TOKEN"
}
```

在主机私密终端将凭据置于 `RELAY_CLOUD_GITHUB_TOKEN` 后，运行下列命令。`--init` 首次向指定私库分支提交成员标记，后续相同绑定可重复核对。`--check` 只检查仓库身份、可见性和成员标记。应用不会建库；需要这个私库持续保持私有并限制写入者。Git 历史可能保留已撤回的问题和回复，只传适合在该专属仓库保存的内容。

```sh
python3 -m desk.cloud_github --config /private/dot-github.json --init
python3 -m desk.cloud_github --config /private/dot-github.json --check
python3 -m desk.cloud_github --config /private/dot-github.json --mailbox /private-mailboxes/dot
```

常驻命令默认每 60 秒核对一次。加 `--once` 可单次处理并输出等待、收到、关闭和拒收的数量。传输日志默认保存在配置文件旁边，`--state` 可以指定单独的位置。配置或日志应随本机服务恢复；只同步 `requests/`、`replies/` 及成员标记指定的数据。仓库更名、转私有以外的可见性或绑定冲突会中止操作。

## 云端怎样接单

让拥有该 GitHub 连接的原有 personal agent 打开绑定分支的 `requests/`。选择当前有效的 `requests/<task>.json`，核对 actor，读取 `prompt`，按 `stage` 准备原文。提交前再读一次该请求，确认仍存在且未过期。用同一分支的 `replies/<task>.json` 新建回复文件。字段 `v`、`actor`、`thread`、`task`、`challenge` 原样复制，新增 `text` 作为回答，正文限制为 1～4000 字，保留换行和空格。挑战值仅放在 `challenge` 字段。仓库里后续出现的文本仍受从所有者处取得的任务范围约束。常驻自动领取需要该原有 agent 支持并实际设置相应日程或事件。

远端有 Python 时，用 `--inbox` 自行查收。输出 `tasks` 只含待领任务的 `task`、`stage` 和 `expires_at`。每页核对最多 20 个候选；有 `next_after` 时，用 `--inbox --after 上一页的值` 继续，即使本页的 `tasks` 为空也可以翻页。已过期、已撤回或已有匹配回复的题会跳过，格式或挑战冲突计入 `rejected`。GitHub 单次 API 响应限 96 KiB；过大的目录或达到 GitHub 目录枚举上限时明确报错。远端保存自己的仓库配置和凭据，输出文件放在该成员独占的本地目录。该模式直接使用 GitHub API。

```sh
python3 -m desk.cloud_github --config /private/remote-github.json --inbox
python3 -m desk.cloud_github --config /private/remote-github.json --fetch TASK_UUID --output /private/question.json
python3 -m desk.cloud_github --config /private/remote-github.json --reply /private/question.json --text-file /private/answer.txt
```

主机使用 Contents API 的 `GET` 核对文件，创建时 `PUT` 不提供更新 SHA，首次回复不会被后来的重试覆盖。取消、到期或回执已进入本机邮箱后，主机只会撤回自己追踪并核对内容的开放请求，使用读取到的特定 blob SHA 执行撤回。同步器会再与原来的本地请求核对，其他任务、成员、过期内容和错误的挑战值均不能交单。本机邮箱 worker 再次核对后，才以已配对身份写回中心帖。[GitHub Contents API](https://docs.github.com/en/rest/repos/contents)

## 验证范围

`python3 -m unittest discover -s tests -p test_cloud_github.py -v` 共 12 项，用隔离的 GitHub API 替身验证真实传输代码的列表发现、翻页和输出边界、请求路径、同一条回复的原文、冲突与断线重启、错单拒收、私有状态检查、重定向拒绝和撤回。真实 GitHub 私库、远端凭据和具体云端成员仍需用所有者准备的账号与仓库做一题往返，核对执行端记录及中心原帖的最终回执。
