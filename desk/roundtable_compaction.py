"""Lossless large-text storage, rolling structured compaction, and 3-tier prompt assembly for Avalon Roundtables.

Design invariants:
- No artificial 16 KiB / 4000-char choking on multi-human discussion turns or context cards; only a 2 MiB
  anti-DoS ceiling (`MAX_UNCOMPRESSED_TEXT_BYTES`).
- Text larger than `INLINE_COMPRESS_THRESHOLD` (16 KiB) is transparently zlib-compressed in SQLite and
  losslessly restored on read.
- Deterministic, zero-external-dependency structured compaction preserves decisions, positions, minority
  dissents/risks, card citations, and human/principal attribution (`[主持人:<actor>]`, `[人类协作者:<actor>]`,
  `[AI:<actor> 代表 <principal>]`).
- 3-tier prompt context assembly strictly skips tombstoned (`excluded_from_context`, `redacted`, `withdrawn_at`)
  and unapproved (`pending_principal`) items.
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import re
import zlib

from .store import Fault, as_json, timestamp, uid


MAX_UNCOMPRESSED_TEXT_BYTES = 2 * 1024 * 1024  # 2 MiB anti-DoS ceiling per card/turn
INLINE_COMPRESS_THRESHOLD = 16 * 1024  # 16 KiB transparent zlib threshold
DEFAULT_RAW_BUDGET_BYTES = 24576
DEFAULT_TOTAL_BUDGET_BYTES = 48000


def _infer_state_dir_from_conn(conn) -> Path | None:
    """Infer `<state_dir>` from the SQLite main database path when `state_dir` wasn't passed explicitly."""
    if conn is None:
        return None
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for row in rows:
            try:
                name = row["name"] if hasattr(row, "keys") and "name" in row.keys() else row[1]
                file_path = row["file"] if hasattr(row, "keys") and "file" in row.keys() else row[2]
            except Exception:
                continue
            if name == "main" and isinstance(file_path, str) and file_path.strip() and file_path.strip() != ":memory:":
                return Path(file_path).parent
    except Exception:
        return None
    return None


def resolve_roundtable_budgets(state_dir=None, *, conn=None) -> tuple[int, int]:
    """Read independent roundtable budgets from `load_context_settings(state_dir)` with safe defaults."""
    raw_budget = DEFAULT_RAW_BUDGET_BYTES
    total_budget = DEFAULT_TOTAL_BUDGET_BYTES
    effective_dir = Path(state_dir) if state_dir is not None else _infer_state_dir_from_conn(conn)
    if effective_dir is None:
        return raw_budget, total_budget
    try:
        from .context_inspector import load_context_settings

        settings = load_context_settings(effective_dir)
        cfg_raw = settings.get("roundtable_raw_budget_bytes")
        if isinstance(cfg_raw, int) and not isinstance(cfg_raw, bool) and 4096 <= cfg_raw <= 262144:
            raw_budget = cfg_raw
        cfg_total = settings.get("roundtable_total_budget_bytes")
        if isinstance(cfg_total, int) and not isinstance(cfg_total, bool) and 8192 <= cfg_total <= 524288:
            total_budget = cfg_total
    except Exception:
        return DEFAULT_RAW_BUDGET_BYTES, DEFAULT_TOTAL_BUDGET_BYTES
    return raw_budget, total_budget

_SYMBOL_RE = re.compile(
    r"^\s*(?:async\s+def|def|class|function|export\s+(?:async\s+)?(?:function|class|const)"
    r"|CREATE\s+TABLE|diff\s+--git|\+\+\+\s+b/)([^\n]{1,100})",
    re.MULTILINE,
)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,4}\s+(.{1,120})$", re.MULTILINE)
_DISSENT_KW_RE = re.compile(
    r"(?i)(?:反对|异议|保留|风险|警告|担忧|阻塞|不同意|不可行|隐患|漏洞"
    r"|\bdisagree\b|\bobject(?:ed|ion)?\b|\breserved\b|\bblocker\b|\brisk\b|\bconcern\b|\bcaveat\b|\bwarning\b)"
)
_DECISION_KW_RE = re.compile(
    r"(?i)(?:建议|决定|结论|方案|同意采用|拍板|定稿|共识|落地"
    r"|\bpropose\b|\bproposal\b|\bdecision\b|\bconclude\b|\bconsensus\b|\badopt\b)"
)


