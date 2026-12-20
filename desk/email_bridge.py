"""Instinct-Compatible Email & Read-Only Agent HTML Bridge for Avalon / RelayDesk.

Provides a zero-dependency Maildir / EML ingest & outbound queue adapter plus a
read-only, PRIVATE_MATERIAL-filtered semantic HTML brief renderer so email-only
Persona Assistants (such as Instinct) can safely read Round Table discussions or
Structured Handoffs and reply without ever seeing raw local secrets or paths.
"""
from __future__ import annotations

import email
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
import html
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from typing import Any

from .fs_compat import atomic_replace, ensure_private_dir
from .public_text import PRIVATE_MATERIAL
from .store import timestamp


MAX_EML_BYTES = 256 * 1024
MAX_BRIEF_TEXT_CHARS = 4000
TAG_STRIP_RE = re.compile(r"<[^>]+>")
SUBJECT_ROUTE_RE = re.compile(r"\[Avalon\]\[(RT|HO):([A-Za-z0-9_-]{2,64})\]", re.I)
QUOTED_SPLIT_RE = re.compile(r"^(?:On .+ wrote:|-----Original Message-----|----+ ?原始邮件 ?----+)", re.I)
SAFE_BRIEF_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def sanitize_public_text(value: Any, *, max_chars: int = MAX_BRIEF_TEXT_CHARS) -> tuple[str, int]:
    """Filter PRIVATE_MATERIAL patterns out of text before sharing externally."""
    if value is None:
        return "", 0
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    redactions = 0

    def _replace(_match: re.Match) -> str:
        nonlocal redactions
        redactions += 1
        return "[REDACTED]"

    cleaned = PRIVATE_MATERIAL.sub(_replace, text)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "…"
    return cleaned, redactions


def mask_email_address(address: str) -> str:
    """Mask local-part of an email address for privacy-safe summaries."""
    _, addr = parseaddr(address or "")
    if "@" not in addr:
        return "unknown"
    local, domain = addr.split("@", 1)
    if len(local) <= 2:
        masked_local = local[:1] + "*"
    else:
        masked_local = local[0] + "***" + local[-1]
    return f"{masked_local}@{domain}"


def parse_subject_route(subject: str) -> tuple[str, str | None]:
    """Extract `[Avalon][RT:<id>]` or `[Avalon][HO:<id>]` routing metadata."""
    match = SUBJECT_ROUTE_RE.search(subject or "")
    if not match:
        return "inbox", None
    prefix = match.group(1).upper()
    target_id = match.group(2)
    return ("roundtable" if prefix == "RT" else "handoff"), target_id


