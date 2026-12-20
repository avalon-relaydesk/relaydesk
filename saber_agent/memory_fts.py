"""CJK bigram/trigram FTS5 tokenization, BM25 x Ebbinghaus decay scoring, context compaction, and supersede lineage.

STRICT RULE: ZERO ``google.adk`` / ``google.genai`` imports and ZERO OS-only top-level imports.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import itertools
import math
import re
import sqlite3
from typing import Any
import unicodedata

COMPACTION_EXEMPT_CATEGORIES: frozenset[str] = frozenset({"preference", "ruling", "charter"})

MEMORY_TIERS: tuple[str, ...] = ("working", "episodic", "semantic")
VALID_MEMORY_TIERS: frozenset[str] = frozenset(MEMORY_TIERS)

CATEGORY_DEFAULT_TIER: dict[str, str] = {
    "preference": "semantic",
    "ruling": "semantic",
    "project": "semantic",
    "charter": "semantic",
    "experience": "episodic",
    "session": "episodic",
    "working": "working",
}

CATEGORY_DEFAULT_IMPORTANCE: dict[str, float] = {
    "charter": 0.95,
    "ruling": 0.90,
    "preference": 0.85,
    "project": 0.75,
    "experience": 0.55,
    "session": 0.35,
    "working": 0.60,
}

TIER_HALF_LIFE_HOURS: dict[str, float] = {
    "working": 24.0,
    "episodic": 168.0,
    "semantic": 2160.0,
}

TIER_DECAY_FLOOR: dict[str, float] = {
    "working": 0.05,
    "episodic": 0.10,
    "semantic": 0.45,
}

_BIDI_AND_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]"
)
_SPOOFED_HEADER_LINE_RE = re.compile(r"^(\s*)\[([^\n\]]*)\]", re.MULTILINE)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

_CJK_STOPWORDS: frozenset[str] = frozenset(
    {
        "一下", "一个", "一些", "一种", "一切", "我们", "你们", "他们", "她们", "它们",
        "可以", "可能", "需要", "应该", "必须", "进行", "关于", "以及", "或者", "如果",
        "因为", "所以", "但是", "而且", "就是", "已经", "目前", "当前", "现在", "这个",
        "那个", "这些", "那些", "什么", "怎么", "如何", "请问", "请帮", "帮我", "帮忙",
        "这里", "那里", "里面", "其中", "时候", "相关", "问题", "情况", "内容", "部分",
        "方面", "处理", "操作", "方式", "通过", "使用", "然后", "接着", "同时", "并且",
        "还是", "不要", "没有", "不是", "是的", "好的", "谢谢", "了解", "知道", "查看",
        "检查", "之前", "之后", "以后", "以前", "我想", "我要", "请你", "帮看", "看看",
        "总结", "完成", "统筹", "指令", "执行", "汇报",
    }
)

_CJK_PARTICLES: frozenset[str] = frozenset(
    "的了和与在是有对为中上下这那也都就把被给让从到或及并而但却之其于请帮我你他她它们吗呢吧啊呀么"
)

_HIGH_IMPORTANCE_MSG_RE = re.compile(
    r"(裁决|仲裁|偏好|红线|决定|结论|约束|必须|禁止|任务|task_|th_|rt_|error|failed|awaiting_human_gate|supersede|契约|方案|架构)",
    re.IGNORECASE,
)
_LOW_IMPORTANCE_MSG_RE = re.compile(
    r"^(?:你好|您好|好的|收到|谢谢|ok|hi|hello|在吗|明白)[！!。.\s]*$",
    re.IGNORECASE,
)


def infer_memory_tier(category: str, explicit_tier: str | None = None) -> str:
    """Resolve cognitive memory tier (working / episodic / semantic) with category fallback."""
    if explicit_tier:
        clean = str(explicit_tier).strip().lower()
        if clean in VALID_MEMORY_TIERS:
            return clean
    cat = str(category or "experience").strip().lower()
    return CATEGORY_DEFAULT_TIER.get(cat, "episodic")


def default_importance_for_category(category: str) -> float:
    cat = str(category or "experience").strip().lower()
    return float(CATEGORY_DEFAULT_IMPORTANCE.get(cat, 0.55))


def compute_content_hash(content: str, category: str = "") -> str:
    """Compute a normalized deterministic 16-hex content fingerprint for deduplication."""
    norm_text = " ".join(unicodedata.normalize("NFC", str(content or "")).strip().lower().split())
    norm_cat = str(category or "").strip().lower()
    return hashlib.sha256(f"{norm_cat}|{norm_text}".encode("utf-8")).hexdigest()[:16]


def _parse_utc_timestamp(ts: str | None) -> datetime | None:
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def compute_ebbinghaus_decay(
    age_hours: float,
    *,
    memory_tier: str = "episodic",
    access_count: int = 0,
    pinned: bool = False,
) -> float:
    """Ebbinghaus forgetting curve reinforced by access frequency and tier half-life."""
    tier = memory_tier if memory_tier in VALID_MEMORY_TIERS else "episodic"
    half_life = float(TIER_HALF_LIFE_HOURS.get(tier, 168.0))
    floor = float(TIER_DECAY_FLOOR.get(tier, 0.10))
    if pinned:
        floor = max(floor, 0.90)
    reinforced_hl = half_life * (1.0 + 0.45 * math.log1p(max(0, int(access_count))))
    elapsed = max(0.0, float(age_hours))
    raw_decay = math.exp(-(math.log(2.0) / max(1.0, reinforced_hl)) * elapsed)
    return max(floor, min(1.0, raw_decay))


def compute_hybrid_memory_score(
    *,
    bm25_raw: float | None,
    text_score: float,
    importance: float,
    memory_tier: str = "episodic",
    access_count: int = 0,
    age_hours: float = 0.0,
    pinned: bool = False,
    superseded: bool = False,
) -> float:
    """Compute BM25 x Ebbinghaus access-reinforced decay x importance weight hybrid score."""
    bm25_signal = 0.0
    if bm25_raw is not None:
        bm25_signal = min(8.0, max(0.0, -float(bm25_raw)))
    rel_score = max(0.0, float(text_score)) + (1.6 * bm25_signal)
    if rel_score <= 0.0:
        return 0.0
    decay = compute_ebbinghaus_decay(
        age_hours,
        memory_tier=memory_tier,
        access_count=access_count,
        pinned=pinned,
    )
    eff_importance = min(1.0, max(0.0, float(importance)) + (0.20 if pinned else 0.0))
    importance_weight = 0.60 + (0.80 * eff_importance)
    tier_bonus = 1.08 if memory_tier == "semantic" else 1.0
    score = rel_score * decay * importance_weight * tier_bonus
    if superseded:
        score *= 0.15
    return score


def is_latin(ch: str) -> bool:
    if ch.isascii():
        return ch.isalnum() or ch == "_"
    return unicodedata.name(ch, "").startswith("LATIN")


def is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def estimate_bilingual_tokens(text: str) -> int:
    """Accurate zero-dependency bilingual token estimator (CJK ~1.5 tok/char, ASCII ~0.28 tok/char)."""
    raw = str(text or "")
    if not raw:
        return 0
    cjk_count = sum(1 for ch in raw if is_cjk(ch))
    other_count = len(raw) - cjk_count
    est = int(math.ceil(cjk_count * 1.5 + other_count * 0.28))
    return max(1, est)


def score_message_importance(role: str, content: str) -> float:
    """Heuristic importance score in [0.1, 1.0] for importance-aware sliding window compaction."""
    text = str(content or "").strip()
    if not text:
        return 0.1
    if _LOW_IMPORTANCE_MSG_RE.fullmatch(text):
        return 0.15
    score = 0.45 if role == "user" else 0.40
    matches = _HIGH_IMPORTANCE_MSG_RE.findall(text)
    if matches:
        score += min(0.45, 0.15 * len(matches))
    if len(text) >= 120:
        score += 0.08
    if "```" in text or "`" in text:
        score += 0.07
    return min(1.0, max(0.1, score))


class ContextWindowManager:
    """Framework-agnostic session context budget manager with importance-aware sliding compaction."""

    def __init__(
        self,
        *,
        max_turns: int = 10,
        max_history_tokens: int = 6000,
        max_total_chars: int = 12_000,
        verbatim_tail_turns: int = 2,
    ) -> None:
        self.max_turns = max(0, int(max_turns))
        self.max_history_tokens = max(256, int(max_history_tokens))
        self.max_total_chars = max(256, int(max_total_chars))
        self.verbatim_tail_turns = max(1, int(verbatim_tail_turns))

    @staticmethod
    def _estimate_msgs_tokens(msgs: Sequence[dict[str, str]]) -> int:
        return sum(estimate_bilingual_tokens(m.get("content", "")) + 4 for m in msgs)

    def compact_messages(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        system_tokens: int = 0,
        prompt_tokens: int = 0,
    ) -> tuple[list[dict[str, str]], dict[str, Any]]:
        """Bound history to ``max_turns`` and importance-compact older window turns when over budget."""
        normalized: list[dict[str, str]] = []
        for item in messages or ():
            if not isinstance(item, Mapping):
                continue
            role = str(item.get("role") or "").strip().lower()
            text = str(item.get("content") or "").strip()
            if role in {"user", "assistant"} and text:
                normalized.append({"role": role, "content": text})

        if self.max_turns == 0 or not normalized:
            return [], {
                "original_count": len(normalized),
                "kept_count": 0,
                "compacted_count": 0,
                "compacted": False,
                "estimated_tokens": 0,
                "summary_chars": 0,
            }

        window = normalized[-(self.max_turns * 2) :]
        token_budget = max(
            160,
            self.max_history_tokens - max(0, int(system_tokens // 4)) - max(0, int(prompt_tokens // 2)),
        )
        char_budget = self.max_total_chars

        total_tokens = self._estimate_msgs_tokens(window)
        total_chars = sum(len(m["content"]) for m in window)
        if total_tokens <= token_budget and total_chars <= char_budget:
            return window, {
                "original_count": len(normalized),
                "kept_count": len(window),
                "compacted_count": 0,
                "compacted": False,
                "estimated_tokens": total_tokens,
                "summary_chars": 0,
            }

        tail_cap = min(len(window), self.verbatim_tail_turns * 2)
        if len(window) <= 2:
            tail_cap = len(window)
        tail_start = max(0, len(window) - tail_cap)
        older = window[:tail_start]
        tail = list(window[tail_start:])

        tail_token_limit = int(token_budget * 0.72) if older else token_budget
        tail_char_limit = int(char_budget * 0.72) if older else char_budget
        kept_tail_rev: list[dict[str, str]] = []
        tail_toks = 0
        tail_chars = 0
        for msg in reversed(tail):
            t_cost = estimate_bilingual_tokens(msg["content"]) + 4
            c_cost = len(msg["content"])
            if (tail_toks + t_cost > tail_token_limit or tail_chars + c_cost > tail_char_limit) and kept_tail_rev:
                older.append(msg)
                continue
            if not kept_tail_rev and (c_cost > char_budget or t_cost > token_budget):
                clipped = msg["content"][-min(char_budget, max(128, int(token_budget * 1.2))) :]
                kept_tail_rev.append({"role": msg["role"], "content": clipped})
                tail_toks += estimate_bilingual_tokens(clipped) + 4
                tail_chars += len(clipped)
            else:
                kept_tail_rev.append(msg)
                tail_toks += t_cost
                tail_chars += c_cost
        kept_tail_rev.reverse()

        if not older:
            return kept_tail_rev, {
                "original_count": len(normalized),
                "kept_count": len(kept_tail_rev),
                "compacted_count": 0,
                "compacted": False,
                "estimated_tokens": tail_toks,
                "summary_chars": 0,
            }

        scored_older = [
            (score_message_importance(m["role"], m["content"]), idx, m)
            for idx, m in enumerate(older)
        ]
        scored_older.sort(key=lambda tup: (tup[0], tup[1]), reverse=True)

        rem_tokens = max(64, token_budget - tail_toks - 12)
        rem_chars = max(120, char_budget - tail_chars - 32)
        header = f"[上下文滑动摘要（已压缩 {len(older)} 条较早对话，按重要度保留要点）]"
        picked: list[tuple[int, str]] = []
        used_chars = len(header) + 1
        used_tokens = estimate_bilingual_tokens(header) + 4

        for imp, orig_idx, msg in scored_older:
            role_tag = "机主" if msg["role"] == "user" else "Saber"
            snippet = " ".join(msg["content"].splitlines()).strip()
            if len(snippet) > 140:
                snippet = snippet[:137].rstrip() + "..."
            bullet = f"- ({role_tag}/重要度{imp:.2f}) {snippet}"
            b_toks = estimate_bilingual_tokens(bullet) + 2
            if used_chars + len(bullet) + 1 > rem_chars or used_tokens + b_toks > rem_tokens:
                if not picked:
                    short_len = max(32, min(rem_chars - len(header) - 16, 96))
                    bullet = f"- ({role_tag}) {snippet[:short_len]}"
                    picked.append((orig_idx, bullet))
                break
            picked.append((orig_idx, bullet))
            used_chars += len(bullet) + 1
            used_tokens += b_toks

        picked.sort(key=lambda pair: pair[0])
        summary_text = "\n".join([header, *[line for _, line in picked]])
        summary_msg = {"role": "assistant", "content": summary_text}
        result = [summary_msg, *kept_tail_rev]
        return result, {
            "original_count": len(normalized),
            "kept_count": len(result),
            "compacted_count": len(older),
            "compacted": True,
            "estimated_tokens": self._estimate_msgs_tokens(result),
            "summary_chars": len(summary_text),
        }


def sanitize_core_memory_for_prompt(text: str, *, neutralize_headers: bool = True) -> str:
    """Escape XML boundary tags, bidi/zero-width chars, and spoofed block headers."""
    cleaned = _BIDI_AND_CONTROL_RE.sub("", str(text or ""))
    cleaned = cleaned.replace("<", "&lt;").replace(">", "&gt;")
    if neutralize_headers:
        cleaned = _SPOOFED_HEADER_LINE_RE.sub(r"\1［\2］", cleaned)
    return cleaned


def _split_latin_identifier(raw: str) -> list[str]:
    """Emit original identifier plus camelCase/snake_case/kebab-case sub-tokens."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return []
    out: list[str] = [cleaned.lower()]
    expanded = _CAMEL_BOUNDARY_RE.sub(" ", cleaned)
    parts = [p.lower() for p in re.split(r"[^a-zA-Z0-9]+", expanded) if p]
    if len(parts) > 1:
        for p in parts:
            if len(p) >= 2 and p != out[0]:
                out.append(p)
    return out