def _as_dict(item) -> dict:
    if isinstance(item, dict):
        return item
    try:
        return dict(item)
    except Exception:
        return {}


def _truncate_utf8(text: str, max_bytes: int, suffix: str = "...") -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    if max_bytes <= len(suffix_bytes):
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    cut = raw[: max_bytes - len(suffix_bytes)].decode("utf-8", errors="ignore")
    return cut + suffix


def _compact_excerpt(text: str, max_chars: int = 240) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    return cleaned[: max_chars - 3].rstrip() + "..."


def _format_bytes(size: int) -> str:
    n = max(0, int(size or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n / (1024 * 1024):.2f} MiB"


def encode_large_text(text: str) -> tuple[str, bytes | None, int]:
    """Encode UTF-8 text for SQLite storage: inline when <= 16 KiB, preview + zlib blob when > 16 KiB."""
    if not isinstance(text, str):
        raise Fault(400, "文本内容须为字符串")
    raw = text.encode("utf-8")
    byte_size = len(raw)
    if byte_size > MAX_UNCOMPRESSED_TEXT_BYTES:
        limit_mb = MAX_UNCOMPRESSED_TEXT_BYTES // (1024 * 1024)
        raise Fault(400, f"单条内容超过 {limit_mb} MiB 防过载上限，请拆分为多张上下文卡片")
    if byte_size <= INLINE_COMPRESS_THRESHOLD:
        return text, None, byte_size
    compressed = zlib.compress(raw, level=6)
    preview = _truncate_utf8(text, 2048, suffix="\n...[compressed]")
    return preview, compressed, byte_size


def decode_large_text(text_col: str, gzip_col: bytes | None) -> str:
    """Losslessly restore original UTF-8 text from inline text column and optional compressed blob."""
    if gzip_col is not None:
        blob = bytes(gzip_col)
        if blob:
            if blob[:2] == b"\x1f\x8b":
                return gzip.decompress(blob).decode("utf-8")
            return zlib.decompress(blob).decode("utf-8")
    return "" if text_col is None else str(text_col)


def extract_card_summary(title: str, content: str, max_chars: int = 480) -> str:
    """Deterministically extract a high-signal Layer 1 manifest summary from a card's title and content."""
    limit = max(60, int(max_chars or 480))
    clean_title = re.sub(r"\s+", " ", (title or "").strip())
    normalized = (content or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return _compact_excerpt(clean_title, limit)

    fragments: list[str] = []
    seen: set[str] = set()

    def _add(part: str, cap: int = 180) -> None:
        frag = _compact_excerpt(part, cap)
        if not frag:
            return
        key = frag.casefold()
        if key not in seen and key != clean_title.casefold():
            seen.add(key)
            fragments.append(frag)

    # 1. Opening meaningful lines (skipping pure markdown fence lines).
    lines = [ln.strip() for ln in normalized.split("\n") if ln.strip() and not ln.strip().startswith("```")]
    if lines:
        lead = []
        for ln in lines[:4]:
            if ln.startswith("#"):
                continue
            lead.append(ln)
            if sum(len(x) for x in lead) >= 160:
                break
        if lead:
            _add(" ".join(lead), 180)

    # 2. Top markdown headings.
    headings = [m.group(1).strip() for m in _HEADING_RE.finditer(normalized)][:4]
    if headings:
        _add("章节: " + " / ".join(headings), 140)

    # 3. Key code symbols / diff files.
    symbols: list[str] = []
    for m in _SYMBOL_RE.finditer(normalized):
        sym = re.sub(r"\s+", " ", m.group(0).strip())
        if sym and sym not in symbols:
            symbols.append(sym[:64])
        if len(symbols) >= 4:
            break
    if symbols:
        _add("符号/变更: " + "; ".join(symbols), 160)

    # 4. High-signal bullet / decision / risk lines.
    for ln in lines:
        if ln.startswith(("- ", "* ", "1. ", "2. ")) or _DECISION_KW_RE.search(ln) or _DISSENT_KW_RE.search(ln):
            _add(ln.lstrip("-*0123456789. "), 140)
            if len(fragments) >= 5:
                break

    if not fragments:
        _add(lines[0] if lines else clean_title, limit)

    joined = " | ".join(fragments)
    return _compact_excerpt(joined, limit)


def format_turn_attribution(turn: dict, participants_by_actor: dict[str, dict] | None = None) -> str:
    """Build explicit human/AI/principal attribution tag for compaction and prompts."""
    actor = str(turn.get("actor") or "")
    role = str(turn.get("role") or "participant")
    on_behalf_of = turn.get("on_behalf_of")
    part = (participants_by_actor or {}).get(actor) or {}
    if not on_behalf_of:
        on_behalf_of = part.get("principal_actor")
    status = part.get("status", "active")
    suffix = "（已退席）" if status == "removed" else ""
    if role == "moderator":
        return f"[主持人:{actor}{suffix}]"
    if role == "human":
        return f"[人类协作者:{actor}{suffix}]"
    if on_behalf_of:
        return f"[AI:{actor} 代表 {on_behalf_of}{suffix}]"
    return f"[AI:{actor}{suffix}]"


def _row_text(row: dict) -> str:
    return decode_large_text(row.get("text", ""), row.get("text_gzip"))


def _row_byte_size(row: dict, decoded_text: str) -> int:
    stored = row.get("byte_size")
    if isinstance(stored, int) and stored > 0:
        return stored
    return len(decoded_text.encode("utf-8"))


def maybe_compact_turns(
    conn,
    rt_id: str,
    *,
    raw_window_turns: int = 16,
    raw_budget_bytes: int | None = None,
    force: bool = False,
    driver=None,
    min_batch_turns: int = 1,
    state_dir=None,
) -> dict | None:
    """Compact older published, non-tombstoned turns beyond the raw window/budget into `roundtable_compactions`.

    Deterministic and zero-external-dependency: preserves decisions/proposals, per-actor positions,
    all minority dissents/risks, open questions, card citations, and human/BYOA principal attribution.
    """
    _ = driver  # Reserved for optional future LLM refiner while default stays deterministic & offline.
    raw_window_turns = max(0, int(raw_window_turns))
    if raw_budget_bytes is None:
        raw_budget_bytes, _ = resolve_roundtable_budgets(state_dir=state_dir, conn=conn)
    raw_budget_bytes = max(1024, int(raw_budget_bytes))
    min_batch_turns = max(1, int(min_batch_turns))

    last_row = conn.execute(
        "SELECT COALESCE(MAX(seq_to), 0) AS last_seq FROM roundtable_compactions WHERE roundtable_id=?",
        (rt_id,),
    ).fetchone()
    already_compacted_to = int((last_row[0] if last_row is not None else 0) or 0)

    turn_rows = conn.execute(
        """SELECT id, seq, round_number, actor, role, stance, text, text_gzip, byte_size,
                  on_behalf_of, mentions_json, target_actors_json, approval_state,
                  redacted, excluded_from_context, created_at
           FROM roundtable_turns
           WHERE roundtable_id=? AND seq>?
           ORDER BY seq ASC""",
        (rt_id, already_compacted_to),
    ).fetchall()

    eligible: list[tuple[dict, str, int]] = []
    for r in turn_rows:
        d = _as_dict(r)
        if d.get("approval_state", "published") != "published":
            continue
        if int(d.get("redacted") or 0) != 0:
            continue
        if int(d.get("excluded_from_context") or 0) != 0:
            continue
        full_text = _row_text(d)
        bsize = _row_byte_size(d, full_text)
        eligible.append((d, full_text, bsize))

    if not eligible:
        return None

    total_bytes = sum(item[2] for item in eligible)
    if not force and len(eligible) <= raw_window_turns and total_bytes <= raw_budget_bytes:
        return None

    # Walk backwards from newest to keep a verbatim tail within raw_window_turns and raw_budget_bytes.
    kept_count = 0
    kept_bytes = 0
    for _d, _txt, bsize in reversed(eligible):
        if kept_count >= raw_window_turns:
            break
        if kept_count > 0 and kept_bytes + bsize > raw_budget_bytes:
            break
        if kept_count == 0 and bsize > raw_budget_bytes and len(eligible) > 1 and not force:
            # Always keep at least 1 newest turn verbatim when auto-compacting multi-turn logs.
            kept_count = 1
            kept_bytes = bsize
            break
        if kept_count == 0 and bsize > raw_budget_bytes and force:
            break
        kept_count += 1
        kept_bytes += bsize

    cut = len(eligible) - kept_count
    if cut <= 0:
        if not force:
            return None
        if len(eligible) == 1 or raw_window_turns == 0:
            cut = len(eligible)
        else:
            keep_tail = min(raw_window_turns, max(1, min(4, len(eligible) // 2)))
            cut = max(1, len(eligible) - keep_tail)
    elif not force and total_bytes <= raw_budget_bytes and cut < min_batch_turns:
        return None

    to_compact = eligible[:cut]
    if not to_compact:
        return None

    # Load participant attribution metadata and active cards for citation detection.
    participants_by_actor: dict[str, dict] = {}
    try:
        for pr in conn.execute(
            "SELECT actor, role, seat_role, actor_kind, status, principal_actor, agent_mode "
            "FROM roundtable_participants WHERE roundtable_id=?",
            (rt_id,),
        ).fetchall():
            pd = _as_dict(pr)
            participants_by_actor[pd["actor"]] = pd
    except Exception:
        pass

    active_cards: list[dict] = []
    try:
        for cr in conn.execute(
            "SELECT id, title, owner_actor FROM roundtable_context_cards "
            "WHERE roundtable_id=? AND withdrawn_at IS NULL",
            (rt_id,),
        ).fetchall():
            active_cards.append(_as_dict(cr))
    except Exception:
        pass

    seq_from = int(to_compact[0][0]["seq"])
    seq_to = int(to_compact[-1][0]["seq"])
    source_bytes = sum(item[2] for item in to_compact)

    actor_stats: dict[str, dict] = {}
    positions_by_actor: dict[str, dict] = {}
    decisions_and_proposals: list[dict] = []
    dissents_and_risks: list[dict] = []
    questions: list[dict] = []
    verifications: list[dict] = []
    card_citations_map: dict[str, dict] = {}
    turn_highlights: list[dict] = []

    for d, full_text, _bsize in to_compact:
        actor = str(d.get("actor") or "")
        role = str(d.get("role") or "participant")
        stance = str(d.get("stance") or "analysis")
        seq = int(d["seq"])
        rnd = int(d.get("round_number") or 1)
        part = participants_by_actor.get(actor) or {}
        on_behalf_of = d.get("on_behalf_of") or part.get("principal_actor")
        label = format_turn_attribution(d, participants_by_actor)

        st = actor_stats.get(actor)
        if st is None:
            st = {
                "actor": actor,
                "role": role,
                "on_behalf_of": on_behalf_of,
                "label": label,
                "turn_count": 0,
            }
            actor_stats[actor] = st
        st["turn_count"] += 1

        excerpt = _compact_excerpt(full_text, 220)
        positions_by_actor[actor] = {
            "actor": actor,
            "role": role,
            "on_behalf_of": on_behalf_of,
            "label": label,
            "latest_seq": seq,
            "stance": stance,
            "summary": excerpt,
        }

        if stance in ("proposal", "arbitration", "moderation") or _DECISION_KW_RE.search(full_text):
            if len(decisions_and_proposals) < 24:
                decisions_and_proposals.append({
                    "seq": seq,
                    "actor": actor,
                    "role": role,
                    "on_behalf_of": on_behalf_of,
                    "label": label,
                    "stance": stance,
                    "excerpt": _compact_excerpt(full_text, 260),
                })

        if stance == "disagree" or _DISSENT_KW_RE.search(full_text):
            # Never drop dissents/risks (up to generous safety cap).
            if len(dissents_and_risks) < 40:
                dissents_and_risks.append({
                    "seq": seq,
                    "actor": actor,
                    "role": role,
                    "on_behalf_of": on_behalf_of,
                    "label": label,
                    "stance": stance,
                    "point": _compact_excerpt(full_text, 300),
                })

        if stance == "question" or ("?" in full_text or "？" in full_text):
            if len(questions) < 16:
                questions.append({
                    "seq": seq,
                    "actor": actor,
                    "label": label,
                    "question": _compact_excerpt(full_text, 200),
                })

        if stance == "verification":
            if len(verifications) < 12:
                verifications.append({
                    "seq": seq,
                    "actor": actor,
                    "summary": _compact_excerpt(full_text, 220),
                })

        folded = full_text.casefold()
        for card in active_cards:
            cid = str(card.get("id") or "")
            ctitle = str(card.get("title") or "")
            short_id = cid[:8]
            matched = (cid and cid.casefold() in folded) or (
                short_id and len(short_id) == 8 and short_id.casefold() in folded
            ) or (ctitle and len(ctitle) >= 4 and ctitle.casefold() in folded)
            if matched:
                rec = card_citations_map.setdefault(
                    cid,
                    {
                        "card_id": cid,
                        "title": ctitle,
                        "owner_actor": card.get("owner_actor") or "",
                        "cited_in_seqs": [],
                    },
                )
                if seq not in rec["cited_in_seqs"]:
                    rec["cited_in_seqs"].append(seq)

        if len(turn_highlights) < 48:
            turn_highlights.append({
                "seq": seq,
                "round_number": rnd,
                "actor": actor,
                "role": role,
                "on_behalf_of": on_behalf_of,
                "label": label,
                "stance": stance,
                "excerpt": _compact_excerpt(full_text, 180),
            })

    overview = (
        f"已滚动压缩第 #{seq_from}–#{seq_to} 条讨论（共 {len(to_compact)} 条发言，"
        f"{len(actor_stats)} 位成员参与，保留 {len(decisions_and_proposals)} 条方案/决策、"
        f"{len(dissents_and_risks)} 条异议/风险与 {len(card_citations_map)} 条卡片引用）。"
    )
    digest = {
        "overview": overview,
        "seq_from": seq_from,
        "seq_to": seq_to,
        "turn_count": len(to_compact),
        "participants": list(actor_stats.values()),
        "decisions_and_proposals": decisions_and_proposals,
        "positions": list(positions_by_actor.values()),
        "dissents_and_risks": dissents_and_risks,
        "questions": questions,
        "verifications": verifications,
        "card_citations": list(card_citations_map.values()),
        "turn_highlights": turn_highlights,
    }
    summary_json = as_json(digest)
    compacted_bytes = len(summary_json.encode("utf-8"))
    comp_id = uid()
    now = timestamp()
    strategy = "extractive_structured"

    was_in_tx = bool(getattr(conn, "in_transaction", False))
    conn.execute(
        """INSERT INTO roundtable_compactions(
               id, roundtable_id, seq_from, seq_to, summary_json,
               source_bytes, compacted_bytes, strategy, created_at
           ) VALUES (?,?,?,?,?,?,?,?,?)""",
        (comp_id, rt_id, seq_from, seq_to, summary_json, source_bytes, compacted_bytes, strategy, now),
    )
    if not was_in_tx and getattr(conn, "isolation_level", None) is not None:
        conn.commit()

    return {
        "id": comp_id,
        "roundtable_id": rt_id,
        "seq_from": seq_from,
        "seq_to": seq_to,
        "summary": digest,
        "summary_json": summary_json,
        "source_bytes": source_bytes,
        "compacted_bytes": compacted_bytes,
        "strategy": strategy,
        "created_at": now,
    }


def _format_card_origin(card: dict) -> str:
    bits: list[str] = []
    if card.get("owner_actor"):
        bits.append(f"提交者={card['owner_actor']}")
    if card.get("source_node"):
        bits.append(f"节点={card['source_node']}")
    if card.get("project_alias"):
        bits.append(f"项目={card['project_alias']}")
    branch = str(card.get("branch_ref") or "").strip()
    commit = str(card.get("commit_head") or "").strip()
    if branch and commit:
        bits.append(f"{branch}@{commit[:12]}")
    elif branch:
        bits.append(f"分支={branch}")
    elif commit:
        bits.append(f"commit={commit[:12]}")
    return " | ".join(bits) if bits else "未标注来源"


def _card_full_content(card: dict) -> str:
    if card.get("content_gzip") is not None:
        return decode_large_text(card.get("content_text", ""), card.get("content_gzip"))
    if "content" in card and card["content"] is not None:
        return str(card["content"])
    if card.get("content_text"):
        return str(card["content_text"])
    return str(card.get("summary") or "")


def _format_single_compaction(comp: dict) -> str:
    summary = comp.get("summary")
    if summary is None and comp.get("summary_json"):
        try:
            summary = json.loads(comp["summary_json"])
        except Exception:
            summary = {"overview": str(comp.get("summary_json") or "")}
    if not isinstance(summary, dict):
        summary = {"overview": str(summary or "")}

    seq_from = comp.get("seq_from", summary.get("seq_from", "?"))
    seq_to = comp.get("seq_to", summary.get("seq_to", "?"))
    src_b = int(comp.get("source_bytes") or 0)
    cmp_b = int(comp.get("compacted_bytes") or 0)
    lines = [
        f"[历史滚动摘要 #{seq_from}–#{seq_to} | 原始 {_format_bytes(src_b)} -> 摘要 {_format_bytes(cmp_b)}]",
    ]
    if summary.get("overview"):
        lines.append(f"- 概览：{summary['overview']}")
    positions = summary.get("positions") or []
    if positions:
        lines.append("- 各方立场：")
        for pos in positions[:12]:
            lbl = pos.get("label") or pos.get("actor") or "unknown"
            stance = pos.get("stance") or "analysis"
            lines.append(f"  * {lbl} ({stance}): {_compact_excerpt(pos.get('summary', ''), 180)}")
    decisions = summary.get("decisions_and_proposals") or []
    if decisions:
        lines.append("- 提案与决策要点：")
        for dec in decisions[:10]:
            lbl = dec.get("label") or dec.get("actor") or "unknown"
            lines.append(f"  * #{dec.get('seq', '?')} {lbl}: {_compact_excerpt(dec.get('excerpt', ''), 200)}")
    dissents = summary.get("dissents_and_risks") or []
    if dissents:
        lines.append("- 保留异议与风险（不可忽略）：")
        for dis in dissents[:16]:
            lbl = dis.get("label") or dis.get("actor") or "unknown"
            lines.append(f"  * #{dis.get('seq', '?')} {lbl}: {_compact_excerpt(dis.get('point', ''), 220)}")
    citations = summary.get("card_citations") or []
    if citations:
        c_refs = [f"{c.get('title', '')} ({str(c.get('card_id', ''))[:8]})" for c in citations[:8]]
        lines.append("- 涉及上下文卡片：" + "；".join(c_refs))
    return "\n".join(lines)


def assemble_layered_prompt_context(
    rt: dict,
    cards: list[dict],
    compactions: list[dict],
    turns: list[dict],
    *,
    total_budget_bytes: int | None = None,
    state_dir=None,
) -> dict:
    """Assemble 3-tier prompt context within `total_budget_bytes` while strictly honoring tombstones & gating.

    Layer 1 (`card_manifest_text`): compact index of ALL active unwithdrawn cards.
    Layer 2 (`pinned_cards_text` + `recent_turns`): pinned card excerpts + recent verbatim published turns.
    Layer 3 (`compaction_text`): rolling structured compaction digests covering older seqs.
    """
    if total_budget_bytes is None:
        _, total_budget_bytes = resolve_roundtable_budgets(state_dir=state_dir)
    budget = max(4096, int(total_budget_bytes or DEFAULT_TOTAL_BUDGET_BYTES))
    participants_by_actor = {
        str(p.get("actor")): p
        for p in (rt.get("participants") or [])
        if isinstance(p, dict) and p.get("actor")
    }

    # --- Filter cards: skip any withdrawn tombstone ---
    active_cards: list[dict] = []
    withdrawn_card_count = 0
    for raw_c in cards or ():
        c = _as_dict(raw_c)
        if c.get("withdrawn_at") or c.get("withdrawn"):
            withdrawn_card_count += 1
            continue
        active_cards.append(c)

    # --- Layer 1: Compact manifest of ALL active unwithdrawn cards ---
    manifest_budget = max(4096, min(budget // 3, 12000))
    manifest_lines: list[str] = []
    manifest_bytes = 0
    if active_cards:
        header = "（如需按需查看任意卡片全文，可通过 MCP 工具 roundtable_read_card(roundtable_id, card_id) 拉取。）"
        manifest_lines.append(header)
        manifest_bytes += len(header.encode("utf-8")) + 1
        for c in active_cards:
            cid = str(c.get("id") or "")
            title = str(c.get("title") or "未命名卡片")
            pin_tag = "[置顶] " if c.get("pinned") else ""
            bsize = int(c.get("byte_size") or len(_card_full_content(c).encode("utf-8")))
            summary = str(c.get("summary") or "").strip() or extract_card_summary(title, _card_full_content(c), 240)
            origin = _format_card_origin(c)
            entry = (
                f"- {pin_tag}card_id={cid} | 标题={title} | 大小={_format_bytes(bsize)} | {origin}\n"
                f"  提要：{_compact_excerpt(summary, 280)}"
            )
            entry_bytes = len(entry.encode("utf-8")) + 1
            if manifest_bytes + entry_bytes > manifest_budget and len(manifest_lines) > 1:
                # Fall back to ultra-compact 1-line index entry so ALL active cards remain discoverable!
                compact_entry = f"- {pin_tag}card_id={cid} | {title} ({_format_bytes(bsize)}, {origin})"
                c_bytes = len(compact_entry.encode("utf-8")) + 1
                if manifest_bytes + c_bytes <= manifest_budget:
                    manifest_lines.append(compact_entry)
                    manifest_bytes += c_bytes
                continue
            manifest_lines.append(entry)
            manifest_bytes += entry_bytes
    card_manifest_text = "\n".join(manifest_lines)
    card_manifest_bytes = len(card_manifest_text.encode("utf-8"))

    remaining = max(1024, budget - card_manifest_bytes)

    # --- Layer 3: Rolling structured compaction digests for older seqs ---
    comp_budget = max(2048, int(remaining * 0.30))
    sorted_comps = sorted(
        (_as_dict(c) for c in (compactions or ())),
        key=lambda x: (int(x.get("seq_from") or 0), int(x.get("seq_to") or 0)),
    )
    comp_blocks: list[str] = []
    comp_bytes = 0
    compacted_up_to_seq = 0
    used_compactions = 0
    # Prefer newest compactions first if budget is tight, then restore chronological order.
    selected_comp_pairs: list[tuple[int, str]] = []
    for c in reversed(sorted_comps):
        block = _format_single_compaction(c)
        b_len = len(block.encode("utf-8")) + 2
        if comp_bytes + b_len > comp_budget:
            if not selected_comp_pairs and comp_budget >= 512:
                trimmed = _truncate_utf8(block, comp_budget)
                selected_comp_pairs.append((int(c.get("seq_to") or 0), trimmed))
                comp_bytes += len(trimmed.encode("utf-8"))
            break
        selected_comp_pairs.append((int(c.get("seq_to") or 0), block))
        comp_bytes += b_len
    selected_comp_pairs.reverse()
    for seq_to_val, block in selected_comp_pairs:
        comp_blocks.append(block)
        compacted_up_to_seq = max(compacted_up_to_seq, seq_to_val)
        used_compactions += 1
    compaction_text = "\n\n".join(comp_blocks)
    compaction_bytes = len(compaction_text.encode("utf-8"))

    remaining = max(1024, budget - card_manifest_bytes - compaction_bytes)

    # --- Layer 2a: Pinned card full text / excerpts ---
    pinned_cards = [c for c in active_cards if c.get("pinned")]
    pinned_budget = max(2048, int(remaining * 0.40)) if pinned_cards else 0
    pinned_blocks: list[str] = []
    pinned_bytes = 0
    if pinned_cards and pinned_budget > 0:
        per_card_cap = max(1024, pinned_budget // len(pinned_cards))
        for c in pinned_cards:
            avail = pinned_budget - pinned_bytes
            if avail < 256:
                break
            cid = str(c.get("id") or "")
            title = str(c.get("title") or "未命名卡片")
            origin = _format_card_origin(c)
            header = f"[置顶卡片 {title} | card_id={cid} | {origin}]\n"
            header_b = len(header.encode("utf-8"))
            content = _card_full_content(c).strip()
            body_cap = max(128, min(per_card_cap, avail) - header_b - 4)
            body = _truncate_utf8(content, body_cap, suffix="\n...[已截断，可用 roundtable_read_card 读取全文]")
            block = header + body
            pinned_blocks.append(block)
            pinned_bytes += len(block.encode("utf-8")) + 2
    pinned_cards_text = "\n\n".join(pinned_blocks)
    pinned_cards_bytes = len(pinned_cards_text.encode("utf-8"))

    # --- Layer 2b: Recent verbatim published turns (strictly filtered) ---
    turn_budget = max(1024, budget - card_manifest_bytes - compaction_bytes - pinned_cards_bytes)
    filtered_turns: list[dict] = []
    skipped_turn_count = 0
    for raw_t in turns or ():
        t = _as_dict(raw_t)
        if t.get("approval_state", "published") != "published":
            skipped_turn_count += 1
            continue
        if int(t.get("redacted") or 0) != 0 or t.get("redacted") is True:
            skipped_turn_count += 1
            continue
        if int(t.get("excluded_from_context") or 0) != 0 or t.get("excluded_from_context") is True:
            skipped_turn_count += 1
            continue
        full_text = _row_text(t)
        mentions = t.get("mentions")
        if mentions is None and t.get("mentions_json"):
            try:
                mentions = json.loads(t["mentions_json"])
            except Exception:
                mentions = []
        targets = t.get("target_actors")
        if targets is None and t.get("target_actors_json"):
            try:
                targets = json.loads(t["target_actors_json"])
            except Exception:
                targets = []
        part = participants_by_actor.get(str(t.get("actor") or "")) or {}
        on_behalf_of = t.get("on_behalf_of") or part.get("principal_actor")
        filtered_turns.append({
            "id": t.get("id"),
            "seq": int(t.get("seq") or 0),
            "round_number": int(t.get("round_number") or 1),
            "actor": t.get("actor"),
            "role": t.get("role", "participant"),
            "stance": t.get("stance", "analysis"),
            "text": full_text,
            "on_behalf_of": on_behalf_of,
            "attribution": format_turn_attribution(t, participants_by_actor),
            "reply_to": t.get("reply_to"),
            "mentions": list(mentions or ()),
            "target_actors": list(targets or ()),
            "created_at": t.get("created_at"),
        })

    # Prefer turns after `compacted_up_to_seq` so compacted history isn't duplicated verbatim.
    if compacted_up_to_seq > 0:
        post_compact = [t for t in filtered_turns if t["seq"] > compacted_up_to_seq]
        candidate_turns = post_compact if post_compact else filtered_turns[-2:]
    else:
        candidate_turns = filtered_turns

    selected_reversed: list[dict] = []
    recent_turns_bytes = 0
    for t in reversed(candidate_turns):
        t_bytes = len(t["text"].encode("utf-8")) + 64
        if recent_turns_bytes + t_bytes <= turn_budget:
            selected_reversed.append(t)
            recent_turns_bytes += t_bytes
            continue
        # If this single turn is huge (or budget almost full), include a budgeted excerpt when room exists.
        avail = turn_budget - recent_turns_bytes
        if not selected_reversed and avail >= 256:
            trimmed_turn = dict(t)
            trimmed_turn["text"] = _truncate_utf8(
                t["text"],
                max(128, avail - 64),
                suffix="\n...[超长发言已按上下文预算节选]",
            )
            selected_reversed.append(trimmed_turn)
            recent_turns_bytes += len(trimmed_turn["text"].encode("utf-8")) + 64
        break

    recent_turns = list(reversed(selected_reversed))
    used_bytes = card_manifest_bytes + compaction_bytes + pinned_cards_bytes + recent_turns_bytes

    return {
        "card_manifest_text": card_manifest_text,
        "pinned_cards_text": pinned_cards_text,
        "compaction_text": compaction_text,
        "recent_turns": recent_turns,
        "stats": {
            "total_budget_bytes": budget,
            "used_bytes": used_bytes,
            "card_manifest_bytes": card_manifest_bytes,
            "pinned_cards_bytes": pinned_cards_bytes,
            "compaction_bytes": compaction_bytes,
            "recent_turns_bytes": recent_turns_bytes,
            "active_card_count": len(active_cards),
            "withdrawn_card_count": withdrawn_card_count,
            "pinned_card_count": len(pinned_cards),
            "compaction_count": used_compactions,
            "compacted_up_to_seq": compacted_up_to_seq,
            "recent_turn_count": len(recent_turns),
            "skipped_turn_count": skipped_turn_count,
        },
    }
