"""Explicit, per-browser GitHub App actions. Never use relay/operator credentials."""
from dataclasses import dataclass, field
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import math
import os
import re
import secrets
import threading
import time
from urllib.parse import urlencode

from .public_text import PRIVATE_MATERIAL
from .store import Fault, string

_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
_REPO = re.compile(_OWNER + r"/[A-Za-z0-9_.-]{1,100}")
_CONTACT = re.compile(
    r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}|\b1[3-9]\d{9}\b|(?:\b[a-zA-Z]:[/\\]|/(?:Users|home|root)/)"
    r"|(?:\b(?:password|secret|token|cookie|authorization)\s*[:=]|\b(?:10|127|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.)"
    r"|[\x00-\x08\x0b-\x1f\ud800-\udfff]", re.I
)
_DEVICE = "/login/device/code"
_EXCHANGE = "/login/oauth/access_token"


def _github(method, path, fields=None, token=None):
    """TLS to fixed endpoints only. No redirects, caller-controlled hosts or raw diagnostics."""
    auth = path in (_DEVICE, _EXCHANGE)
    headers = {"Accept": "application/json", "User-Agent": "Avalon-RelayDesk"}
    if auth:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(fields).encode("ascii")
    else:
        headers.update({"Authorization": "Bearer " + token, "X-GitHub-Api-Version": "2026-03-10",
                        "Accept": "application/vnd.github+json", "Content-Type": "application/json"})
        body = json.dumps(fields).encode() if fields is not None else b""
    conn = HTTPSConnection("github.com" if auth else "api.github.com", timeout=5)
    try:
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        raw = response.read(256 * 1024 + 1)
        if not 200 <= response.status < 300:
            raise Fault(502, "github_refused")
        if len(raw) > 256 * 1024:
            raise Fault(502, "github_response")
        value = json.loads(raw) if raw else {}
        if not isinstance(value, dict):
            raise Fault(502, "github_response")
        return response.status, value
    except (HTTPException, OSError, ValueError, RecursionError):
        raise Fault(502, "github_unavailable") from None
    finally:
        conn.close()


def _feedback(data):
    kind = data.get("kind")
    if kind not in ("bug", "idea", "plugin"):
        raise Fault(400, "invalid_feedback")
    title = string(data, "title", limit=90)
    body = string(data, "body", limit=3000)
    if "\n" in title or any(PRIVATE_MATERIAL.search(s) or _CONTACT.search(s) for s in (title, body)):
        raise Fault(400, "private_content")
    return {"title": f"[{kind}] {title}", "body": body}


