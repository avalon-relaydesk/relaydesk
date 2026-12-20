"""Protocol translation (Chat, Messages, Responses, Gemini), thinking handling, and SSE usage parsing."""
import copy
import json
import time
import uuid

COMPAT_MODES = frozenset({"lenient", "strict"})

UNREPRESENTABLE_CONTROL_FIELDS = frozenset({"thinking", "logprobs"})

LENIENT_STRIPPABLE_TOP_FIELDS = frozenset({
    "user",
    "seed",
    "metadata",
    "reasoning_effort",
    "cache_control",
    "service_tier",
    "include",
    "store",
    "parallel_tool_calls",
    "top_logprobs",
    "stream_options",
    "prompt_cache_key",
    "safety_identifier",
    "verbosity",
    "presence_penalty",
    "frequency_penalty",
    "logit_bias",
    "response_format",
    "prediction",
    "modalities",
    "audio",
    "web_search_options",
    "top_k",
    "betas",
    "output_config",
    "context_management",
    "mcp_servers",
    "container",
    "truncation",
    "text",
    "background",
    "max_tool_calls",
    "previous_response_id",
    "reasoning",
    "cachedContent",
    "cached_content",
    "labels",
})

LENIENT_STRIPPABLE_NESTED_FIELDS = frozenset({
    "cache_control",
    "name",
    "annotations",
    "refusal",
    "citations",
    "defer_loading",
    "strict",
    "signature",
    "thinking_signature",
    "reasoning_opaque",
    "thoughtSignature",
    "thought_signature",
    "encrypted_content",
    "type",
    "id",
    "status",
    "metadata",
})


class Unsupported(ValueError):
    pass


def require(test, reason):
    if not test:
        raise Unsupported(reason)


def _record_stripped(stripped, name):
    if stripped is not None and name not in stripped:
        stripped.append(name)


def fields(
    obj,
    allowed,
    *,
    compat_mode="strict",
    stripped=None,
    strippable=None,
    strip_unrepresentable=False,
):
    require(isinstance(obj, dict), "expected object")
    allowed_set = set(allowed.split()) if isinstance(allowed, str) else set(allowed)
    extra = sorted(obj.keys() - allowed_set)
    if not extra:
        return obj
    if compat_mode != "lenient":
        raise Unsupported("unsupported field: " + ", ".join(extra[:5]))
    allowed_strip = set(LENIENT_STRIPPABLE_TOP_FIELDS if strippable is None else strippable)
    if strip_unrepresentable:
        allowed_strip |= UNREPRESENTABLE_CONTROL_FIELDS
    rejected = [k for k in extra if k not in allowed_strip]
    if rejected:
        raise Unsupported("unsupported field: " + ", ".join(rejected[:5]))
    for k in extra:
        _record_stripped(stripped, k)
    return {k: v for k, v in obj.items() if k in allowed_set}


def sequence(value):
    require(isinstance(value, list), "expected list")
    return value


def text(value):
    require(isinstance(value, str), "expected text")
    return value


def parts_text(value, kind="text", *, compat_mode="strict", stripped=None):
    if isinstance(value, str):
        return value
    items = sequence(value)
    chunks = []
    for item in items:
        item = fields(
            item,
            "type text",
            compat_mode=compat_mode,
            stripped=stripped,
            strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
        )
        require(item.get("type") == kind, "only text blocks can be translated here")
        chunks.append(text(item["text"]))
    return "".join(chunks)


def object_arg(value):
    require(isinstance(value, dict), "tool input must be a JSON object")
    return value


def openai_call(call, *, compat_mode="strict", stripped=None):
    call = fields(
        call,
        "id type function",
        compat_mode=compat_mode,
        stripped=stripped,
        strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
    )
    require(call.get("type") == "function", "function tool required")
    fn = fields(
        call["function"],
        "name arguments",
        compat_mode=compat_mode,
        stripped=stripped,
        strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
    )
    return {"type": "tool_use", "id": text(call["id"]), "name": text(fn["name"]),
            "input": object_arg(json.loads(text(fn["arguments"])))}


def anthropic_call(block, *, compat_mode="strict", stripped=None):
    block = fields(
        block,
        "type id name input",
        compat_mode=compat_mode,
        stripped=stripped,
        strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
    )
    return {"id": text(block["id"]), "type": "function", "function": {
        "name": text(block["name"]), "arguments": json.dumps(object_arg(block["input"]), ensure_ascii=False)}}


def strip_foreign_thinking_signatures(payload, protocol):
    """Return a sanitized copy of a request payload with foreign thinking signatures stripped.

    Used on cross-provider failover so cryptographic signatures tied to one upstream
    provider do not trigger 400 validation errors on a fallback upstream.
    """
    if not isinstance(payload, dict):
        return payload
    out = copy.deepcopy(payload)
    if protocol in ("messages", "count"):
        msgs = out.get("messages")
        if isinstance(msgs, list):
            for msg in msgs:
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                if isinstance(content, list):
                    cleaned = []
                    for block in content:
                        if not isinstance(block, dict):
                            cleaned.append(block)
                            continue
                        btype = block.get("type")
                        if btype == "redacted_thinking":
                            continue
                        if btype == "thinking":
                            block.pop("signature", None)
                        cleaned.append(block)
                    msg["content"] = cleaned
    elif protocol == "chat":
        msgs = out.get("messages")
        if isinstance(msgs, list):
            for msg in msgs:
                if not isinstance(msg, dict):
                    continue
                for key in ("reasoning_opaque", "thinking_signature", "signature"):
                    msg.pop(key, None)
                content = msg.get("content")
                if isinstance(content, list):
                    cleaned = []
                    for block in content:
                        if not isinstance(block, dict):
                            cleaned.append(block)
                            continue
                        if block.get("type") == "redacted_thinking":
                            continue
                        for key in ("signature", "thinking_signature", "reasoning_opaque"):
                            block.pop(key, None)
                        cleaned.append(block)
                    msg["content"] = cleaned
    elif protocol == "responses":
        inp = out.get("input")
        if isinstance(inp, list):
            for item in inp:
                if isinstance(item, dict) and item.get("type") == "reasoning":
                    item.pop("encrypted_content", None)
                    item.pop("signature", None)
    elif protocol == "gemini":
        contents = out.get("contents")
        if isinstance(contents, list):
            for entry in contents:
                if not isinstance(entry, dict):
                    continue
                parts = entry.get("parts")
                if isinstance(parts, list):
                    for part in parts:
                        if isinstance(part, dict):
                            part.pop("thoughtSignature", None)
                            part.pop("thought_signature", None)
    return out


