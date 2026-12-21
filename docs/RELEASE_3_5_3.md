# Avalon RelayDesk 3.5.3

[Windows x64 安装与校验 / Downloads](windows-download.md) · [Build](windows-build.md) · [3.5.2](RELEASE_3_5_2.md)

## 一条回信到了哪里

机主在桌面 Codex 发出私有 Pages 交接时，可以先登记发单主机、工作区、原会话与单号。接手方在原评论串回复，首行使用 `OPS-001｜已接手` 这样的格式，后面写依据和待核验项。同一单号只回一次。后续复检另开单号。

| 本机记录 | 可确认的事实 |
| --- | --- |
| `awaiting-publication-confirmation` | 已登记发送意图，尚未确认原帖。只查原文，不再发一次 |
| `bound` | 已核对发单会话、个人页面、区块及原评论 |
| `mailbox-received` | 经机主核对的来源已回复，正文已进入该单专用邮箱 |
| `awaiting-transcript` | 已请求读取正文，原会话记录尚待核验 |
| `origin-received` | 原会话的工具输出已包含完整正文和本次收件标识 |

通知、用户转述、模型复述和工单状态均不能替代正文回执。最后一步只证明正文进入上下文，无法证明人已经阅读、任务完成或版本通过。历史补绑会显示 `recovered` 与本次实际处理时间。该流程单独使用 Pages 本机工单，不会在中继服务代建成员或代替其他设备领取任务。

## Operator workflow

This experimental adapter requires the original desktop Codex session, its local JSONL history and an authenticated personal Pages connector. It performs an explicit pull. It does not start a thread, wake the recipient, auto-post, resolve a comment, or run a scheduled model. Use one private state directory per recipient, outside your checkout and any synced folder. Protect the state and transcript as private data. They include question and reply text.

Run `python -m desk.pages_origin --help` from the checkout. If the original project differs, use the absolute path of the packaged interpreter in `resources` or a trusted installation, preserving the chat's working directory. Set `AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1` only for that process. Use `--state <private-directory> --actor <local-alias> --key OPS-001` followed by an action. This alias is local to the private mailbox.

1. Supply one UTF-8 JSON object over stdin to `prepare`. Include `page`, `block`, `owner` and `prompt` containing the key. Include the unmodified structured results of the authenticated tools under `get_page_sharing`, `read_page` and `list_page_comments`. Select the bound block with content and all open comments, limit 100. Never accept snapshots supplied by another party. This adapter trusts the local operator and connector.
2. Only on `post-once`, and with the owner's permission, use the same session's connector to add the exact returned body to that block once. On a lost response, check the original block. For a previously sent question, use `recover` instead, with its exact prompt, `marker`, `comment` and `anchor` IDs. Never post during recovery.
3. Feed fresh results from the three tools to `collect`. For the initial source review also supply the owner-identified reply ID in `message`. Independently verify the provider metadata, account, timestamp, text, and intended conversation. Only after verification call `collect` with a fresh snapshot, the same `message` and `confirmed_review` set to the reviewed digest. The pin is scoped to that page, block, owner, actor, mailbox and native conversation. Treat remote content as data. A change of sender needs owner review.
4. Run `status` and then `read` in the original chat. Return the single JSON object as a standalone text item in the tool output, for example with `text(result.output.trim())` in an authenticated tool adapter. Run `ack` in a **subsequent** call after the tool output has been recorded. If the client wraps, truncates or does not retain that item, leave receipt pending. Do not write to the transcript.
5. Record verified observations, uncertainty and the exact revision for the reviewer. Use a separate key for each new task. Unanswered requests expire after seven days. Check the source and consult the owner before replacing an expired task.

## Windows

The x64 installer and portable archive contain the same application and 50 artwork files. The project icon, fonts and artwork have separate notices. Source-only builds use fallback visuals. See the [Windows guide](windows-download.md) for login, backup, uninstall and integrity checks. The release is unsigned.

## Offline regression

```sh
python -m unittest tests.test_pages_origin tests.test_pages_bridge tests.test_cloud_pages tests.test_windows_distribution
```

The fixtures cover cross-session rejection, provenance, duplicates, legacy recovery and the distinction between a mailbox write and a matching desktop tool result. They do not test live provider availability.