def extract_tokens_with_tf(text: str, *, max_tf_per_token: int = 4) -> list[str]:
    """Extract TF-preserving Latin roots and stopword-filtered CJK bigrams+trigrams for FTS5 BM25."""
    normalized = unicodedata.normalize("NFC", str(text or "")).strip()
    if not normalized:
        return []
    cap = max(1, int(max_tf_per_token))
    counts: dict[str, int] = {}
    ordered: list[str] = []

    def _emit(tok: str) -> None:
        if not tok:
            return
        cur = counts.get(tok, 0)
        if cur >= cap:
            return
        counts[tok] = cur + 1
        ordered.append(tok)

    for word in re.findall(r"\w+", normalized):
        if word.isascii():
            for sub in _split_latin_identifier(word):
                _emit(sub)
            continue
        for is_lat, group in itertools.groupby(word, is_latin):
            raw_run = "".join(group)
            run = raw_run.lower()
            if not run:
                continue
            if is_lat:
                for sub in _split_latin_identifier(raw_run):
                    _emit(sub)
                continue
            cjk_chars = [c for c in run if is_cjk(c)]
            n = len(cjk_chars)
            if n == 1:
                if cjk_chars[0] not in _CJK_PARTICLES:
                    _emit(cjk_chars[0])
            elif n >= 2:
                emitted_any = False
                for i in range(n - 1):
                    bg = cjk_chars[i] + cjk_chars[i + 1]
                    if bg not in _CJK_STOPWORDS:
                        _emit(bg)
                        emitted_any = True
                if n >= 3:
                    for i in range(n - 2):
                        tg = cjk_chars[i] + cjk_chars[i + 1] + cjk_chars[i + 2]
                        _emit(tg)
                        emitted_any = True
                if not emitted_any:
                    for i in range(n - 1):
                        _emit(cjk_chars[i] + cjk_chars[i + 1])
    return ordered