def to_anthropic(request, *, compat_mode="strict", stripped=None, strip_unrepresentable=False):
    request = fields(
        request,
        "model messages tools tool_choice stream stream_options max_tokens max_completion_tokens "
        "temperature top_p stop n parallel_tool_calls",
        compat_mode=compat_mode,
        stripped=stripped,
        strip_unrepresentable=strip_unrepresentable,
    )
    require(request.get("n", 1) == 1, "only one choice is supported")
    require(not ("max_tokens" in request and "max_completion_tokens" in request), "two output limits supplied")
    limit = request.get("max_completion_tokens", request.get("max_tokens"))
    require(limit is not None, "cross-protocol requests need max_tokens or max_completion_tokens")
    result = {"model": request["model"], "max_tokens": limit, "messages": []}
    systems = []
    for msg in sequence(request["messages"]):
        role = msg["role"]
        msg = fields(
            msg,
            {"assistant": "role content tool_calls reasoning_content reasoning",
             "tool": "role content tool_call_id"}.get(role, "role content"),
            compat_mode=compat_mode,
            stripped=stripped,
            strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
        )
        content = msg.get("content")
        if role in {"developer", "system"}:
            if compat_mode == "lenient":
                require(not result["messages"], "only initial system instructions translate")
            else:
                require(role == "system" and not result["messages"], "only initial system instructions translate")
            systems.append(parts_text(content, compat_mode=compat_mode, stripped=stripped))
        elif role in {"assistant", "user"}:
            blocks = []
            if content is not None:
                blocks.append({"type": "text", "text": parts_text(content, compat_mode=compat_mode, stripped=stripped)})
            calls = sequence(msg.get("tool_calls", []))
            require(role == "assistant" or not calls, "tool calls require assistant role")
            blocks.extend(openai_call(call, compat_mode=compat_mode, stripped=stripped) for call in calls)
            require(blocks, "empty message")
            result["messages"].append({"role": role, "content": blocks})
        elif role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": text(msg["tool_call_id"]),
                "content": parts_text(content, compat_mode=compat_mode, stripped=stripped),
            }
            prior = result["messages"][-1] if result["messages"] else {}
            if prior.get("role") == "user" and prior["content"][0]["type"] == "tool_result":
                prior["content"].append(block)
            else:
                result["messages"].append({"role": "user", "content": [block]})
        else:
            raise Unsupported("unsupported role")
    if systems:
        result["system"] = "\n\n".join(systems)
    if "tools" in request:
        tools = []
        for tool in sequence(request["tools"]):
            tool = fields(
                tool,
                "type function",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            require(tool["type"] == "function", "only function tools translate")
            fn = fields(
                tool["function"],
                "name description parameters strict",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            if fn.get("strict", False) is not False:
                if compat_mode == "lenient":
                    _record_stripped(stripped, "strict")
                else:
                    raise Unsupported("strict tool schemas require native Chat support")
            tools.append({"name": fn["name"], "input_schema": fn["parameters"],
                          **({"description": fn["description"]} if "description" in fn else {})})
        result["tools"] = tools
    if "tool_choice" in request or "parallel_tool_calls" in request:
        choice = request.get("tool_choice", "auto")
        if isinstance(choice, dict):
            choice = fields(
                choice,
                "type function",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            fn_choice = fields(
                choice["function"],
                "name",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            require(choice["type"] == "function", "unsupported tool choice")
            choice = {"type": "tool", "name": fn_choice["name"]}
        else:
            require(choice in {"auto", "required", "none"}, "unsupported tool choice")
            choice = {"type": {"auto": "auto", "required": "any", "none": "none"}[choice]}
        if "parallel_tool_calls" in request:
            require(isinstance(request["parallel_tool_calls"], bool), "parallel_tool_calls must be boolean")
            choice["disable_parallel_tool_use"] = not request["parallel_tool_calls"]
        result["tool_choice"] = choice
    for key in ("temperature", "top_p"):
        if key in request:
            result[key] = request[key]
    if request.get("stop") is not None:
        stop = request["stop"]
        result["stop_sequences"] = [stop] if isinstance(stop, str) else sequence(stop)
    if "stream_options" in request:
        fields(
            request["stream_options"],
            "include_usage",
            compat_mode=compat_mode,
            stripped=stripped,
            strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
        )
    return result


def to_openai(request, *, compat_mode="strict", stripped=None, strip_unrepresentable=False):
    request = fields(
        request,
        "model messages system max_tokens temperature top_p stop_sequences stream tools tool_choice",
        compat_mode=compat_mode,
        stripped=stripped,
        strip_unrepresentable=strip_unrepresentable,
    )
    result = {"model": request["model"], "max_tokens": request["max_tokens"], "messages": []}
    messages = result["messages"]
    if "system" in request:
        messages.append({"role": "system", "content": parts_text(request["system"], compat_mode=compat_mode, stripped=stripped)})
    for msg in sequence(request["messages"]):
        msg = fields(
            msg,
            "role content",
            compat_mode=compat_mode,
            stripped=stripped,
            strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
        )
        role = msg["role"]
        require(role in {"user", "assistant"}, "unsupported role")
        content = msg["content"]
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        blocks = sequence(content)
        chunks, calls, thoughts = [], [], []
        for block in blocks:
            kind = block["type"]
            if kind == "text":
                require(not calls, "cannot preserve interleaved tool calls and text")
                chunks.append(parts_text([block], compat_mode=compat_mode, stripped=stripped))
            elif kind == "thinking" and role == "assistant":
                # Strip foreign cryptographic signatures when crossing protocols.
                thought_text = block.get("thinking", "")
                if isinstance(thought_text, str) and thought_text:
                    thoughts.append(thought_text)
            elif kind == "redacted_thinking" and role == "assistant":
                continue
            elif kind == "tool_result" and role == "user":
                block = fields(
                    block,
                    "type tool_use_id content is_error",
                    compat_mode=compat_mode,
                    stripped=stripped,
                    strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
                )
                require(not chunks and not block.get("is_error"), "unsupported interleaved or error tool result")
                messages.append({
                    "role": "tool",
                    "content": parts_text(block["content"], compat_mode=compat_mode, stripped=stripped),
                    "tool_call_id": text(block["tool_use_id"]),
                })
            elif kind == "tool_use" and role == "assistant":
                calls.append(anthropic_call(block, compat_mode=compat_mode, stripped=stripped))
            else:
                raise Unsupported("unsupported content block")
        if chunks or calls or thoughts:
            entry = {"role": role, "content": "".join(chunks) if chunks else None}
            if calls:
                entry["tool_calls"] = calls
            if thoughts:
                entry["reasoning_content"] = "\n".join(thoughts)
            messages.append(entry)
    if "tools" in request:
        tools = []
        for tool in sequence(request["tools"]):
            tool = fields(
                tool,
                "name description input_schema",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            tools.append({"type": "function", "function": {"name": tool["name"], "parameters": tool["input_schema"],
                          **({"description": tool["description"]} if "description" in tool else {})}})
        result["tools"] = tools
    if "tool_choice" in request:
        choice = request["tool_choice"]
        kind = choice["type"]
        choice = fields(
            choice,
            "type name disable_parallel_tool_use" if kind == "tool" else "type disable_parallel_tool_use",
            compat_mode=compat_mode,
            stripped=stripped,
            strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
        )
        require(kind in {"auto", "any", "none", "tool"}, "unsupported tool choice")
        result["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}} if kind == "tool" else {
            "auto": "auto", "any": "required", "none": "none"}[kind]
        if "disable_parallel_tool_use" in choice:
            require(isinstance(choice["disable_parallel_tool_use"], bool), "bad parallel tool flag")
            result["parallel_tool_calls"] = not choice["disable_parallel_tool_use"]
    for key in ("temperature", "top_p"):
        if key in request:
            result[key] = request[key]
    if "stop_sequences" in request:
        result["stop"] = request["stop_sequences"]
    return result


# ---------------------------------------------------------------------------
# Canonical Intermediate Representation (IR) for Chat / Messages / Responses / Gemini
# ---------------------------------------------------------------------------

def chat_to_canonical(request, *, compat_mode="strict", stripped=None, strip_unrepresentable=False):
    request = fields(
        request,
        "model messages tools tool_choice stream stream_options max_tokens max_completion_tokens "
        "temperature top_p stop n parallel_tool_calls",
        compat_mode=compat_mode,
        stripped=stripped,
        strip_unrepresentable=strip_unrepresentable,
    )
    require(request.get("n", 1) == 1, "only one choice is supported")
    require(not ("max_tokens" in request and "max_completion_tokens" in request), "two output limits supplied")
    canon = {
        "model": text(request["model"]),
        "system": [],
        "messages": [],
        "tools": [],
        "tool_choice": None,
        "parallel_tool_calls": request.get("parallel_tool_calls"),
        "max_tokens": request.get("max_completion_tokens", request.get("max_tokens")),
        "temperature": request.get("temperature"),
        "top_p": request.get("top_p"),
        "stop": None,
    }
    if request.get("stop") is not None:
        stop = request["stop"]
        canon["stop"] = [stop] if isinstance(stop, str) else list(sequence(stop))
    for msg in sequence(request["messages"]):
        role = msg["role"]
        content = msg.get("content")
        if role in {"system", "developer"}:
            canon["system"].append(parts_text(content, compat_mode=compat_mode, stripped=stripped))
        elif role in {"user", "assistant"}:
            parts = []
            if role == "assistant":
                reasoning = msg.get("reasoning_content") or msg.get("reasoning")
                if isinstance(reasoning, str) and reasoning:
                    parts.append({"type": "thinking", "text": reasoning})
            if content is not None:
                parts.append({"type": "text", "text": parts_text(content, compat_mode=compat_mode, stripped=stripped)})
            for call in sequence(msg.get("tool_calls", [])):
                tc = openai_call(call, compat_mode=compat_mode, stripped=stripped)
                parts.append({"type": "tool_call", "id": tc["id"], "name": tc["name"], "arguments": tc["input"]})
            require(parts, "empty message")
            canon["messages"].append({"role": role, "parts": parts})
        elif role == "tool":
            canon["messages"].append({
                "role": "tool",
                "parts": [{"type": "tool_result", "tool_call_id": text(msg["tool_call_id"]),
                           "name": str(msg.get("name") or ""),
                           "content": parts_text(content, compat_mode=compat_mode, stripped=stripped)}],
            })
        else:
            raise Unsupported("unsupported role")
    if "tools" in request:
        for tool in sequence(request["tools"]):
            tool = fields(
                tool,
                "type function",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            require(tool["type"] == "function", "only function tools translate")
            fn = fields(
                tool["function"],
                "name description parameters strict",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            if fn.get("strict", False) is not False:
                if compat_mode == "lenient":
                    _record_stripped(stripped, "strict")
                else:
                    raise Unsupported("strict tool schemas require native Chat support")
            canon["tools"].append({
                "name": text(fn["name"]),
                "description": fn.get("description"),
                "parameters": fn["parameters"],
            })
    if "tool_choice" in request:
        choice = request["tool_choice"]
        if isinstance(choice, dict):
            choice = fields(
                choice,
                "type function",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            require(choice.get("type") == "function", "unsupported tool choice")
            canon["tool_choice"] = {"name": text(choice["function"]["name"])}
        else:
            require(choice in {"auto", "required", "none"}, "unsupported tool choice")
            canon["tool_choice"] = choice
    return canon


def messages_to_canonical(request, *, compat_mode="strict", stripped=None, strip_unrepresentable=False):
    request = fields(
        request,
        "model messages system max_tokens temperature top_p stop_sequences stream tools tool_choice",
        compat_mode=compat_mode,
        stripped=stripped,
        strip_unrepresentable=strip_unrepresentable,
    )
    canon = {
        "model": text(request["model"]),
        "system": [parts_text(request["system"], compat_mode=compat_mode, stripped=stripped)] if "system" in request else [],
        "messages": [],
        "tools": [],
        "tool_choice": None,
        "parallel_tool_calls": None,
        "max_tokens": request.get("max_tokens"),
        "temperature": request.get("temperature"),
        "top_p": request.get("top_p"),
        "stop": list(sequence(request["stop_sequences"])) if "stop_sequences" in request else None,
    }
    for msg in sequence(request["messages"]):
        msg = fields(
            msg,
            "role content",
            compat_mode=compat_mode,
            stripped=stripped,
            strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
        )
        role = msg["role"]
        require(role in {"user", "assistant"}, "unsupported role")
        content = msg["content"]
        if isinstance(content, str):
            canon["messages"].append({"role": role, "parts": [{"type": "text", "text": content}]})
            continue
        parts = []
        tool_results = []
        for block in sequence(content):
            kind = block.get("type")
            if kind == "text":
                block = fields(
                    block,
                    "type text",
                    compat_mode=compat_mode,
                    stripped=stripped,
                    strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
                )
                parts.append({"type": "text", "text": text(block["text"])})
            elif kind == "thinking" and role == "assistant":
                t_val = block.get("thinking", "")
                if isinstance(t_val, str) and t_val:
                    parts.append({"type": "thinking", "text": t_val})
            elif kind == "redacted_thinking" and role == "assistant":
                continue
            elif kind == "tool_use" and role == "assistant":
                block = fields(
                    block,
                    "type id name input",
                    compat_mode=compat_mode,
                    stripped=stripped,
                    strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
                )
                parts.append({
                    "type": "tool_call",
                    "id": text(block["id"]),
                    "name": text(block["name"]),
                    "arguments": object_arg(block["input"]),
                })
            elif kind == "tool_result" and role == "user":
                block = fields(
                    block,
                    "type tool_use_id content is_error",
                    compat_mode=compat_mode,
                    stripped=stripped,
                    strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
                )
                require(not block.get("is_error"), "unsupported error tool result")
                tool_results.append({
                    "type": "tool_result",
                    "tool_call_id": text(block["tool_use_id"]),
                    "name": "",
                    "content": parts_text(block["content"], compat_mode=compat_mode, stripped=stripped),
                })
            else:
                raise Unsupported("unsupported content block")
        if tool_results:
            for tr in tool_results:
                canon["messages"].append({"role": "tool", "parts": [tr]})
        if parts:
            canon["messages"].append({"role": role, "parts": parts})
    if "tools" in request:
        for tool in sequence(request["tools"]):
            tool = fields(
                tool,
                "name description input_schema",
                compat_mode=compat_mode,
                stripped=stripped,
                strippable=LENIENT_STRIPPABLE_NESTED_FIELDS,
            )
            canon["tools"].append({
                "name": text(tool["name"]),
                "description": tool.get("description"),
                "parameters": tool["input_schema"],
            })
    if "tool_choice" in request:
        choice = request["tool_choice"]
        kind = choice["type"]
        require(kind in {"auto", "any", "none", "tool"}, "unsupported tool choice")
        canon["tool_choice"] = {"name": text(choice["name"])} if kind == "tool" else {
            "auto": "auto", "any": "required", "none": "none"}[kind]
        if "disable_parallel_tool_use" in choice:
            require(isinstance(choice["disable_parallel_tool_use"], bool), "bad parallel tool flag")
            canon["parallel_tool_calls"] = not choice["disable_parallel_tool_use"]
    return canon


def responses_to_canonical(request, *, compat_mode="strict", stripped=None, strip_unrepresentable=False):
    request = fields(
        request,
        "model input instructions tools tool_choice parallel_tool_calls max_output_tokens "
        "temperature top_p stream store metadata previous_response_id reasoning",
        compat_mode=compat_mode,
        stripped=stripped,
        strip_unrepresentable=strip_unrepresentable,
    )
    for critical in ("previous_response_id", "reasoning"):
        if request.get(critical) is not None and compat_mode == "strict":
            raise Unsupported(critical + " requires a native Responses route")
    if compat_mode == "lenient":
        for meta_key in ("store", "metadata", "previous_response_id", "reasoning"):
            if meta_key in request:
                _record_stripped(stripped, meta_key)
    require("input" in request, "responses translation requires input")
    canon = {
        "model": text(request["model"]),
        "system": [text(request["instructions"])] if request.get("instructions") else [],
        "messages": [],
        "tools": [],
        "tool_choice": None,
        "parallel_tool_calls": request.get("parallel_tool_calls"),
        "max_tokens": request.get("max_output_tokens"),
        "temperature": request.get("temperature"),
        "top_p": request.get("top_p"),
        "stop": None,
    }
    inp = request["input"]
    if isinstance(inp, str):
        canon["messages"].append({"role": "user", "parts": [{"type": "text", "text": inp}]})
    else:
        for item in sequence(inp):
            require(isinstance(item, dict), "responses input items must be objects")
            itype = item.get("type")
            if itype == "function_call":
                call_id = text(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:12]}")
                raw_args = item.get("arguments", "{}")
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                tc = {"type": "tool_call", "id": call_id, "name": text(item["name"]),
                      "arguments": object_arg(parsed_args)}
                if canon["messages"] and canon["messages"][-1]["role"] == "assistant":
                    canon["messages"][-1]["parts"].append(tc)
                else:
                    canon["messages"].append({"role": "assistant", "parts": [tc]})
            elif itype == "function_call_output":
                out_val = item.get("output", "")
                if not isinstance(out_val, str):
                    out_val = json.dumps(out_val, ensure_ascii=False)
                canon["messages"].append({
                    "role": "tool",
                    "parts": [{"type": "tool_result", "tool_call_id": text(item["call_id"]),
                               "name": "", "content": out_val}],
                })
            elif itype == "reasoning":
                require(compat_mode != "strict", "reasoning history requires native Responses")
                _record_stripped(stripped, "reasoning_history")
                continue
            else:
                role = item.get("role", "user")
                content = item.get("content")
                if role in {"system", "developer"}:
                    if isinstance(content, str):
                        canon["system"].append(content)
                    else:
                        chunks = [text(b["text"]) for b in sequence(content) if b.get("type") in {"input_text", "text"}]
                        canon["system"].append("".join(chunks))
                elif role in {"user", "assistant"}:
                    parts = []
                    if isinstance(content, str):
                        parts.append({"type": "text", "text": content})
                    else:
                        for b in sequence(content):
                            btype = b.get("type")
                            if btype in {"input_text", "output_text", "text"}:
                                parts.append({"type": "text", "text": text(b["text"])})
                            else:
                                raise Unsupported("unsupported responses content block: " + str(btype))
                    require(parts, "empty responses message")
                    canon["messages"].append({"role": role, "parts": parts})
                else:
                    raise Unsupported("unsupported responses role")
    if "tools" in request:
        for tool in sequence(request["tools"]):
            require(isinstance(tool, dict) and tool.get("type") == "function", "only function tools translate")
            if "function" in tool and isinstance(tool["function"], dict):
                fn = tool["function"]
                name = text(fn["name"])
                desc = fn.get("description")
                params = fn.get("parameters", {"type": "object", "properties": {}})
            else:
                name = text(tool["name"])
                desc = tool.get("description")
                params = tool.get("parameters", {"type": "object", "properties": {}})
            canon["tools"].append({"name": name, "description": desc, "parameters": params})
    if "tool_choice" in request:
        choice = request["tool_choice"]
        if isinstance(choice, dict):
            require(choice.get("type") == "function", "unsupported tool choice")
            fn_name = choice["name"] if "name" in choice else choice["function"]["name"]
            canon["tool_choice"] = {"name": text(fn_name)}
        else:
            require(choice in {"auto", "required", "none"}, "unsupported tool choice")
            canon["tool_choice"] = choice
    return canon


def gemini_to_canonical(request, *, compat_mode="strict", stripped=None, strip_unrepresentable=False):
    allowed = {
        "model", "contents", "systemInstruction", "system_instruction", "tools",
        "toolConfig", "tool_config", "generationConfig", "generation_config",
        "safetySettings", "safety_settings", "stream",
    }
    request = fields(
        request,
        allowed,
        compat_mode=compat_mode,
        stripped=stripped,
        strip_unrepresentable=strip_unrepresentable,
    )
    require("contents" in request, "gemini request requires contents")

    sys_inst = request.get("systemInstruction") or request.get("system_instruction")
    systems = []
    if isinstance(sys_inst, dict):
        for p in sequence(sys_inst.get("parts", [])):
            if isinstance(p, dict) and "text" in p:
                systems.append(text(p["text"]))
    elif isinstance(sys_inst, str):
        systems.append(sys_inst)

    gen = request.get("generationConfig") or request.get("generation_config") or {}
    require(isinstance(gen, dict), "generationConfig must be an object")
    for key in ("thinkingConfig", "thinking_config"):
        if gen.get(key) is not None:
            require(compat_mode != "strict", "thinkingConfig requires native Gemini")
            _record_stripped(stripped, "thinkingConfig")

    canon = {
        "model": text(request.get("model") or ""),
        "system": systems,
        "messages": [],
        "tools": [],
        "tool_choice": None,
        "parallel_tool_calls": None,
        "max_tokens": gen.get("maxOutputTokens") or gen.get("max_output_tokens"),
        "temperature": gen.get("temperature"),
        "top_p": gen.get("topP") if "topP" in gen else gen.get("top_p"),
        "stop": list(sequence(gen["stopSequences"])) if "stopSequences" in gen else (
            list(sequence(gen["stop_sequences"])) if "stop_sequences" in gen else None
        ),
    }

    pending_call_ids = {}  # fn_name -> deque/list of synthetic call ids
    call_counter = 0
    for entry in sequence(request["contents"]):
        require(isinstance(entry, dict), "gemini content entry must be an object")
        raw_role = entry.get("role", "user")
        role = "assistant" if raw_role == "model" else raw_role
        require(role in {"user", "assistant"}, "unsupported gemini role")
        parts = []
        tool_results = []
        for p in sequence(entry.get("parts", [])):
            require(isinstance(p, dict), "gemini part must be an object")
            if "text" in p:
                if p.get("thought"):
                    parts.append({"type": "thinking", "text": text(p["text"])})
                else:
                    parts.append({"type": "text", "text": text(p["text"])})
            elif "functionCall" in p or "function_call" in p:
                fc = p.get("functionCall") or p.get("function_call")
                call_counter += 1
                fn_name = text(fc["name"])
                cid = str(fc.get("id") or f"call_gem_{call_counter}")
                pending_call_ids.setdefault(fn_name, []).append(cid)
                parts.append({
                    "type": "tool_call",
                    "id": cid,
                    "name": fn_name,
                    "arguments": object_arg(fc.get("args") if fc.get("args") is not None else {}),
                })
            elif "functionResponse" in p or "function_response" in p:
                fr = p.get("functionResponse") or p.get("function_response")
                fn_name = text(fr["name"])
                cid = str(fr.get("id") or "")
                if not cid and pending_call_ids.get(fn_name):
                    cid = pending_call_ids[fn_name].pop(0)
                if not cid:
                    cid = f"call_gem_{fn_name}"
                resp_obj = fr.get("response", {})
                if isinstance(resp_obj, dict) and set(resp_obj.keys()) == {"result"} and isinstance(resp_obj["result"], str):
                    resp_str = resp_obj["result"]
                elif isinstance(resp_obj, str):
                    resp_str = resp_obj
                else:
                    resp_str = json.dumps(resp_obj, ensure_ascii=False)
                tool_results.append({
                    "type": "tool_result",
                    "tool_call_id": cid,
                    "name": fn_name,
                    "content": resp_str,
                })
            else:
                raise Unsupported("unsupported gemini part")
        if tool_results:
            for tr in tool_results:
                canon["messages"].append({"role": "tool", "parts": [tr]})
        if parts:
            canon["messages"].append({"role": role, "parts": parts})

    if "tools" in request:
        for group in sequence(request["tools"]):
            require(isinstance(group, dict), "gemini tool entry must be an object")
            decls = group.get("functionDeclarations") or group.get("function_declarations") or []
            for fn in sequence(decls):
                canon["tools"].append({
                    "name": text(fn["name"]),
                    "description": fn.get("description"),
                    "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
                })

    tcfg = request.get("toolConfig") or request.get("tool_config")
    if isinstance(tcfg, dict):
        fcc = tcfg.get("functionCallingConfig") or tcfg.get("function_calling_config")
        if isinstance(fcc, dict):
            mode = str(fcc.get("mode", "AUTO")).upper()
            allowed_fns = fcc.get("allowedFunctionNames") or fcc.get("allowed_function_names")
            if mode == "ANY" and isinstance(allowed_fns, list) and len(allowed_fns) == 1:
                canon["tool_choice"] = {"name": text(allowed_fns[0])}
            elif mode in {"AUTO", "ANY", "NONE"}:
                canon["tool_choice"] = {"AUTO": "auto", "ANY": "required", "NONE": "none"}[mode]
    return canon


def canonical_to_chat(canon):
    messages = []
    if canon["system"]:
        messages.append({"role": "system", "content": "\n\n".join(canon["system"])})
    for msg in canon["messages"]:
        role = msg["role"]
        if role == "tool":
            for part in msg["parts"]:
                messages.append({
                    "role": "tool",
                    "tool_call_id": part["tool_call_id"],
                    "content": part["content"],
                })
            continue
        texts, calls, thoughts = [], [], []
        for part in msg["parts"]:
            if part["type"] == "text":
                texts.append(part["text"])
            elif part["type"] == "thinking":
                thoughts.append(part["text"])
            elif part["type"] == "tool_call":
                calls.append({
                    "id": part["id"],
                    "type": "function",
                    "function": {"name": part["name"], "arguments": json.dumps(part["arguments"], ensure_ascii=False)},
                })
        entry = {"role": role, "content": "".join(texts) if texts else None}
        if calls:
            entry["tool_calls"] = calls
        if thoughts and role == "assistant":
            entry["reasoning_content"] = "\n".join(thoughts)
        messages.append(entry)
    result = {"model": canon["model"], "messages": messages}
    if canon["max_tokens"] is not None:
        result["max_tokens"] = canon["max_tokens"]
    if canon["tools"]:
        result["tools"] = [
            {"type": "function", "function": {
                "name": t["name"], "parameters": t["parameters"],
                **({"description": t["description"]} if t.get("description") is not None else {}),
            }}
            for t in canon["tools"]
        ]
    if canon["tool_choice"] is not None:
        tc = canon["tool_choice"]
        result["tool_choice"] = {"type": "function", "function": {"name": tc["name"]}} if isinstance(tc, dict) else tc
    if canon["parallel_tool_calls"] is not None:
        result["parallel_tool_calls"] = canon["parallel_tool_calls"]
    if canon["temperature"] is not None:
        result["temperature"] = canon["temperature"]
    if canon["top_p"] is not None:
        result["top_p"] = canon["top_p"]
    if canon["stop"] is not None:
        result["stop"] = canon["stop"]
    return result


def canonical_to_messages(canon, *, default_max_tokens=None):
    limit = canon["max_tokens"] if canon["max_tokens"] is not None else default_max_tokens
    require(limit is not None, "cross-protocol requests need max_tokens or max_completion_tokens")
    messages = []
    for msg in canon["messages"]:
        role = msg["role"]
        if role == "tool":
            for part in msg["parts"]:
                block = {"type": "tool_result", "tool_use_id": part["tool_call_id"], "content": part["content"]}
                prior = messages[-1] if messages else {}
                if prior.get("role") == "user" and prior["content"][0]["type"] == "tool_result":
                    prior["content"].append(block)
                else:
                    messages.append({"role": "user", "content": [block]})
            continue
        blocks = []
        for part in msg["parts"]:
            if part["type"] == "text":
                blocks.append({"type": "text", "text": part["text"]})
            elif part["type"] == "tool_call":
                blocks.append({"type": "tool_use", "id": part["id"], "name": part["name"], "input": part["arguments"]})
        if blocks:
            messages.append({"role": role, "content": blocks})
    result = {"model": canon["model"], "max_tokens": limit, "messages": messages}
    if canon["system"]:
        result["system"] = "\n\n".join(canon["system"])
    if canon["tools"]:
        result["tools"] = [
            {"name": t["name"], "input_schema": t["parameters"],
             **({"description": t["description"]} if t.get("description") is not None else {})}
            for t in canon["tools"]
        ]
    if canon["tool_choice"] is not None or canon["parallel_tool_calls"] is not None:
        tc = canon["tool_choice"] if canon["tool_choice"] is not None else "auto"
        choice = {"type": "tool", "name": tc["name"]} if isinstance(tc, dict) else {
            "type": {"auto": "auto", "required": "any", "none": "none"}[tc]}
        if canon["parallel_tool_calls"] is not None:
            choice["disable_parallel_tool_use"] = not canon["parallel_tool_calls"]
        result["tool_choice"] = choice
    if canon["temperature"] is not None:
        result["temperature"] = canon["temperature"]
    if canon["top_p"] is not None:
        result["top_p"] = canon["top_p"]
    if canon["stop"] is not None:
        result["stop_sequences"] = canon["stop"]
    return result


def canonical_to_responses(canon):
    items = []
    for msg in canon["messages"]:
        role = msg["role"]
        if role == "tool":
            for part in msg["parts"]:
                items.append({
                    "type": "function_call_output",
                    "call_id": part["tool_call_id"],
                    "output": part["content"],
                })
            continue
        text_blocks = []
        tool_calls = []
        for part in msg["parts"]:
            if part["type"] == "text":
                btype = "output_text" if role == "assistant" else "input_text"
                text_blocks.append({"type": btype, "text": part["text"]})
            elif part["type"] == "tool_call":
                tool_calls.append({
                    "type": "function_call",
                    "call_id": part["id"],
                    "name": part["name"],
                    "arguments": json.dumps(part["arguments"], ensure_ascii=False),
                })
        if text_blocks:
            items.append({"type": "message", "role": role, "content": text_blocks})
        items.extend(tool_calls)
    result = {"model": canon["model"], "input": items}
    if canon["system"]:
        result["instructions"] = "\n\n".join(canon["system"])
    if canon["max_tokens"] is not None:
        result["max_output_tokens"] = canon["max_tokens"]
    if canon["tools"]:
        result["tools"] = [
            {"type": "function", "name": t["name"], "parameters": t["parameters"],
             **({"description": t["description"]} if t.get("description") is not None else {})}
            for t in canon["tools"]
        ]
    if canon["tool_choice"] is not None:
        tc = canon["tool_choice"]
        result["tool_choice"] = {"type": "function", "name": tc["name"]} if isinstance(tc, dict) else tc
    if canon["parallel_tool_calls"] is not None:
        result["parallel_tool_calls"] = canon["parallel_tool_calls"]
    if canon["temperature"] is not None:
        result["temperature"] = canon["temperature"]
    if canon["top_p"] is not None:
        result["top_p"] = canon["top_p"]
    return result


def canonical_to_gemini(canon, *, compat_mode="strict", stripped=None):
    if compat_mode == "lenient" and canon.get("parallel_tool_calls") is not None:
        _record_stripped(stripped, "parallel_tool_calls")
    id_to_name = {}
    contents = []
    for msg in canon["messages"]:
        role = msg["role"]
        if role == "tool":
            parts = []
            for part in msg["parts"]:
                fn_name = part.get("name") or id_to_name.get(part["tool_call_id"], "tool")
                parts.append({
                    "functionResponse": {
                        "name": fn_name,
                        "response": {"result": part["content"]},
                    }
                })
            if contents and contents[-1]["role"] == "user" and contents[-1]["parts"] and "functionResponse" in contents[-1]["parts"][0]:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": "user", "parts": parts})
            continue
        gem_role = "model" if role == "assistant" else "user"
        parts = []
        for part in msg["parts"]:
            if part["type"] == "text":
                parts.append({"text": part["text"]})
            elif part["type"] == "thinking":
                parts.append({"text": part["text"], "thought": True})
            elif part["type"] == "tool_call":
                id_to_name[part["id"]] = part["name"]
                parts.append({"functionCall": {"name": part["name"], "args": part["arguments"]}})
        if parts:
            contents.append({"role": gem_role, "parts": parts})
    result = {"contents": contents}
    if canon["system"]:
        result["systemInstruction"] = {"parts": [{"text": "\n\n".join(canon["system"])}]}
    if canon["tools"]:
        result["tools"] = [{
            "functionDeclarations": [
                {"name": t["name"], "parameters": t["parameters"],
                 **({"description": t["description"]} if t.get("description") is not None else {})}
                for t in canon["tools"]
            ]
        }]
    if canon["tool_choice"] is not None:
        tc = canon["tool_choice"]
        if isinstance(tc, dict):
            result["toolConfig"] = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [tc["name"]]}}
        else:
            result["toolConfig"] = {"functionCallingConfig": {"mode": {"auto": "AUTO", "required": "ANY", "none": "NONE"}[tc]}}
    gen_cfg = {}
    if canon["max_tokens"] is not None:
        gen_cfg["maxOutputTokens"] = canon["max_tokens"]
    if canon["temperature"] is not None:
        gen_cfg["temperature"] = canon["temperature"]
    if canon["top_p"] is not None:
        gen_cfg["topP"] = canon["top_p"]
    if canon["stop"] is not None:
        gen_cfg["stopSequences"] = canon["stop"]
    if gen_cfg:
        result["generationConfig"] = gen_cfg
    return result


def translate_request(
    client_protocol,
    target_protocol,
    request,
    *,
    default_max_tokens=None,
    compat_mode="lenient",
    strip_unrepresentable_controls=False,
    stripped_fields=None,
    return_stripped=False,
):
    """Translate a request from client_protocol to target_protocol.

    In ``compat_mode="lenient"`` (default), common non-structural metadata fields
    unsupported across protocols are gently stripped and collected into
    ``stripped_fields`` instead of raising HTTP 422. Unrepresentable structural
    controls (``thinking``, ``logprobs``) still raise ``Unsupported`` unless
    ``strip_unrepresentable_controls=True``. In ``compat_mode="strict"``, any
    unrecognized field raises ``Unsupported``.
    """
    if compat_mode not in COMPAT_MODES:
        raise ValueError(f"unsupported compat_mode: {compat_mode}")
    collected = stripped_fields if stripped_fields is not None else []
    if client_protocol == target_protocol:
        return (request, collected) if return_stripped else request

    # Fast, strictly backward-compatible Chat <-> Messages paths.
    if client_protocol == "chat" and target_protocol == "messages":
        req = dict(request)
        if not {"max_tokens", "max_completion_tokens"}.intersection(req) and default_max_tokens:
            req["max_tokens"] = default_max_tokens
        out = to_anthropic(
            req,
            compat_mode=compat_mode,
            stripped=collected,
            strip_unrepresentable=strip_unrepresentable_controls,
        )
        return (out, collected) if return_stripped else out
    if client_protocol == "messages" and target_protocol == "chat":
        out = to_openai(
            request,
            compat_mode=compat_mode,
            stripped=collected,
            strip_unrepresentable=strip_unrepresentable_controls,
        )
        return (out, collected) if return_stripped else out

    to_canon = {
        "chat": chat_to_canonical,
        "messages": messages_to_canonical,
        "responses": responses_to_canonical,
        "gemini": gemini_to_canonical,
    }
    if client_protocol not in to_canon or target_protocol not in to_canon:
        raise Unsupported(f"cannot translate {client_protocol} to {target_protocol}")
    canon = to_canon[client_protocol](
        request,
        compat_mode=compat_mode,
        stripped=collected,
        strip_unrepresentable=strip_unrepresentable_controls,
    )
    if target_protocol == "chat":
        out = canonical_to_chat(canon)
    elif target_protocol == "messages":
        out = canonical_to_messages(canon, default_max_tokens=default_max_tokens)
    elif target_protocol == "responses":
        if compat_mode == "lenient" and canon.get("stop") is not None:
            _record_stripped(collected, "stop")
        out = canonical_to_responses(canon)
    else:
        out = canonical_to_gemini(canon, compat_mode=compat_mode, stripped=collected)
    return (out, collected) if return_stripped else out


# ---------------------------------------------------------------------------
# Response Translation (Canonical IR + strict Chat <-> Messages)
# ---------------------------------------------------------------------------

REASONS = {"end_turn": "stop", "max_tokens": "length", "tool_use": "tool_calls"}


def _detect_source_protocol(source, client):
    if isinstance(source, dict):
        if source.get("type") == "message":
            return "messages"
        if "candidates" in source:
            return "gemini"
        if source.get("object") == "response" or (isinstance(source.get("output"), list) and "choices" not in source):
            return "responses"
        if "choices" in source:
            return "chat"
    return "chat" if client == "messages" else "messages"


def _response_to_canonical(source_protocol, model, source):
    if source_protocol == "chat":
        choices = source["choices"]
        require(len(choices) == 1, "unexpected completion count")
        choice = choices[0]
        msg = choice["message"]
        require(
            msg.get("role") == "assistant"
            and not any(msg.get(k) for k in ("refusal", "audio", "annotations")),
            "unsupported completion content",
        )
        parts = []
        reasoning = msg.get("reasoning_content") or msg.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            parts.append({"type": "thinking", "text": reasoning})
        if msg.get("content") is not None:
            parts.append({"type": "text", "text": parts_text(msg["content"])})
        for call in sequence(msg.get("tool_calls", [])):
            tc = openai_call(call)
            parts.append({"type": "tool_call", "id": tc["id"], "name": tc["name"], "arguments": tc["input"]})
        finish = choice["finish_reason"]
        require(finish in REASONS.values(), "unsupported finish reason")
        usage = source.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        comp_tokens = int(usage.get("completion_tokens", 0))
        cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0)
        return {
            "id": source.get("id") or ("chatcmpl-" + uuid.uuid4().hex),
            "model": model,
            "parts": parts,
            "finish_reason": finish,
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tokens, "cached_tokens": cached},
        }

    if source_protocol == "messages":
        require(source.get("role") == "assistant" and source.get("type") == "message", "expected assistant message")
        end = source["stop_reason"]
        require(end in REASONS or end == "stop_sequence", "unsupported stop reason")
        parts = []
        for block in sequence(source["content"]):
            kind = block.get("type")
            if kind == "text":
                parts.append({"type": "text", "text": text(block["text"])})
            elif kind == "thinking":
                t_val = block.get("thinking", "")
                if isinstance(t_val, str) and t_val:
                    parts.append({"type": "thinking", "text": t_val})
            elif kind == "redacted_thinking":
                continue
            elif kind == "tool_use":
                parts.append({
                    "type": "tool_call",
                    "id": text(block["id"]),
                    "name": text(block["name"]),
                    "arguments": object_arg(block["input"]),
                })
            else:
                raise Unsupported("unsupported content block")
        usage = source["usage"]
        cache_create = int(usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        prompt_tokens = int(usage["input_tokens"]) + cache_create + cache_read
        comp_tokens = int(usage["output_tokens"])
        return {
            "id": source.get("id") or ("msg_" + uuid.uuid4().hex),
            "model": model,
            "parts": parts,
            "finish_reason": REASONS.get(end, "stop"),
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tokens, "cached_tokens": cache_read},
        }

    if source_protocol == "responses":
        parts = []
        has_tool_call = False
        for item in sequence(source.get("output", [])):
            itype = item.get("type")
            if itype == "message":
                for b in sequence(item.get("content", [])):
                    if b.get("type") in {"output_text", "text"}:
                        parts.append({"type": "text", "text": text(b["text"])})
            elif itype == "function_call":
                has_tool_call = True
                raw_args = item.get("arguments", "{}")
                parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                parts.append({
                    "type": "tool_call",
                    "id": text(item.get("call_id") or item.get("id") or ("call_" + uuid.uuid4().hex[:12])),
                    "name": text(item["name"]),
                    "arguments": object_arg(parsed),
                })
            elif itype == "reasoning":
                for s in item.get("summary") or []:
                    if isinstance(s, dict) and isinstance(s.get("text"), str) and s["text"]:
                        parts.append({"type": "thinking", "text": s["text"]})
        if not parts and isinstance(source.get("output_text"), str) and source["output_text"]:
            parts.append({"type": "text", "text": source["output_text"]})
        status = source.get("status", "completed")
        if status == "incomplete":
            finish = "length"
        elif has_tool_call:
            finish = "tool_calls"
        else:
            finish = "stop"
        usage = source.get("usage") or {}
        prompt_tokens = int(usage.get("input_tokens", 0))
        comp_tokens = int(usage.get("output_tokens", 0))
        cached = int((usage.get("input_tokens_details") or {}).get("cached_tokens", 0) or 0)
        return {
            "id": source.get("id") or ("resp_" + uuid.uuid4().hex),
            "model": model,
            "parts": parts,
            "finish_reason": finish,
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tokens, "cached_tokens": cached},
        }

    if source_protocol == "gemini":
        candidates = sequence(source["candidates"])
        require(len(candidates) >= 1, "expected at least one gemini candidate")
        cand = candidates[0]
        content = cand.get("content") or {}
        parts = []
        has_tool_call = False
        for idx, p in enumerate(sequence(content.get("parts", []))):
            if "text" in p:
                if p.get("thought"):
                    parts.append({"type": "thinking", "text": text(p["text"])})
                else:
                    parts.append({"type": "text", "text": text(p["text"])})
            elif "functionCall" in p or "function_call" in p:
                has_tool_call = True
                fc = p.get("functionCall") or p.get("function_call")
                parts.append({
                    "type": "tool_call",
                    "id": str(fc.get("id") or f"call_{uuid.uuid4().hex[:12]}_{idx}"),
                    "name": text(fc["name"]),
                    "arguments": object_arg(fc.get("args") if fc.get("args") is not None else {}),
                })
        raw_finish = str(cand.get("finishReason") or "STOP").upper()
        if raw_finish == "MAX_TOKENS":
            finish = "length"
        elif has_tool_call:
            finish = "tool_calls"
        else:
            finish = "stop"
        meta = source.get("usageMetadata") or {}
        return {
            "id": "gem_" + uuid.uuid4().hex,
            "model": model,
            "parts": parts,
            "finish_reason": finish,
            "usage": {
                "prompt_tokens": int(meta.get("promptTokenCount") or 0),
                "completion_tokens": int(meta.get("candidatesTokenCount") or 0),
                "cached_tokens": int(meta.get("cachedContentTokenCount") or 0),
            },
        }
    raise Unsupported(f"unsupported source protocol: {source_protocol}")


def _canonical_to_response(client, canon):
    usage = canon["usage"]
    finish = canon["finish_reason"]

    if client == "messages":
        blocks = []
        for part in canon["parts"]:
            if part["type"] == "thinking":
                blocks.append({"type": "thinking", "thinking": part["text"]})
            elif part["type"] == "text":
                blocks.append({"type": "text", "text": part["text"]})
            elif part["type"] == "tool_call":
                blocks.append({"type": "tool_use", "id": part["id"], "name": part["name"], "input": part["arguments"]})
        end = next((k for k, v in REASONS.items() if v == finish), "end_turn")
        return {
            "type": "message",
            "role": "assistant",
            "id": "msg_" + uuid.uuid4().hex,
            "model": canon["model"],
            "content": blocks,
            "stop_reason": end,
            "stop_sequence": None,
            "usage": {
                "input_tokens": usage["prompt_tokens"],
                "output_tokens": usage["completion_tokens"],
                **({"cache_read_input_tokens": usage["cached_tokens"]} if usage.get("cached_tokens") else {}),
            },
        }

    if client == "chat":
        texts, calls, thoughts = [], [], []
        for part in canon["parts"]:
            if part["type"] == "text":
                texts.append(part["text"])
            elif part["type"] == "thinking":
                thoughts.append(part["text"])
            elif part["type"] == "tool_call":
                calls.append({
                    "id": part["id"],
                    "type": "function",
                    "function": {"name": part["name"], "arguments": json.dumps(part["arguments"], ensure_ascii=False)},
                })
        msg = {"role": "assistant", "content": "".join(texts) if texts else None}
        if calls:
            msg["tool_calls"] = calls
        if thoughts:
            msg["reasoning_content"] = "\n".join(thoughts)
        p_tok = usage["prompt_tokens"]
        c_tok = usage["completion_tokens"]
        usage_out = {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok}
        if usage.get("cached_tokens"):
            usage_out["prompt_tokens_details"] = {"cached_tokens": usage["cached_tokens"]}
        return {
            "object": "chat.completion",
            "id": "chatcmpl-" + uuid.uuid4().hex,
            "created": int(time.time()),
            "model": canon["model"],
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": usage_out,
        }

    if client == "responses":
        output = []
        text_chunks = []
        for part in canon["parts"]:
            if part["type"] == "thinking":
                output.append({
                    "type": "reasoning",
                    "id": "rs_" + uuid.uuid4().hex,
                    "summary": [{"type": "summary_text", "text": part["text"]}],
                })
            elif part["type"] == "text":
                text_chunks.append(part["text"])
            elif part["type"] == "tool_call":
                output.append({
                    "type": "function_call",
                    "id": "fc_" + uuid.uuid4().hex,
                    "call_id": part["id"],
                    "name": part["name"],
                    "arguments": json.dumps(part["arguments"], ensure_ascii=False),
                    "status": "completed",
                })
        if text_chunks or not output:
            joined = "".join(text_chunks)
            output.insert(0, {
                "type": "message",
                "id": "msg_" + uuid.uuid4().hex,
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": joined, "annotations": []}],
            })
        p_tok = usage["prompt_tokens"]
        c_tok = usage["completion_tokens"]
        resp = {
            "id": "resp_" + uuid.uuid4().hex,
            "object": "response",
            "created_at": int(time.time()),
            "status": "incomplete" if finish == "length" else "completed",
            "model": canon["model"],
            "output": output,
            "output_text": "".join(text_chunks),
            "usage": {
                "input_tokens": p_tok,
                "output_tokens": c_tok,
                "total_tokens": p_tok + c_tok,
                "input_tokens_details": {"cached_tokens": usage.get("cached_tokens", 0)},
            },
        }
        if finish == "length":
            resp["incomplete_details"] = {"reason": "max_output_tokens"}
        return resp

    if client == "gemini":
        gem_parts = []
        for part in canon["parts"]:
            if part["type"] == "thinking":
                gem_parts.append({"text": part["text"], "thought": True})
            elif part["type"] == "text":
                gem_parts.append({"text": part["text"]})
            elif part["type"] == "tool_call":
                gem_parts.append({"functionCall": {"name": part["name"], "args": part["arguments"]}})
        gem_finish = "MAX_TOKENS" if finish == "length" else "STOP"
        p_tok = usage["prompt_tokens"]
        c_tok = usage["completion_tokens"]
        return {
            "candidates": [{
                "content": {"role": "model", "parts": gem_parts},
                "finishReason": gem_finish,
                "index": 0,
            }],
            "usageMetadata": {
                "promptTokenCount": p_tok,
                "candidatesTokenCount": c_tok,
                "cachedContentTokenCount": usage.get("cached_tokens", 0),
                "totalTokenCount": p_tok + c_tok,
            },
            "modelVersion": canon["model"],
        }
    raise Unsupported(f"unsupported client protocol: {client}")


def response_for(client, model, source, source_protocol=None):
    src_proto = source_protocol or _detect_source_protocol(source, client)
    canon = _response_to_canonical(src_proto, model, source)
    return _canonical_to_response(client, canon)


def event(kind, data):
    prefix = ("event: " + kind + "\n") if kind else ""
    return (prefix + "data: " + json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n\n").encode()


def sse(client, result, include_usage=False):
    """Encode complete translated output as legal stream events for a streaming client."""
    if client == "messages":
        start = result | {"content": [], "stop_reason": None, "stop_sequence": None,
                          "usage": result["usage"] | {"output_tokens": 0}}
        yield event("message_start", {"type": "message_start", "message": start})
        for index, block in enumerate(result["content"]):
            if block["type"] == "tool_use":
                empty = block | {"input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"], ensure_ascii=False)}
            elif block["type"] == "thinking":
                empty = {"type": "thinking", "thinking": ""}
                delta = {"type": "thinking_delta", "thinking": block["thinking"]}
            else:
                empty = {"type": "text", "text": ""}
                delta = {"type": "text_delta", "text": block["text"]}
            yield event("content_block_start", {"type": "content_block_start", "index": index, "content_block": empty})
            yield event("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})
            yield event("content_block_stop", {"type": "content_block_stop", "index": index})
        yield event("message_delta", {"type": "message_delta", "delta": {"stop_reason": result["stop_reason"],
                    "stop_sequence": result["stop_sequence"]}, "usage": {"output_tokens": result["usage"]["output_tokens"]}})
        yield event("message_stop", {"type": "message_stop"})
    elif client == "responses":
        yield event("response.created", {"type": "response.created", "response": result | {"status": "in_progress", "output": []}})
        for idx, item in enumerate(result.get("output", [])):
            yield event("response.output_item.added", {"type": "response.output_item.added", "output_index": idx, "item": item})
            if item.get("type") == "message":
                for c_idx, block in enumerate(item.get("content", [])):
                    if block.get("type") == "output_text" and block.get("text"):
                        yield event("response.output_text.delta", {
                            "type": "response.output_text.delta", "item_id": item["id"],
                            "output_index": idx, "content_index": c_idx, "delta": block["text"],
                        })
            elif item.get("type") == "function_call":
                yield event("response.function_call_arguments.delta", {
                    "type": "response.function_call_arguments.delta", "item_id": item["id"],
                    "output_index": idx, "delta": item.get("arguments", ""),
                })
            yield event("response.output_item.done", {"type": "response.output_item.done", "output_index": idx, "item": item})
        yield event("response.completed", {"type": "response.completed", "response": result})
    elif client == "gemini":
        yield event(None, result)
    else:
        base = {k: result[k] for k in ("id", "model", "created")} | {"object": "chat.completion.chunk"}
        choice = result["choices"][0]
        delta = choice["message"].copy()
        if "tool_calls" in delta:
            delta["tool_calls"] = [call | {"index": i} for i, call in enumerate(delta["tool_calls"])]
        yield event(None, base | {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
        yield event(None, base | {"choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]})
        if include_usage:
            yield event(None, base | {"choices": [], "usage": result["usage"]})
        yield b"data: [DONE]\n\n"


# ---------------------------------------------------------------------------
# Live Token Usage & Speed (TTFT / TPS) Extraction for Sync & Native SSE Streams
# ---------------------------------------------------------------------------

def _token_count(value):
    """Usage is optional provider metadata. Never coerce booleans or unbounded numbers."""
    if isinstance(value, str) and len(value) <= 10 and value.isascii() and value.isdigit():
        value = int(value)
    if type(value) is float and value.is_integer() and 0 <= value < 2**31:
        value = int(value)
    return value if type(value) is int and 0 <= value < 2**31 else None


def _usage_counts(protocol, result):
    """Missing or malformed counters must not overwrite earlier stream usage."""
    absent = (None, None, None)
    if not isinstance(result, dict):
        return absent
    if protocol == "gemini" or "usageMetadata" in result:
        meta = result.get("usageMetadata")
        if not isinstance(meta, dict):
            return absent
        return (_token_count(meta.get("promptTokenCount")), _token_count(meta.get("candidatesTokenCount")),
                _token_count(meta.get("cachedContentTokenCount")))
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return absent
    if protocol == "messages" or "input_tokens" in usage or "output_tokens" in usage:
        details = usage.get("input_tokens_details")
        cached = _token_count(usage.get("cache_read_input_tokens"))
        if cached is None and isinstance(details, dict):
            cached = _token_count(details.get("cached_tokens"))
        prompt = _token_count(usage.get("input_tokens"))
        if protocol == "messages" and prompt is not None:
            created = _token_count(usage.get("cache_creation_input_tokens"))
            prompt = _token_count(prompt + (created or 0) + (cached or 0))
        return prompt, _token_count(usage.get("output_tokens")), cached
    details = usage.get("prompt_tokens_details")
    prompt = _token_count(usage.get("prompt_tokens"))
    comp = _token_count(usage.get("completion_tokens"))
    cached = _token_count(details.get("cached_tokens")) if isinstance(details, dict) else None
    return prompt, comp, cached


def extract_usage_from_response(protocol, result):
    """Extract (prompt_tokens, completion_tokens, cached_tokens) from any supported response."""
    return tuple(value or 0 for value in _usage_counts(protocol, result))


# Only the parser for native SSE needs these bounds. A large, finite tool
# payload is common for editors and must not count as many deltas.
SSE_LINE_LIMIT = 16 * 1024 * 1024
_MAX_ACTIVE_TOOLS = 32


def _stream_index(value):
    return value if type(value) is int and 0 <= value < 2**31 else None


class _ToolArgumentRun:
    """Detect a short, exact period sustained across many independent events."""

    def __init__(self):
        self.tail = bytearray()
        self.period = b""
        self.size = self.events = 0
        self.whitespace = False
        self.last_event = None

    def add(self, text, event):
        raw = text.encode("utf-8", "replace")
        if self.period:
            width = len(self.period)
            phase = self.size % width
            expected = self.period[phase:] + self.period[:phase]
            blocks, rest = divmod(len(raw), width)
            if raw == expected * blocks + expected[:rest]:
                self.size += len(raw)
                if self.last_event != event and (self.whitespace or not text.isspace()):
                    self.events += 1
                    self.last_event = event
                if self.whitespace:
                    return self.size >= 128 * 1024 and self.events >= 1024
                return self.size >= 64 * 1024 and self.events >= 256
            self.period = b""
        # Sample at most 1 KiB per open call. Once a candidate period is
        # found, verify every subsequent byte regardless of delta sizes.
        self.tail.extend(raw[-1024:])
        if len(self.tail) >= 1024:
            sample = self.tail[-1024:]
            self.tail.clear()
            width = sample.find(sample[:256], 1, 384)
            if width > 0 and sample[width:] == sample[:-width]:
                self.period = bytes(sample[:width])
                self.whitespace = sample.decode("utf-8", "ignore").isspace()
                self.size = len(sample)
                self.events = 0
                self.last_event = event
        return False


class StreamUsageTracker:
    """Incrementally parse native SSE streams for live token usage, TTFT, and TPS."""

    def __init__(self, protocol, started_at, *, clock=None, observer=None):
        self._observer = observer
        self.terminal = False
        self.protocol = protocol
        self.started_at = started_at
        self._clock = clock or time.monotonic
        self._buf = bytearray()
        self._event = 0
        self._tools = {}
        self.abort_reason = None
        self.first_token_at = None
        self.last_token_at = None
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cached_tokens = 0
        self.failed = False

    def _mark_token(self, now):
        if self.first_token_at is None:
            self.first_token_at = now
        self.last_token_at = now

    def _abort(self, reason):
        self.abort_reason = reason
        self.failed = True
        self._buf.clear()
        self._tools.clear()

    def _argument(self, key, value):
        if self.abort_reason or None in key or not isinstance(value, str) or not value:
            return
        if key not in self._tools:
            if len(self._tools) >= _MAX_ACTIVE_TOOLS:
                return
            self._tools[key] = _ToolArgumentRun()
        if self._tools[key].add(value, self._event):
            self._abort("repeated_tool_arguments")

    def _track_tool_deltas(self, obj, kind):
        self._event += 1
        if self.protocol == "chat" and isinstance(obj.get("choices"), list):
            for pos, choice in enumerate(obj["choices"]):
                if not isinstance(choice, dict):
                    continue
                idx = _stream_index(choice.get("index", pos))
                delta = choice.get("delta")
                if isinstance(delta, dict) and idx is not None:
                    legacy = delta.get("function_call")
                    if isinstance(legacy, dict):
                        self._argument((idx, "legacy"), legacy.get("arguments"))
                    calls = delta.get("tool_calls")
                    if isinstance(calls, list):
                        for ordinal, call in enumerate(calls):
                            if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                                continue
                            slot = _stream_index(call.get("index", ordinal))
                            self._argument((idx, slot), call["function"].get("arguments"))
                if choice.get("finish_reason"):
                    for key in tuple(self._tools):
                        if key[0] == idx:
                            self._tools.pop(key)
        elif self.protocol == "messages":
            key = (_stream_index(obj.get("index", 0)),)
            delta = obj.get("delta")
            if kind in ("content_block_start", "content_block_stop"):
                self._tools.pop(key, None)
            elif kind == "content_block_delta" and isinstance(delta, dict) and delta.get("type") == "input_json_delta":
                self._argument(key, delta.get("partial_json"))
        elif self.protocol == "responses":
            item = obj.get("item_id")
            if "output_index" in obj:
                key = (_stream_index(obj["output_index"]),)
            elif isinstance(item, str) and 0 < len(item) <= 160:
                key = (item,)
            else:
                return
            if kind == "response.function_call_arguments.delta":
                self._argument(key, obj.get("delta"))
            elif kind in ("response.function_call_arguments.done", "response.output_item.done", "response.output_item.added"):
                self._tools.pop(key, None)

    def _handle_json(self, obj, now):
        if not isinstance(obj, dict):
            return
        etype = obj.get("type")
        if self._observer is not None:
            self._observer(obj)
        if ((self.protocol == "messages" and etype == "message_stop")
                or (self.protocol == "responses" and etype in ("response.completed", "response.incomplete", "response.failed"))
                or (self.protocol == "gemini" and isinstance(obj.get("candidates"), list) and any(
                    isinstance(c, dict) and c.get("finishReason") for c in obj["candidates"]))):
            self.terminal = True
        if etype in ("error", "response.failed") or obj.get("error"):
            # Keep only the outcome, never the provider's error message.
            self.failed = True
        self._update_counts(obj)
        self._track_tool_deltas(obj, etype)
        # OpenAI Chat streaming chunk
        if "choices" in obj and isinstance(obj["choices"], list):
            for ch in obj["choices"]:
                delta = ch.get("delta") if isinstance(ch, dict) else None
                if isinstance(delta, dict) and any(
                    delta.get(k) for k in ("content", "reasoning_content", "reasoning", "tool_calls")
                ):
                    self._mark_token(now)
                    break

        # Anthropic Messages SSE events
        if etype == "message_start" and isinstance(obj.get("message"), dict):
            self._update_counts(obj["message"])
        elif etype == "content_block_delta":
            self._mark_token(now)

        # OpenAI Responses SSE events
        if etype in ("response.output_text.delta", "response.function_call_arguments.delta"):
            self._mark_token(now)
        elif etype in ("response.completed", "response.incomplete", "response.failed"):
            self._update_counts(obj.get("response"))

        # Google Gemini SSE chunks
        if "candidates" in obj and isinstance(obj["candidates"], list):
            for cand in obj["candidates"]:
                content = cand.get("content") if isinstance(cand, dict) else None
                parts = content.get("parts") if isinstance(content, dict) else None
                if isinstance(parts, list) and parts:
                    self._mark_token(now)
                    break

    def _update_counts(self, obj):
        prompt, completion, cached = _usage_counts(self.protocol, obj)
        if prompt is not None:
            self.prompt_tokens = prompt
        if completion is not None:
            self.completion_tokens = completion
        if cached is not None:
            self.cached_tokens = cached

    def _process_line(self, line, now):
        stripped = line.strip()
        if stripped.startswith("event:") and stripped[6:].strip() in ("error", "response.failed"):
            self.failed = True
        if not stripped.startswith("data:"):
            return
        payload = stripped[5:].strip()
        if payload == "[DONE]" and self.protocol == "chat":
            self.terminal = True
        if not payload or payload == "[DONE]":
            return
        try:
            obj = json.loads(payload)
        except (ValueError, RecursionError):
            return
        self._handle_json(obj, now)

    def _flush_line(self, now):
        if self._buf:
            line = self._buf.decode("utf-8", "replace")
            self._buf.clear()
            self._process_line(line, now)

    def feed(self, chunk):
        if self.abort_reason:
            return
        now = self._clock()
        if not chunk:
            self._flush_line(now)
            return
        start = 0
        while start < len(chunk) and not self.abort_reason:
            newline = chunk.find(b"\n", start)
            stop = len(chunk) if newline < 0 else newline
            if len(self._buf) + stop - start > SSE_LINE_LIMIT:
                self._abort("event_line_too_long")
                return
            self._buf.extend(chunk[start:stop])
            if newline < 0:
                break
            self._flush_line(now)
            start = newline + 1

    def finish(self):
        now = self._clock()
        self._flush_line(now)
        self._tools.clear()
        latency_ms = max(0.0, (now - self.started_at) * 1000.0)
        ttft_ms = max(0.0, (self.first_token_at - self.started_at) * 1000.0) if self.first_token_at is not None else latency_ms
        tps = 0.0
        if self.completion_tokens > 0:
            gen_start = self.first_token_at if self.first_token_at is not None else self.started_at
            gen_s = max(now - gen_start, 0.001)
            tps = self.completion_tokens / gen_s
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "ttft_ms": round(ttft_ms, 2),
            "tps": round(tps, 2),
            "latency_ms": round(latency_ms, 2),
        }
