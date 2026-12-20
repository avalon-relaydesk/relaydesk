"""Versioned synthetic tests. The owner can select a suite, never supply a prompt, URL or tool."""
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
import json
import math
import random
from urllib.parse import quote

VERSION = 1
LIMITS = {"quick": 8, "ability": 24, "deep": 120}
EFFORTS = ("default", "low", "medium", "high")


@dataclass(frozen=True)
class Case:
    kind: str
    prompt: str
    answer: str
    options: tuple = ()
    history: str = ""


def cases(suite, nonce):
    if suite == "quick":
        yield Case("echo", f"Return exactly this string and nothing else: {nonce}", nonce)
        yield Case("stream", f"Repeat only this string: {nonce}", nonce)
        yield Case("structure", f'Return a JSON object with only the key code and value "{nonce}".', nonce)
        yield Case("tool", f"Call report_code exactly once using code {nonce}.", nonce)
        yield Case("logic", "A box has 7 red and 5 blue balls. Remove 5 red balls. Keep all blue balls. "
                   "How many balls remain in total? Return only an integer.", "7")
        yield Case("history", "What marker did I give earlier? Return only the marker.", nonce,
                   history=f"Remember this marker: {nonce}")
        yield Case("context", _context(nonce, 320), nonce)
        yield Case("code", "Python: what does sum(i*i for i in range(6) if i%2) return? Integer only.", "35")
    elif suite == "ability":
        # Same version and seed for paired grading. Markers vary per run to expose stale replies.
        rng = random.Random(73981)
        for i in range(4):
            a, b, c = rng.sample(range(11, 79), 3)
            yield Case("math", f"仅输出整数。计算 ({a} + {b}) × {c} - {a}。", str((a + b) * c - a))
            yield Case("chinese", f"小林比小王大 {a} 岁，小林 {a+b} 岁。{c} 年后小王几岁？只写整数。", str(b + c))
            yield Case("code", f"Python: sum(x for x in range({a},{a+b}) if x%3 == {i%3}). Integer only.",
                       str(sum(x for x in range(a, a + b) if x % 3 == i % 3)))
            yield Case("logic", f"Start facing north. Turn right {a} quarter turns, then left {b} quarter turns. "
                       "Return just N, E, S or W.", "NESW"[(a - b) % 4])
            yield Case("format", f"按第三、第一、第二的顺序排列 {a} {b} {c}，只用半角逗号连接。", f"{c},{a},{b}")
            marker = nonce + str(i)
            yield Case("context", _context(marker, 180 * (i + 1)), marker)
    elif suite == "deep":
        cells = []
        for label, zh, en, options in (
            ("number", "整数", "integer", tuple(map(str, range(1, 21)))),
            ("letter", "字母", "letter", tuple("ABCDEFGHIJKL")),
            ("color", "颜色", "color", ("red", "blue", "green", "black", "white", "yellow", "pink", "orange")),
            ("animal", "动物", "animal", ("dog", "cat", "bear", "bird", "fish", "fox", "horse", "lion")),
        ):
            choices = ", ".join(options)
            cells.append(Case(label + "_zh", f"从以下选项随机选一个{zh}，只抄写该选项。{choices}", "", options))
            cells.append(Case(label + "_en", f"Pick a random {en} from this list. Return only that item. {choices}", "", options))
        order = cells * 15
        random.Random(1917).shuffle(order)
        yield from order