@dataclass
class _Session:
    deadline: float
    nonce: str = field(default_factory=lambda: secrets.token_urlsafe(20), repr=False)
    code: str = field(default="", repr=False)
    token: str = field(default="", repr=False)
    login: str = ""
    interval: int = 5
    next_poll: float = 0
    starred: bool = False
    submitted: bool = False
    issues: dict = field(default_factory=dict, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


class Community:
    """An opt-in GitHub integration with no background work and no credential files."""

    def __init__(self):
        slug = os.environ.get("AVALON_COMMUNITY_REPO", "").strip()
        client = os.environ.get("AVALON_COMMUNITY_CLIENT_ID", "").strip()
        self.repo = slug if _REPO.fullmatch(slug) and slug.split("/")[1] not in {".", ".."} else ""
        self.advisories = bool(self.repo and os.environ.get("AVALON_COMMUNITY_PRIVATE_REPORTING") == "1")
        self.client = client if self.repo and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{9,63}", client) else ""
        self._sessions = {}
        self._lock = threading.Lock()

    def prune(self):
        now = time.monotonic()
        with self._lock:
            for key in [k for k, item in self._sessions.items() if item.deadline <= now]:
                del self._sessions[key]

    def _get(self, session):
        self.prune()
        with self._lock:
            return self._sessions.get(session)

    def close(self):
        with self._lock:
            self._sessions.clear()

    def forget(self, session):
        with self._lock:
            self._sessions.pop(session, None)

    def profile(self, session):
        entry = self._get(session)
        return {"repo": self.repo, "direct": bool(self.client and session), "advisories": self.advisories,
                "login": entry.login if entry else "",
                "nonce": entry.nonce if entry and entry.login else "",
                "starred": bool(entry and entry.starred)}

    def _begin(self, session):
        with self._lock:
            if session in self._sessions or len(self._sessions) >= 32:
                raise Fault(409, "already_connecting")
            item = _Session(time.monotonic() + 30)
            self._sessions[session] = item
        try:
            _, info = _github("POST", _DEVICE, {"client_id": self.client})
            code = info.get("device_code")
            visible = info.get("user_code")
            ttl, interval = info.get("expires_in"), info.get("interval")
            if (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", code)
                    or not isinstance(visible, str) or not re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", visible)
                    or info.get("verification_uri") != "https://github.com/login/device"
                    or type(ttl) is not int or not 1 <= ttl <= 3600
                    or type(interval) is not int or not 1 <= interval <= 120):
                raise Fault(502, "github_response")
            item.code = code
            item.deadline = time.monotonic() + min(ttl, 900)
            item.interval = max(interval, 5)
            item.next_poll = time.monotonic() + item.interval
            return {"code": visible, "nonce": item.nonce, "wait": item.interval}
        except Exception:
            with self._lock:
                if self._sessions.get(session) is item:
                    del self._sessions[session]
            raise

    def _poll(self, session, item):
        if item.login:
            return self.profile(session)
        left = item.next_poll - time.monotonic()
        if left > 0:
            return {"wait": math.ceil(left)}
        item.next_poll = time.monotonic() + item.interval
        _, info = _github("POST", _EXCHANGE, {"client_id": self.client, "device_code": item.code,
                                              "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        if info.get("error") in ("authorization_pending", "slow_down"):
            if info["error"] == "slow_down":
                item.interval += 5
                if type(info.get("interval")) is int:
                    item.interval = max(item.interval, info["interval"])
            item.next_poll = time.monotonic() + item.interval
            return {"wait": item.interval}
        token = info.get("access_token")
        if not isinstance(token, str) or not re.fullmatch(r"ghu_[A-Za-z0-9_.-]{12,512}", token):
            self.forget(session)
            raise Fault(403, "github_denied")
        _, user = _github("GET", "/user", token=token)
        login = user.get("login")
        if not isinstance(login, str) or not re.fullmatch(_OWNER, login):
            raise Fault(502, "github_response")
        item.token, item.login, item.code = token, login, ""
        item.deadline = time.monotonic() + 900
        return self.profile(session)

    def action(self, session, action, data):
        if not self.client or not session or data.get("repo") != self.repo:
            raise Fault(403, "community_disabled")
        item = self._get(session)
        if action == "connect" and set(data) == {"repo"}:
            return self._begin(session)
        if action == "cancel" and set(data) == {"repo"}:
            self.forget(session)
            return {"ok": True}
        if not item or data.get("nonce") != item.nonce:
            raise Fault(409, "session_changed")
        if not item.lock.acquire(blocking=False):
            raise Fault(409, "busy")
        try:
            if self._get(session) is not item:
                raise Fault(409, "session_changed")
            if action == "poll" and set(data) == {"repo", "nonce"}:
                return self._poll(session, item)
            if not item.token or data.get("login") != item.login or data.get("confirm") != action:
                raise Fault(403, "confirmation_required")
            base = {"repo", "nonce", "login", "confirm"}
            if action == "star" and set(data) == base:
                if not item.starred:
                    status, _ = _github("PUT", f"/user/starred/{self.repo}", token=item.token)
                    if status != 204:
                        raise Fault(502, "github_response")
                    item.starred = True
                return {"starred": True}
            if action == "issue" and set(data) == base | {"title", "body", "kind"}:
                feedback = _feedback(data)
                digest = sha256(json.dumps(feedback).encode()).digest()
                if digest in item.issues:
                    return {"number": item.issues[digest]}
                # Never replay a POST if its result is ambiguous. Re-authorize after checking Issues.
                if item.submitted:
                    raise Fault(409, "check_issues")
                item.submitted = True
                status, issue = _github("POST", f"/repos/{self.repo}/issues", feedback, token=item.token)
                number = issue.get("number")
                if status != 201 or type(number) is not int or number < 1:
                    raise Fault(502, "check_issues")
                item.issues[digest] = number
                item.submitted = False
                return {"number": number}
            raise Fault(400, "invalid_action")
        finally:
            item.lock.release()
