"""Validate route references and describe completed group selections without request data."""

import re
import time


_GROUP_ALIAS = re.compile(r"group/[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DECISION_LIMIT = 32


class Decision:
    """Per-request scratch data. Never attach it to the payload or plugin context."""

    def __init__(self, name, group, protocol, streaming):
        self.started = time.monotonic()
        self.name = name
        self.protocol = protocol
        self.streaming = streaming
        self.reasons = dict.fromkeys(group["members"], "unchecked")
        self.stage = "plugin"
        self.position = 0
        self.attempts = 0
        self.native = ""
        self.usage_owner = "none"
        self.usage_id = self.usage_status = self.prompt_tokens = self.completion_tokens = 0

    def record_usage(self, usage):
        # Capture only ledger fields, before the notification hooks can change anything.
        source = usage["alias"]
        if source == self.name:
            self.usage_owner = "group"
        elif self.reasons.get(source) == "selected":
            self.usage_owner = "member"
        else:
            self.usage_owner = "other"
        self.usage_id = usage["id"]
        self.usage_status = usage["status"]
        self.prompt_tokens = usage["prompt_tokens"]
        self.completion_tokens = usage["completion_tokens"]

    def finish(self):
        # A translated response can be fully billed before delivery is interrupted.
        status = 499 if self.stage == "disconnected" else self.usage_status
        return {
            "group": self.name,
            "at_ms": int(time.time() * 1000),
            "duration_ms": max(0, round((time.monotonic() - self.started) * 1000)),
            "protocol": self.protocol,
            "stream": self.streaming,
            "native": self.native,
            "reasons": list(self.reasons.values()),
            "position": self.position,
            "attempts": self.attempts,
            "status": status,
            "result": "success" if status == 200 else self.stage,
            "usage_owner": self.usage_owner,
            "usage_id": self.usage_id,
            "usage_status": self.usage_status,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }


_PROTOCOLS = ("chat", "messages", "responses", "gemini")
_REASONS = ("unchecked", "denied", "disabled", "paused", "rewrite", "rule_pause", "rule_redirect",
            "eligible", "native_first", "native_required", "selected", "order", "rotate")
_RESULTS = ("success", "plugin", "denied", "paused", "redirect", "rule_pause", "no_member",
            "native_required", "budget", "no_target", "prepare", "upstream", "stream", "stream_error", "disconnected")
_COUNTS = ("at_ms", "duration_ms", "position", "attempts", "status", "usage_id", "usage_status",
           "prompt_tokens", "completion_tokens")


def public_decisions(rows, groups):
    """Only forward known fields. Resolve member names from this same runtime snapshot."""
    if not isinstance(rows, list):
        return []
    accepted = []
    for row in rows[:DECISION_LIMIT]:
        if not isinstance(row, dict):
            continue
        name = row.get("group")
        group = groups.get(name) if isinstance(name, str) and _GROUP_ALIAS.fullmatch(name) else None
        members = group.get("members") if isinstance(group, dict) else None
        reasons = row.get("reasons")
        if (not isinstance(members, list) or not 2 <= len(members) <= 16
                or not isinstance(reasons, list) or len(reasons) != len(members)
                or any(reason not in _REASONS for reason in reasons)
                or row.get("protocol") not in (*_PROTOCOLS, "count")
                or row.get("native") not in (*_PROTOCOLS, "")
                or not isinstance(row.get("stream"), bool)
                or row.get("result") not in _RESULTS
                or row.get("usage_owner") not in ("group", "member", "other", "none")
                or any(type(row.get(k)) is not int or not 0 <= row[k] < 2**53 for k in _COUNTS)):
            continue
        accepted.append({k: row[k] for k in (*_COUNTS, "group", "protocol", "stream", "native",
                                              "reasons", "result", "usage_owner")})
    return accepted


def validate(groups, models):
    """Return normalized route groups. Existing ordinary group/... aliases stay ordinary."""
    if not isinstance(groups, dict) or len(groups) > 32 or not isinstance(models, dict):
        raise ValueError("route_groups must be an object with at most 32 entries")
    result = {}
    for name, group in groups.items():
        if not isinstance(name, str) or not _GROUP_ALIAS.fullmatch(name) or name in models:
            raise ValueError("invalid or conflicting route group alias")
        if not isinstance(group, dict) or group.keys() - {"members", "strategy", "paused"}:
            raise ValueError("invalid route group fields")
        members = group.get("members")
        strategy = group.get("strategy", "order")
        paused = group.get("paused", False)
        if strategy not in ("order", "rotate") or not isinstance(paused, bool):
            raise ValueError("invalid route group strategy or paused flag")
        if not isinstance(members, list) or not 2 <= len(members) <= 16:
            raise ValueError("route groups require 2 to 16 members")
        seen = set()
        for member in members:
            if (not isinstance(member, str) or not member or member.startswith("auto/")
                    or member in groups or member in seen or not isinstance(models.get(member), dict)):
                raise ValueError("route group members must be distinct explicit model aliases")
            if strategy == "rotate" and models[member].get("stays") == "strict":
                raise ValueError("strict session affinity requires an ordered route group")
            seen.add(member)
        result[name] = {"members": list(members), "strategy": strategy, "paused": paused}
    return result


def validate_plugin_targets(groups, plugins):
    """Limits and request headers run after selection and see only the final route."""
    if not groups:
        return
    for plugin in plugins:
        if not isinstance(plugin, dict) or plugin.get("enabled") is False:
            continue
        kind = plugin.get("type") or plugin.get("name")
        if kind == "rate_limit":
            aliases = plugin.get("per_alias")
        elif kind == "header_inject":
            aliases = plugin.get("aliases")
        else:
            continue
        if isinstance(aliases, (dict, list)) and any(isinstance(a, str) and a in groups for a in aliases):
            raise ValueError(f"{kind} requires member routes, not route group aliases")