def extract_tokens(text: str) -> set[str]:
    """Extract Latin words, CJK bigrams + trigrams, and short script runs for bilingual retrieval."""
    normalized = unicodedata.normalize("NFC", str(text or "")).strip()
    if not normalized:
        return set()
    tokens: set[str] = set()
    for word in re.findall(r"\w+", normalized):
        if word.isascii():
            tokens.update(_split_latin_identifier(word))
            continue
        for is_lat, group in itertools.groupby(word, is_latin):
            raw_run = "".join(group)
            run = raw_run.lower()
            if not run:
                continue
            if is_lat:
                tokens.update(_split_latin_identifier(raw_run))
                continue
            cjk_chars = [c for c in run if is_cjk(c)]
            n = len(cjk_chars)
            if n == 1:
                tokens.add(cjk_chars[0])
            elif n >= 2:
                if n <= 6:
                    tokens.add("".join(cjk_chars))
                for i in range(n - 1):
                    tokens.add(cjk_chars[i] + cjk_chars[i + 1])
                if n >= 3:
                    for i in range(n - 2):
                        tokens.add(cjk_chars[i] + cjk_chars[i + 1] + cjk_chars[i + 2])
    return tokens


def _extract_ordered_query_tiers(
    query: str,
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    """Split a bilingual query into ordered tiers prioritizing content-span core bigrams & trigrams."""
    normalized = unicodedata.normalize("NFC", str(query or "")).strip()
    if not normalized:
        return [], [], [], [], []
    latin_terms: list[str] = []
    aligned_bigrams: list[str] = []
    core_trigrams: list[str] = []
    overlap_and_secondary: list[str] = []
    stop_terms: list[str] = []
    seen: set[str] = set()

    def _add(bucket: list[str], tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            bucket.append(tok)

    for word in re.findall(r"\w+", normalized):
        if word.isascii():
            _add(latin_terms, word.lower())
            continue
        for is_lat, group in itertools.groupby(word, is_latin):
            run = "".join(group).lower()
            if not run:
                continue
            if is_lat:
                _add(latin_terms, run)
                continue
            spans: list[list[str]] = []
            cur: list[str] = []
            for ch in run:
                if not is_cjk(ch):
                    continue
                if ch in _CJK_PARTICLES:
                    if cur:
                        spans.append(cur)
                        cur = []
                else:
                    cur.append(ch)
            if cur:
                spans.append(cur)

            if not spans:
                cjk_all = [c for c in run if is_cjk(c)]
                if len(cjk_all) == 1:
                    _add(stop_terms, cjk_all[0])
                elif len(cjk_all) >= 2:
                    for i in range(len(cjk_all) - 1):
                        _add(stop_terms, cjk_all[i] + cjk_all[i + 1])
                continue

            for span in spans:
                n = len(span)
                if n == 1:
                    _add(overlap_and_secondary, span[0])
                    continue
                start = 0
                end = n
                while end - start >= 2 and (span[start] + span[start + 1]) in _CJK_STOPWORDS:
                    _add(stop_terms, span[start] + span[start + 1])
                    start += 2
                while end - start >= 2 and (span[end - 2] + span[end - 1]) in _CJK_STOPWORDS:
                    _add(stop_terms, span[end - 2] + span[end - 1])
                    end -= 2
                trimmed = span[start:end]
                m = len(trimmed)
                if m == 1:
                    _add(overlap_and_secondary, trimmed[0])
                    continue
                if m >= 2:
                    for i in range(0, m - 1, 2):
                        bg = trimmed[i] + trimmed[i + 1]
                        if bg in _CJK_STOPWORDS:
                            _add(stop_terms, bg)
                        else:
                            _add(aligned_bigrams, bg)
                    if m % 2 == 1:
                        tail_bg = trimmed[-2] + trimmed[-1]
                        if tail_bg in _CJK_STOPWORDS:
                            _add(stop_terms, tail_bg)
                        else:
                            _add(aligned_bigrams, tail_bg)
                    for i in range(1, m - 1, 2):
                        bg = trimmed[i] + trimmed[i + 1]
                        if bg in _CJK_STOPWORDS:
                            _add(stop_terms, bg)
                        else:
                            _add(overlap_and_secondary, bg)
                    if m >= 3:
                        for i in range(m - 2):
                            tg = trimmed[i] + trimmed[i + 1] + trimmed[i + 2]
                            _add(core_trigrams, tg)
    return latin_terms, aligned_bigrams, core_trigrams, overlap_and_secondary, stop_terms


def _select_distributed(items: list[str], limit: int) -> list[str]:
    """Select up to ``limit`` items evenly across the full sequence (preserving start/mid/end)."""
    if limit <= 0 or not items:
        return []
    if len(items) <= limit:
        return list(items)
    if limit == 1:
        return [items[0]]
    chosen: list[str] = []
    used_idx: set[int] = set()
    span = len(items) - 1
    for slot in range(limit):
        idx = round(slot * span / (limit - 1))
        if idx not in used_idx:
            used_idx.add(idx)
            chosen.append(items[idx])
    return chosen


def tokenize_for_fts(text: str) -> str:
    """Produce a TF-preserving CJK bigram+trigram + Latin token string (stopwords filtered) for FTS5 BM25."""
    tokens = extract_tokens_with_tf(text)
    if not tokens:
        return ""
    return " ".join(tokens)


def build_fts5_match_query(query: str, *, max_terms: int = 48) -> str:
    """Build a safe, injection-proof SQLite FTS5 MATCH expression preserving core CJK short terms."""
    cap = max(1, int(max_terms or 48))
    latin_terms, aligned_bigrams, core_trigrams, overlap_and_secondary, stop_terms = (
        _extract_ordered_query_tiers(query)
    )
    selected: list[str] = []
    seen: set[str] = set()

    def _extend(items: list[str], budget: int) -> None:
        if budget <= 0:
            return
        for tok in _select_distributed([t for t in items if t not in seen], budget):
            seen.add(tok)
            selected.append(tok)

    latin_cap = cap if not (aligned_bigrams or core_trigrams) else min(len(latin_terms), max(6, cap // 3))
    _extend(latin_terms, latin_cap)

    remaining = cap - len(selected)
    if remaining > 0 and aligned_bigrams:
        trigram_reserve = (
            min(len(core_trigrams), max(2, remaining // 6))
            if core_trigrams and len(aligned_bigrams) > remaining - 2
            else 0
        )
        _extend(aligned_bigrams, remaining - trigram_reserve)

    if len(selected) < cap and core_trigrams:
        trigram_budget = (
            min(len(core_trigrams), max(2, (cap - len(selected)) // 2))
            if overlap_and_secondary
            else (cap - len(selected))
        )
        _extend(core_trigrams, trigram_budget)

    if len(selected) < cap and overlap_and_secondary:
        _extend(overlap_and_secondary, cap - len(selected))
    if len(selected) < cap and len(latin_terms) > latin_cap:
        _extend(latin_terms, cap - len(selected))
    if len(selected) < cap and core_trigrams:
        _extend(core_trigrams, cap - len(selected))
    if not selected and stop_terms:
        _extend(stop_terms, cap)

    if not selected:
        return ""
    quoted: list[str] = []
    for tok in selected[:cap]:
        escaped = tok.replace('"', '""')
        if escaped:
            quoted.append(f'"{escaped}"')
    return " OR ".join(quoted)


def score_text_match(query: str, content: str, category: str = "") -> float:
    """Deterministic bilingual text-match scorer used both as hybrid reranker and FTS5 fallback."""
    q_norm = unicodedata.normalize("NFC", str(query or "")).strip().lower()
    if not q_norm:
        return 1.0
    c_norm = unicodedata.normalize("NFC", f"{category} {content}").strip().lower()
    if not c_norm:
        return 0.0
    score = 0.0
    if q_norm in c_norm:
        score += 5.0
    q_tokens = extract_tokens(q_norm)
    c_tokens = extract_tokens(c_norm)
    if q_tokens and c_tokens:
        overlap = q_tokens & c_tokens
        for tok in overlap:
            if tok in _CJK_STOPWORDS:
                score += 0.4
            elif len(tok) >= 3 and not tok.isascii():
                score += 2.6
            else:
                score += 2.0
        for tok in q_tokens:
            if len(tok) >= 2 and not tok.isascii() and tok in c_norm and tok not in overlap:
                score += 1.5
        doc_len_norm = 1.0 + max(0.0, (len(c_tokens) - 40.0) / 160.0)
        score = score / doc_len_norm
    return score


def apply_supersede_links(
    conn: sqlite3.Connection,
    *,
    new_memory_id: str,
    app_name: str,
    user_id: str,
    now_iso: str,
    supersedes_memory_id: str = "",
    subject_key: str = "",
) -> tuple[str, list[str]]:
    """Mark superseded prior facts inside an active transaction; return ``(resolved_subject_key, superseded_ids)``."""
    subj = str(subject_key or "").strip().lower()[:128]
    sup_target = str(supersedes_memory_id or "").strip()
    superseded_ids: list[str] = []

    if sup_target:
        prior = conn.execute(
            "SELECT id, subject_key FROM saber_memories WHERE id=? AND app_name=? AND user_id=?",
            (sup_target, app_name, user_id),
        ).fetchone()
        if prior is not None and str(prior["id"]) != new_memory_id:
            if not subj and prior["subject_key"]:
                subj = str(prior["subject_key"]).strip().lower()
            conn.execute(
                """
                UPDATE saber_memories
                SET superseded_by=?, valid_until=?, updated_at=?
                WHERE id=?
                """,
                (new_memory_id, now_iso, now_iso, prior["id"]),
            )
            superseded_ids.append(str(prior["id"]))

    if subj:
        active_same_subj = conn.execute(
            """
            SELECT id FROM saber_memories
            WHERE app_name=? AND user_id=? AND subject_key=?
              AND id != ? AND superseded_by='' AND valid_until=''
            """,
            (app_name, user_id, subj, new_memory_id),
        ).fetchall()
        for r in active_same_subj:
            old_id = str(r["id"])
            conn.execute(
                """
                UPDATE saber_memories
                SET superseded_by=?, valid_until=?, updated_at=?
                WHERE id=?
                """,
                (new_memory_id, now_iso, now_iso, old_id),
            )
            if old_id not in superseded_ids:
                superseded_ids.append(old_id)

    return subj, superseded_ids


def resolve_memory_lineage(
    conn: sqlite3.Connection,
    *,
    app_name: str,
    user_id: str,
    row_to_dict: Callable[[sqlite3.Row], dict[str, Any]],
    subject_key: str = "",
    memory_id: str = "",
) -> list[dict[str, Any]]:
    """Return chronological bi-temporal history of a subject or supersede chain."""
    subj = str(subject_key or "").strip().lower()
    mid = str(memory_id or "").strip()
    if subj:
        rows = conn.execute(
            """
            SELECT * FROM saber_memories
            WHERE app_name=? AND user_id=? AND subject_key=?
            ORDER BY created_at ASC, rowid ASC
            """,
            (app_name, user_id, subj),
        ).fetchall()
        return [row_to_dict(r) for r in rows]
    if not mid:
        return []
    visited: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cur_id = mid
    while cur_id and cur_id not in seen_ids:
        row = conn.execute(
            "SELECT * FROM saber_memories WHERE id=? AND app_name=? AND user_id=?",
            (cur_id, app_name, user_id),
        ).fetchone()
        if row is None:
            break
        item = row_to_dict(row)
        visited.append(item)
        seen_ids.add(cur_id)
        cur_id = item["superseded_by"]

    ancestors: list[dict[str, Any]] = []
    target_id = mid
    while True:
        prev = conn.execute(
            "SELECT * FROM saber_memories WHERE superseded_by=? AND app_name=? AND user_id=?",
            (target_id, app_name, user_id),
        ).fetchone()
        if prev is None or str(prev["id"]) in seen_ids:
            break
        p_item = row_to_dict(prev)
        ancestors.append(p_item)
        seen_ids.add(p_item["id"])
        target_id = p_item["id"]
    ancestors.reverse()
    return [*ancestors, *visited]


def rank_memory_candidates(
    rows: Sequence[sqlite3.Row],
    *,
    query: str,
    row_to_dict: Callable[[sqlite3.Row], dict[str, Any]],
    tier_filter: str = "",
    ref_now: datetime | None = None,
    with_bm25: bool = False,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Rerank SQLite memory rows using BM25 x Ebbinghaus access-reinforced decay x importance."""
    now_utc = ref_now.astimezone(timezone.utc) if ref_now is not None else datetime.now(timezone.utc)

    def _age_hours(item: dict[str, Any]) -> float:
        anchor = _parse_utc_timestamp(item.get("last_accessed_at")) or _parse_utc_timestamp(
            item.get("created_at")
        )
        if anchor is None:
            return 0.0
        return max(0.0, (now_utc - anchor).total_seconds() / 3600.0)

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, row in enumerate(rows):
        item = row_to_dict(row)
        if tier_filter and item["memory_tier"] != tier_filter:
            continue
        raw_rank = (
            (float(row["fts_rank"]) if row["fts_rank"] is not None else 0.0)
            if with_bm25
            else None
        )
        text_score = score_text_match(query, item["content"], item["category"])
        if not with_bm25 and text_score <= 0.0:
            continue
        hybrid = compute_hybrid_memory_score(
            bm25_raw=raw_rank,
            text_score=text_score,
            importance=item["importance"],
            memory_tier=item["memory_tier"],
            access_count=item["access_count"],
            age_hours=_age_hours(item),
            pinned=item["pinned"],
            superseded=bool(item["superseded_by"] or item["valid_until"]),
        )
        if hybrid > 0.0:
            item["score"] = round(hybrid, 4)
            scored.append((hybrid, -idx, item))
    scored.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
    return [item for _, _, item in scored[:limit]]


def select_compaction_candidates(
    rows: Sequence[sqlite3.Row],
    *,
    max_keep: int,
    row_to_dict: Callable[[sqlite3.Row], dict[str, Any]],
    now_dt: datetime | None = None,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """Split memory rows into ``(protected_rows, old_rows_to_compact)`` by exemption + retention."""
    ref_now = now_dt.astimezone(timezone.utc) if now_dt is not None else datetime.now(timezone.utc)
    total = len(rows)
    protected_rows: list[sqlite3.Row] = []
    compactable_rows: list[tuple[float, int, sqlite3.Row]] = []
    for idx, r in enumerate(rows):
        item = row_to_dict(r)
        cat = item["category"]
        is_pinned = bool(item["pinned"])
        is_superseded = bool(item["superseded_by"] or item["valid_until"])
        raw_imp = float(r["importance"]) if r["importance"] is not None else -1.0
        high_imp_semantic = (
            not is_superseded
            and item["memory_tier"] == "semantic"
            and raw_imp >= 0.80
        )
        if (cat in COMPACTION_EXEMPT_CATEGORIES and not is_superseded) or is_pinned or high_imp_semantic:
            protected_rows.append(r)
        else:
            anchor = _parse_utc_timestamp(item["last_accessed_at"]) or _parse_utc_timestamp(item["created_at"])
            age_h = max(0.0, (ref_now - anchor).total_seconds() / 3600.0) if anchor else 0.0
            recency = compute_ebbinghaus_decay(
                age_h,
                memory_tier=item["memory_tier"],
                access_count=item["access_count"],
                pinned=False,
            )
            retention = (0.0 if is_superseded else 0.5) + 0.5 * item["importance"] + 0.5 * recency
            compactable_rows.append((retention, idx, r))

    if total <= max_keep or not compactable_rows:
        return protected_rows, []

    compactable_rows.sort(key=lambda tup: (tup[0], tup[1]))
    ordered_compactable = [tup[2] for tup in compactable_rows]
    needed = total - max_keep + 1
    if len(ordered_compactable) >= needed:
        return protected_rows, ordered_compactable[:needed]
    if len(ordered_compactable) >= 2:
        return protected_rows, ordered_compactable
    return protected_rows, []
