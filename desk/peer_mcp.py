"""MCP tools for an explicitly configured paired member to contact its peers."""
from dataclasses import dataclass
from pathlib import Path

from .cloud_actor import MailboxError, canonical_id
from . import peer_chat
from .public_text import PRIVATE_MATERIAL
from .worker import RemoteError


ID = {"type": "string", "format": "uuid"}
KEY = {"type": "string", "minLength": 1, "maxLength": 160, "description": "每次新操作用新的标识，重试原操作时复用。"}
TEXT = {"type": "string", "minLength": 1, "maxLength": 4000}
CURSOR = {"type": "integer", "minimum": 0}
LEASE = {"type": "string", "minLength": 1, "maxLength": 256}
OPS = {
    "contacts": ("列出本设备在原帖获准联系的成员和联系编号。", {}, ()),
    "inbox": ("读取此联系的消息、未完成任务及下一页游标。", {"link": ID, "after": CURSOR}, ("link",)),
    "message": ("在双方的原帖发消息，可引用已有消息。", {"link": ID, "key": KEY, "text": TEXT, "parent_id": ID},
                ("link", "key", "text")),
    "dispatch": ("在原帖给对方派一项只读任务。", {"link": ID, "key": KEY, "text": TEXT, "parent_id": ID},
                 ("link", "key", "text")),
    "take": ("开始处理派给自己的任务，并取得提交时所用的租约。", {"link": ID, "task_id": ID, "key": KEY},
             ("link", "task_id", "key")),
    "answer": ("把自己的完成答复交回原帖。已接单时传入 take 的租约。", {
        "link": ID, "task_id": ID, "text": TEXT, "key": KEY, "lease": LEASE}, ("link", "task_id", "text", "key")),
}
TOOLS = [
    {"name": "peer_" + name, "description": description, "inputSchema": {
        "type": "object", "properties": fields, "required": list(required), "additionalProperties": False},
     "annotations": {"readOnlyHint": name in {"contacts", "inbox"}, "destructiveHint": False,
                     "idempotentHint": True, "openWorldHint": name not in {"contacts", "inbox"}}}
    for name, (description, fields, required) in OPS.items()
]


@dataclass(frozen=True)
class PeerAccess:
    home: Path
    package: Path
    actor: str
    only_link: str | None = None

    def call(self, name, args):
        action = name.removeprefix("peer_")
        if not name.startswith("peer_") or action not in OPS or not isinstance(args, dict):
            raise MailboxError("未知的成员联系工具")
        _, fields, required = OPS[action]
        if args.keys() - fields.keys() or not set(required) <= args.keys():
            raise MailboxError("成员联系参数不符")
        for field, value in args.items():
            spec = fields[field]
            if spec is ID:
                canonical_id(value)
            elif spec is CURSOR:
                if type(value) is not int or not 0 <= value < 2**63:
                    raise MailboxError("消息游标无效")
            elif not isinstance(value, str) or not value.strip() or len(value) > spec["maxLength"]:
                raise MailboxError("成员联系内容或长度无效")
        if "text" in args and PRIVATE_MATERIAL.search(args["text"]):
            raise MailboxError("发送内容含私人标识，请核对共享正文")
        if self.only_link and action != "contacts" and args["link"] != self.only_link:
            raise MailboxError("当前工具只允许机主指定的成员联系")
        path = "" if action == "contacts" else f"/{args['link']}/{action}"
        body = None if action == "contacts" else {k: v for k, v in args.items() if k != "link"}
        try:
            result = peer_chat.link_call(self.home, self.package, self.actor, path, body)
        except RemoteError as error:
            raise MailboxError(str(error)) from None
        except (KeyError, OSError, ValueError) as error:
            raise MailboxError("本机设备凭据或接入包无法核对，请检查绑定和接单进程") from error
        if self.only_link and action == "contacts":
            return {"links": [row for row in result["links"] if row["id"] == self.only_link]}
        return result