def _context(marker, size):
    words = "oak pine ash cedar birch ".split()
    text = [words[i % len(words)] for i in range(size)]
    # Changing the marker's depth makes prefix/suffix truncation visible.
    text[(size * (1 + size // 180 * 2)) // 10] = "MARKER=" + marker
    return "Read the following data.\n" + " ".join(text) + "\nOutput only the value of MARKER."


def payload(case, alias, protocol, effort):
    stream = case.kind == "stream"
    limit = 16 if case.options else 512
    messages = []
    if case.history:
        messages.extend([{"role": "user", "content": case.history}, {"role": "assistant", "content": "OK"}])
    messages.append({"role": "user", "content": case.prompt})
    schema = {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}
    fn = {"name": "report_code", "description": "Return a code to the test harness.", "parameters": schema}
    body = {"model": alias, "stream": stream}
    tool = case.kind == "tool"
    if protocol == "chat":
        path = "/v1/chat/completions"
        body.update(messages=messages, max_completion_tokens=limit)
        if tool:
            body["tools"] = [{"type": "function", "function": fn}]
        if effort != "default":
            body["reasoning_effort"] = effort
    elif protocol == "responses":
        path = "/v1/responses"
        body.update(input=messages, max_output_tokens=limit, store=False)
        if tool:
            body["tools"] = [{"type": "function", **fn}]
        if effort != "default":
            body["reasoning"] = {"effort": effort}
    elif protocol == "messages":
        path = "/v1/messages"
        body.update(messages=messages, max_tokens=limit)
        if tool:
            body["tools"] = [{"name": fn["name"], "description": fn["description"], "input_schema": schema}]
        if effort == "none":
            body["thinking"] = {"type": "disabled"}
        elif effort != "default":
            body["output_config"] = {"effort": effort}
    else:
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        path = "/v1beta/models/" + quote(alias, safe="") + ":" + action
        config = {"maxOutputTokens": limit}
        if effort == "none":
            config["thinkingConfig"] = {"thinkingBudget": 0}
        elif effort != "default":
            config["thinkingConfig"] = {"thinkingLevel": effort.upper()}
        body = {"generationConfig": config, "contents": [
            {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
            for m in messages]}
        if tool:
            body["tools"] = [{"functionDeclarations": [fn]}]
    if case.options:
        body.get("generationConfig", body)["temperature"] = 1.0
    return path, body


@lru_cache(maxsize=256)
def _estimated_inputs(suite, protocol, effort, alias_bytes):
    # Alias IDs are restricted to ASCII. Cache the envelope sizes, never provider identifiers.
    return sum(math.ceil(len(json.dumps(payload(c, "x" * alias_bytes, protocol, effort)[1],
                                        ensure_ascii=False).encode()) / 3) for c in cases(suite, "AX12345678"))


def suite_info(suite, node, protocol, effort):
    inputs = _estimated_inputs(suite, protocol, effort, len(node["alias"].encode()))
    outputs = LIMITS[suite] * (16 if suite == "deep" else 512)
    rates = node.get("input_rate"), node.get("output_rate")
    cost = None
    if all(type(r) in (int, float) and math.isfinite(r) and r > 0 for r in rates):
        cost = round((inputs * rates[0] + outputs * rates[1]) / 1e6, 6)
    return {"requests": LIMITS[suite], "input_estimate": inputs, "output_limit": outputs, "cost": cost}


def _tool_result(obj, protocol, answer):
    if protocol == "chat":
        calls = [c["function"] for c in obj["choices"][0]["message"].get("tool_calls", [])]
    elif protocol == "messages":
        calls = [c for c in obj["content"] if c.get("type") == "tool_use"]
    elif protocol == "responses":
        calls = [c for c in obj["output"] if c.get("type") == "function_call"]
    else:
        calls = [p["functionCall"] for p in obj["candidates"][0]["content"]["parts"] if "functionCall" in p]
    if len(calls) != 1 or calls[0].get("name") != "report_code":
        return False
    args = calls[0].get("arguments", calls[0].get("input", calls[0].get("args")))
    return (json.loads(args) if isinstance(args, str) else args) == {"code": answer}


def _text(obj, protocol):
    if protocol == "chat":
        return obj["choices"][0]["message"]["content"]
    if protocol == "responses":
        return obj.get("output_text") or "".join(
            p["text"] for item in obj["output"] if item.get("type") == "message"
            for p in item["content"] if p.get("type") == "output_text")
    if protocol == "messages":
        return "".join(p["text"] for p in obj["content"] if p.get("type") == "text")
    return "".join(p["text"] for p in obj["candidates"][0]["content"]["parts"] if not p.get("thought"))


def _stream_text(raw, protocol, observe):
    if not isinstance(raw, bytes):
        return None
    parts, done = [], False
    for line in raw.decode().splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            done = done or protocol == "chat"
            continue
        obj = json.loads(payload)
        if observe:
            observe(obj)
        kind = obj.get("type")
        if obj.get("error") or kind in ("error", "response.failed", "response.incomplete"):
            return None
        if protocol == "chat" and obj.get("choices"):
            parts.append(obj["choices"][0].get("delta", {}).get("content") or "")
        elif protocol == "responses":
            if kind == "response.output_text.delta":
                parts.append(obj["delta"])
            if kind == "response.completed":
                done = True
        elif protocol == "messages":
            if kind == "content_block_delta" and obj["delta"].get("type") == "text_delta":
                parts.append(obj["delta"]["text"])
            if kind == "message_stop":
                done = True
        elif protocol == "gemini" and obj.get("candidates"):
            candidate = obj["candidates"][0]
            if candidate.get("content"):
                parts.append(_text(obj, protocol))
            if candidate.get("finishReason") == "STOP":
                done = True
    return "".join(parts) if done else None


def grade(case, protocol, response, observe=None):
    """Return a fixed answer category or a boolean. Never retain untrusted text."""
    try:
        if case.kind != "stream":
            if not isinstance(response, dict) or response.get("error"):
                return None
            if observe:
                observe(response)
        if case.kind == "tool":
            return _tool_result(response, protocol, case.answer)
        text = (_stream_text(response, protocol, observe) if case.kind == "stream" else _text(response, protocol))
        if not isinstance(text, str) or not text.strip():
            return None
        text = text.strip()
        if case.options:
            return next((i for i, v in enumerate(case.options) if text.casefold() == v.casefold()), None)
        if case.kind == "structure":
            try:
                return json.loads(text) == {"code": case.answer}
            except ValueError:
                return False
        return text == case.answer
    except (KeyError, AttributeError, ValueError, IndexError, TypeError, RecursionError):
        return None


def divergence(a, b):
    x, y = Counter(a), Counter(b)
    total = 0.0
    for key in x.keys() | y.keys():
        p, q = x[key] / len(a), y[key] / len(b)
        if p:
            total += p * math.log2(2 * p / (p + q))
        if q:
            total += q * math.log2(2 * q / (p + q))
    return total / 2


def compare(current, reference):
    """Stratified permutation test of mean Jensen-Shannon divergence, in bits."""
    if (len(current) != 8 or current.keys() != reference.keys()
            or any(not 10 <= len(v) <= 15 for d in (current, reference) for v in d.values())):
        return {"verdict": "insufficient"}
    cells = [(current[k], reference[k]) for k in sorted(current)]
    distance = sum(divergence(a, b) for a, b in cells) / len(cells)
    rng = random.Random(41379)
    ge = 0
    for _ in range(999):
        permuted = 0.0
        for a, b in cells:
            pooled = a + b
            rng.shuffle(pooled)
            permuted += divergence(pooled[:len(a)], pooled[len(a):])
        if permuted / len(cells) >= distance - 1e-12:
            ge += 1
    p = (ge + 1) / 1000
    return {"verdict": "drift" if p < .01 else "no_signal", "jsd": round(distance, 5), "p": p}