def _strip_quoted_reply(text: str) -> str:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if QUOTED_SPLIT_RE.match(stripped):
            break
        if stripped.startswith(">"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _extract_body_text(msg: EmailMessage) -> str:
    if msg.is_multipart():
        html_fallback = ""
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            disp = str(part.get_content_disposition() or "").lower()
            if disp == "attachment":
                continue
            ctype = part.get_content_type()
            try:
                payload = part.get_content()
            except Exception:
                raw = part.get_payload(decode=True) or b""
                payload = raw.decode("utf-8", errors="replace")
            if ctype == "text/plain" and isinstance(payload, str) and payload.strip():
                return payload
            if ctype == "text/html" and isinstance(payload, str) and not html_fallback:
                html_fallback = TAG_STRIP_RE.sub(" ", payload)
        return re.sub(r"\s+", " ", html_fallback).strip()
    try:
        payload = msg.get_content()
    except Exception:
        raw = msg.get_payload(decode=True) or b""
        payload = raw.decode("utf-8", errors="replace")
    if msg.get_content_type() == "text/html":
        return re.sub(r"\s+", " ", TAG_STRIP_RE.sub(" ", str(payload))).strip()
    return str(payload or "")


def parse_eml(raw_eml: bytes | str) -> dict:
    """Parse an RFC-822 / EML message into a sanitized Avalon bridge envelope."""
    raw_bytes = raw_eml.encode("utf-8") if isinstance(raw_eml, str) else bytes(raw_eml)
    if len(raw_bytes) > MAX_EML_BYTES:
        raise ValueError(f"EML 大小超过上限 ({MAX_EML_BYTES} 字节)")
    msg = email.message_from_bytes(raw_bytes, policy=policy.default)
    raw_subject = str(msg.get("Subject", "") or "")
    target_kind, target_id = parse_subject_route(raw_subject)
    clean_subject, subj_redactions = sanitize_public_text(raw_subject, max_chars=300)
    raw_body = _extract_body_text(msg)
    reply_only = _strip_quoted_reply(raw_body)
    clean_body, body_redactions = sanitize_public_text(reply_only or raw_body, max_chars=MAX_BRIEF_TEXT_CHARS)

    sender_name, sender_addr = parseaddr(str(msg.get("From", "") or ""))
    _, recipient_addr = parseaddr(str(msg.get("To", "") or ""))
    clean_sender_name, name_redactions = sanitize_public_text(sender_name, max_chars=120)

    return {
        "message_id": str(msg.get("Message-ID", "") or "").strip() or f"<avalon-{secrets.token_hex(8)}@local>",
        "in_reply_to": str(msg.get("In-Reply-To", "") or "").strip() or None,
        "date": str(msg.get("Date", "") or "").strip() or timestamp(),
        "sender_display": clean_sender_name or mask_email_address(sender_addr),
        "sender_masked": mask_email_address(sender_addr),
        "recipient_masked": mask_email_address(recipient_addr),
        "subject": clean_subject,
        "target_kind": target_kind,
        "target_id": target_id,
        "body": clean_body,
        "redactions": subj_redactions + body_redactions + name_redactions,
    }


def _atomic_write_bytes(target: Path, data: bytes, *, mode: int = 0o600) -> None:
    ensure_private_dir(target.parent, parents=True, exist_ok=True)
    if os.path.lexists(target) and target.is_symlink():
        raise ValueError(f"拒绝写入符号链接：{target.name}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.tmp-", dir=target.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _detect_record_kind(record: dict, kind: str | None) -> str:
    if kind in {"roundtable", "handoff"}:
        return kind
    if "turns" in record or "topic" in record or "participants" in record:
        return "roundtable"
    if "gave" in record or "withheld" in record or "goal" in record:
        return "handoff"
    return "roundtable"


def _validate_brief_id(raw_id: Any) -> str:
    """Strictly validate brief/record id for safe filename generation (blocks path traversal)."""
    if raw_id is None:
        return "item"
    if not isinstance(raw_id, str):
        raise ValueError("record.id 必须为字符串")
    text = raw_id.strip()
    if not text:
        return "item"
    if _UUID_RE.fullmatch(text):
        return text.replace("-", "")[:12]
    if not SAFE_BRIEF_ID_RE.fullmatch(text):
        raise ValueError(f"record.id 包含非法字符或路径穿越序列：{text[:48]!r}")
    return text


def _safe_id_label(raw_id: Any) -> str:
    """Shorten UUIDs into non-UUID short handles so rendered briefs never leak raw UUIDs."""
    text = str(raw_id or "").strip()
    if not text:
        return "item"
    if _UUID_RE.fullmatch(text):
        return text.replace("-", "")[:12]
    cleaned, _ = sanitize_public_text(text, max_chars=48)
    return cleaned


def render_agent_brief_html(
    record: dict,
    *,
    kind: str | None = None,
    reply_address: str | None = None,
) -> str:
    """Render a read-only, sanitized semantic HTML brief for email/web Persona Assistants.

    Strictly filters PRIVATE_MATERIAL, escapes all HTML entities, avoids <script>,
    inline event handlers, and external links so automated agents (e.g. Instinct)
    can read and summarize safely.
    """
    if not isinstance(record, dict):
        raise ValueError("record 必须为字典对象")
    resolved_kind = _detect_record_kind(record, kind)
    total_redactions = 0

    def esc(val: Any, *, max_chars: int = MAX_BRIEF_TEXT_CHARS) -> str:
        nonlocal total_redactions
        clean, count = sanitize_public_text(val, max_chars=max_chars)
        total_redactions += count
        return html.escape(clean, quote=True)

    short_id = html.escape(_safe_id_label(record.get("id")), quote=True)
    sections: list[str] = []

    if resolved_kind == "roundtable":
        title = esc(record.get("topic") or "Avalon Round Table Brief", max_chars=240)
        status = esc(record.get("status") or "open", max_chars=40)
        mode = esc(record.get("mode") or "manual", max_chars=40)
        raw_participants = record.get("participants") or []
        part_labels = []
        for item in raw_participants:
            if isinstance(item, dict):
                actor = esc(item.get("actor") or item.get("id") or "agent", max_chars=64)
                role = esc(item.get("seat_role") or item.get("role") or "participant", max_chars=40)
                part_labels.append(f"{actor} ({role})")
            else:
                part_labels.append(esc(item, max_chars=64))
        projects = [
            esc(p.get("alias") if isinstance(p, dict) else p, max_chars=80)
            for p in (record.get("project_bindings") or [])
        ]
        material = esc(record.get("shared_material") or record.get("material") or "", max_chars=4000)

        sections.append(
            "<section data-section=\"overview\">"
            f"<h2>Overview</h2>"
            "<dl>"
            f"<dt>Brief Ref</dt><dd>RT:{short_id}</dd>"
            f"<dt>Status</dt><dd>{status} ({mode})</dd>"
            f"<dt>Participants</dt><dd>{', '.join(part_labels) or 'none'}</dd>"
            + (f"<dt>Bound Projects</dt><dd>{', '.join(projects)}</dd>" if projects else "")
            + "</dl>"
            + (f"<h3>Shared Read-Only Material</h3><pre>{material}</pre>" if material else "")
            + "</section>"
        )

        turns = record.get("turns") or []
        if turns:
            items_html = []
            for turn in turns[:40]:
                if not isinstance(turn, dict):
                    continue
                author = esc(turn.get("actor") or turn.get("author") or "member", max_chars=64)
                stance = esc(turn.get("stance") or "analysis", max_chars=32)
                text = esc(turn.get("text") or turn.get("body") or "", max_chars=2000)
                items_html.append(f"<li><strong>{author}</strong> [{stance}]: {text}</li>")
            sections.append(f"<section data-section=\"turns\"><h2>Discussion Turns</h2><ol>{''.join(items_html)}</ol></section>")

        conclusion = record.get("conclusion")
        if conclusion:
            summary = esc(conclusion.get("decision") if isinstance(conclusion, dict) else conclusion, max_chars=2000)
            sections.append(f"<section data-section=\"conclusion\"><h2>Conclusion</h2><p>{summary}</p></section>")

        reply_tag = f"[Avalon][RT:{short_id}]"
    else:
        project = esc(record.get("project") or "project", max_chars=120)
        title = f"Handoff: {project}"
        status = esc(record.get("status") or "open", max_chars=40)
        from_actor = esc(record.get("from_actor") or "sender", max_chars=64)
        to_actor = esc(record.get("to_actor") or "recipient", max_chars=64)
        goal = esc(record.get("goal") or "", max_chars=1200)
        branch = esc(record.get("branch") or "", max_chars=120)

        sections.append(
            "<section data-section=\"overview\">"
            "<h2>Handoff Overview</h2>"
            "<dl>"
            f"<dt>Brief Ref</dt><dd>HO:{short_id}</dd>"
            f"<dt>Project</dt><dd>{project}</dd>"
            f"<dt>Route</dt><dd>{from_actor} -&gt; {to_actor}</dd>"
            f"<dt>Status</dt><dd>{status}</dd>"
            + (f"<dt>Branch</dt><dd>{branch}</dd>" if branch else "")
            + f"<dt>Goal</dt><dd>{goal}</dd>"
            "</dl>"
            "</section>"
        )

        gave_items = []
        for entry in (record.get("gave") or [])[:24]:
            if isinstance(entry, dict):
                ekind = esc(entry.get("kind") or "info", max_chars=40)
                esum = esc(entry.get("summary") or "", max_chars=1200)
                eref = esc(entry.get("ref") or "", max_chars=200)
                suffix = f" ({eref})" if eref else ""
                gave_items.append(f"<li><strong>[{ekind}]</strong> {esum}{suffix}</li>")
            else:
                gave_items.append(f"<li>{esc(entry, max_chars=1200)}</li>")
        sections.append(
            f"<section data-section=\"gave\"><h2>Explicitly Shared (Gave)</h2>"
            f"<ul>{''.join(gave_items) or '<li>None</li>'}</ul></section>"
        )

        withheld_items = []
        for entry in (record.get("withheld") or [])[:24]:
            if isinstance(entry, dict):
                witem = esc(entry.get("item") or "item", max_chars=200)
                wreason = esc(entry.get("reason") or "withheld", max_chars=400)
                withheld_items.append(f"<li><strong>{witem}</strong> — {wreason}</li>")
            else:
                withheld_items.append(f"<li>{esc(entry, max_chars=400)}</li>")
        sections.append(
            f"<section data-section=\"withheld\"><h2>Explicitly Withheld</h2>"
            f"<ul>{''.join(withheld_items) or '<li>None declared</li>'}</ul></section>"
        )

        steps = [f"<li>{esc(s, max_chars=400)}</li>" for s in (record.get("next_steps") or [])[:16]]
        if steps:
            sections.append(f"<section data-section=\"next-steps\"><h2>Next Steps</h2><ol>{''.join(steps)}</ol></section>")

        reply_tag = f"[Avalon][HO:{short_id}]"

    privacy_notice = (
        f"Read-only Avalon brief. Private material scrubbed: {total_redactions} redaction(s)."
        if total_redactions
        else "Read-only Avalon brief. Verified clean of private local paths and secrets."
    )
    reply_hint = f"Reply via email using subject prefix {reply_tag}"
    if reply_address:
        reply_hint += f" to {html.escape(mask_email_address(reply_address), quote=True)}"

    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head>\n"
        "<meta charset=\"utf-8\">\n"
        "<meta name=\"robots\" content=\"noindex,nofollow\">\n"
        f"<title>{title} — Avalon Read-Only Brief</title>\n"
        "</head>\n"
        "<body>\n"
        f"<article data-avalon-kind=\"{resolved_kind}\" data-avalon-ref=\"{short_id}\" data-redactions=\"{total_redactions}\">\n"
        f"<header><h1>{title}</h1><p>{html.escape(privacy_notice, quote=True)}</p></header>\n"
        + "\n".join(sections)
        + f"\n<footer><p>{html.escape(reply_hint, quote=True)}</p></footer>\n"
        "</article>\n"
        "</body>\n"
        "</html>\n"
    )


class EmailBridge:
    """Local Maildir / EML ingest & outbound queue adapter for email-only agents."""

    def __init__(self, root_dir: Path | str, *, from_address: str = "avalon-bridge@localhost.invalid"):
        self.root = Path(root_dir).expanduser().resolve()
        self.from_address = from_address
        self.inbox_new = self.root / "inbox" / "new"
        self.inbox_cur = self.root / "inbox" / "cur"
        self.outbox_queued = self.root / "outbox" / "queued"
        self.outbox_sent = self.root / "outbox" / "sent"
        self.briefs_dir = self.root / "briefs"
        for folder in (self.inbox_new, self.inbox_cur, self.outbox_queued, self.outbox_sent, self.briefs_dir):
            ensure_private_dir(folder, parents=True, exist_ok=True)

    def ingest_raw_eml(self, raw_eml: bytes | str, *, filename: str | None = None) -> dict:
        """Store an incoming EML into inbox/cur and return its parsed sanitized record."""
        raw_bytes = raw_eml.encode("utf-8") if isinstance(raw_eml, str) else bytes(raw_eml)
        parsed = parse_eml(raw_bytes)
        raw_base = Path(str(filename or "")).name if filename else ""
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_base).lstrip(".")
        if not safe_name or safe_name in {".", "..", ".eml"}:
            safe_name = f"msg-{secrets.token_hex(8)}.eml"
        if not safe_name.endswith(".eml"):
            safe_name += ".eml"
        inbox_root = self.inbox_cur.resolve()
        dest = (inbox_root / safe_name).resolve(strict=False)
        if not dest.is_relative_to(inbox_root) or dest.parent != inbox_root:
            raise ValueError("EML 存储文件名越界")
        _atomic_write_bytes(dest, raw_bytes, mode=0o600)
        parsed["stored_file"] = dest.name
        return parsed

    def ingest_maildir(self) -> list[dict]:
        """Scan inbox/new for pending .eml files, parse safely, and move to inbox/cur."""
        ingested = []
        for entry in sorted(self.inbox_new.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.name.startswith("."):
                continue
            raw = entry.read_bytes()
            parsed = parse_eml(raw)
            dest = self.inbox_cur / entry.name
            if dest.exists():
                dest = self.inbox_cur / f"{entry.stem}-{secrets.token_hex(4)}{entry.suffix or '.eml'}"
            atomic_replace(entry, dest)
            parsed["stored_file"] = dest.name
            ingested.append(parsed)
        return ingested

    def queue_outbound(
        self,
        *,
        to_address: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        in_reply_to: str | None = None,
        target_kind: str | None = None,
        target_id: str | None = None,
    ) -> dict:
        """Sanitize and atomically enqueue an outbound RFC-822 EML message."""
        if not isinstance(to_address, str) or "@" not in to_address:
            raise ValueError("to_address 必须为合法邮箱地址")
        clean_subject, subj_red = sanitize_public_text(subject, max_chars=240)
        clean_text, text_red = sanitize_public_text(text_body, max_chars=MAX_BRIEF_TEXT_CHARS)
        clean_html = None
        html_red = 0
        if html_body is not None:
            clean_html, html_red = sanitize_public_text(html_body, max_chars=MAX_EML_BYTES // 2)

        msg = EmailMessage()
        msg["From"] = self.from_address
        msg["To"] = to_address
        msg["Subject"] = clean_subject
        msg["Date"] = formatdate(localtime=False)
        msg_id = make_msgid(domain="avalon.local")
        msg["Message-ID"] = msg_id
        msg["Auto-Submitted"] = "auto-generated"
        msg["X-Avalon-Bridge"] = "email-instinct"
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if target_kind:
            msg["X-Avalon-Target-Kind"] = str(target_kind)
        if target_id:
            msg["X-Avalon-Target-Id"] = _safe_id_label(target_id)
        msg.set_content(clean_text)
        if clean_html:
            msg.add_alternative(clean_html, subtype="html")

        queue_id = f"out-{secrets.token_hex(8)}"
        eml_path = self.outbox_queued / f"{queue_id}.eml"
        meta_path = self.outbox_queued / f"{queue_id}.json"
        _atomic_write_bytes(eml_path, msg.as_bytes(), mode=0o600)
        meta = {
            "queue_id": queue_id,
            "message_id": msg_id,
            "to_masked": mask_email_address(to_address),
            "subject": clean_subject,
            "target_kind": target_kind,
            "target_id": _safe_id_label(target_id) if target_id else None,
            "redactions": subj_red + text_red + html_red,
            "queued_at": timestamp(),
            "status": "queued",
        }
        _atomic_write_bytes(meta_path, (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600)
        return meta

    def queue_brief_email(self, record: dict, *, to_address: str, kind: str | None = None) -> dict:
        """Render a read-only HTML brief for a roundtable/handoff and queue it for delivery."""
        if not isinstance(record, dict):
            raise ValueError("record 必须为字典对象")
        resolved_kind = _detect_record_kind(record, kind)
        short_id = _validate_brief_id(record.get("id"))
        prefix = "RT" if resolved_kind == "roundtable" else "HO"
        raw_title = record.get("topic") if resolved_kind == "roundtable" else record.get("project")
        clean_title, _ = sanitize_public_text(raw_title or "Avalon Brief", max_chars=120)
        subject = f"[Avalon][{prefix}:{short_id}] {clean_title}"
        brief_html = render_agent_brief_html(record, kind=resolved_kind, reply_address=self.from_address)
        plain_text = (
            f"Avalon Read-Only Brief ({prefix}:{short_id})\n"
            f"Title: {clean_title}\n"
            f"Reply with Subject: [Avalon][{prefix}:{short_id}] to participate.\n"
        )
        briefs_root = self.briefs_dir.resolve()
        brief_file = (briefs_root / f"{prefix.lower()}-{short_id}.html").resolve(strict=False)
        if not brief_file.is_relative_to(briefs_root) or brief_file.parent != briefs_root:
            raise ValueError("brief 文件路径越界")
        _atomic_write_bytes(brief_file, brief_html.encode("utf-8"), mode=0o600)
        return self.queue_outbound(
            to_address=to_address,
            subject=subject,
            text_body=plain_text,
            html_body=brief_html,
            target_kind=resolved_kind,
            target_id=short_id,
        )

    def list_outbox(self) -> list[dict]:
        items = []
        for meta_file in sorted(self.outbox_queued.glob("*.json")):
            if meta_file.is_symlink():
                continue
            try:
                items.append(json.loads(meta_file.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return items

    def mark_sent(self, queue_id: str) -> dict:
        if not re.fullmatch(r"out-[a-f0-9]{16}", queue_id):
            raise ValueError("queue_id 格式无效")
        eml_src = self.outbox_queued / f"{queue_id}.eml"
        meta_src = self.outbox_queued / f"{queue_id}.json"
        if not eml_src.is_file() or not meta_src.is_file():
            raise FileNotFoundError(f"找不到待发送邮件：{queue_id}")
        meta = json.loads(meta_src.read_text(encoding="utf-8"))
        meta["status"] = "sent"
        meta["sent_at"] = timestamp()
        atomic_replace(eml_src, self.outbox_sent / eml_src.name)
        _atomic_write_bytes(
            self.outbox_sent / meta_src.name,
            (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            mode=0o600,
        )
        meta_src.unlink()
        return meta
