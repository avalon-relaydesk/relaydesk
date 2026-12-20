"""Thread-safe realtime Server-Sent Events (SSE) bus for Avalon / RelayDesk.

Provides both isolated per-Relay EventBus instances and a safe module-level
``publish(event_type, payload)`` entry point that fans out to active registered
Relay buses. Subscribers use bounded queues with non-blocking backpressure,
monotonic event IDs, keepalive heartbeat comments, and immediate teardown on
client disconnect or server shutdown so threads and queues never leak.
"""
from collections import deque
from datetime import datetime, timezone
import json
import re
import secrets
import threading
import time
import weakref


DEFAULT_HEARTBEAT_SECONDS = 15.0
DEFAULT_MAX_QUEUE_SIZE = 128
DEFAULT_MAX_HISTORY = 1024
OWNER_ONLY_PREFIXES = ("allowance.", "gateway.", "extensions.", "context.", "agent.", "edge.")

_STOP = object()
_SENSITIVE_KEYS = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "session_token",
    "auth_token",
    "bearer_token",
    "api_key",
    "x-api-key",
    "x-goog-api-key",
    "key",
    "secret",
    "app_secret",
    "client_secret",
    "password",
    "authorization",
    "cookie",
    "set-cookie",
    "private_key",
    "signing_key",
    "hmac_seed",
    "relaydesk_model_key",
})
_SENSITIVE_SUFFIXES = (
    "_token",
    "_secret",
    "_password",
    "_api_key",
    "-api-key",
    "_private_key",
)
_SECRET_RE = re.compile(
    r"(?i)(?:Bearer\s+[A-Za-z0-9_.-]{8,}|sk-[A-Za-z0-9_-]{12,}"
    r"|-----BEGIN [A-Z ]*(?:PRIVATE KEY|CERTIFICATE)-----[\s\S]*)"
)
_EVENT_TYPE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,63}$")


def _is_sensitive_key(key_str: str) -> bool:
    low = key_str.lower()
    if low in _SENSITIVE_KEYS:
        return True
    return low.endswith(_SENSITIVE_SUFFIXES)


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sanitize_event_payload(value, _depth=0):
    """Strip credentials and coerce values into JSON-safe structures."""
    if _depth > 8:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                continue
            cleaned[key_str] = sanitize_event_payload(v, _depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize_event_payload(item, _depth + 1) for item in value[:100]]
    if isinstance(value, str):
        return _SECRET_RE.sub("[REDACTED]", value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _SECRET_RE.sub("[REDACTED]", str(value))


def format_sse_event(event_type, data, *, event_id=None):
    """Format a single SSE event frame as UTF-8 bytes."""
    safe_type = event_type if isinstance(event_type, str) and _EVENT_TYPE_RE.fullmatch(event_type) else "message"
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    lines = []
    if event_id is not None:
        if isinstance(event_id, int) and not isinstance(event_id, bool):
            lines.append(f"id: {event_id}")
        else:
            clean_id = str(event_id).replace("\r", "").replace("\n", "").strip()
            if clean_id:
                lines.append(f"id: {clean_id}")
    lines.append(f"event: {safe_type}")
    for line in encoded.splitlines() or ["{}"]:
        lines.append(f"data: {line}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def format_sse_comment(comment="keepalive"):
    """Format an SSE keepalive comment line as UTF-8 bytes."""
    clean = str(comment).replace("\r", " ").replace("\n", " ").strip() or "keepalive"
    return f": {clean}\n\n".encode("utf-8")


def _parse_last_event_id(raw):
    """Parse `Last-Event-ID` supporting both bare integers and `<boot_id>:<seq>`."""
    if raw is None:
        return None, None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return None, raw if raw >= 0 else None
    text = str(raw).strip()
    if not text:
        return None, None
    if ":" in text:
        boot, _, seq_part = text.partition(":")
        try:
            seq = int(seq_part.strip())
        except ValueError:
            return None, None
        return (boot.strip() or None), (seq if seq >= 0 else None)
    try:
        seq = int(text)
    except ValueError:
        return None, None
    return None, (seq if seq >= 0 else None)


class Subscription:
    """Bounded subscriber handle supporting context-manager cleanup and SSE iteration."""

    def __init__(
        self,
        bus,
        sub_id,
        max_queue_size,
        *,
        event_types=None,
        actor=None,
        is_owner=False,
        session_hash=None,
        snapshot_seq=0,
        resync_reason=None,
    ):
        self._bus = bus
        self.id = sub_id
        self._max_queue_size = max(1, int(max_queue_size))
        self._q_lock = threading.Lock()
        self._cond = threading.Condition(self._q_lock)
        self._items = deque()
        self.event_types = frozenset(event_types) if event_types else None
        self.actor = actor
        self.is_owner = bool(is_owner)
        self.session_hash = session_hash
        self.snapshot_seq = int(snapshot_seq)
        self.resync_reason = resync_reason
        self._pending_resync_reason = resync_reason
        self.dropped = 0
        self._closed = threading.Event()

    @property
    def resync_required(self):
        with self._q_lock:
            return self._pending_resync_reason is not None

    @property
    def closed(self):
        return self._closed.is_set() or self._bus.closed

    def matches(self, record):
        event_type = record["event"]
        if record.get("owner_only") and not self.is_owner:
            return False
        if not self.is_owner and event_type.startswith(OWNER_ONLY_PREFIXES):
            return False
        actors = record.get("actors")
        if actors is not None:
            strict = bool(record.get("strict_actors")) or event_type.startswith("roundtable.")
            if strict or not self.is_owner:
                if not self.actor or self.actor not in actors:
                    return False
        if self.event_types is not None:
            if not any(
                event_type == pat or (pat.endswith(".*") and event_type.startswith(pat[:-1]))
                for pat in self.event_types
            ):
                return False
        return True

    def _enqueue(self, record):
        if self._closed.is_set():
            return
        with self._cond:
            if self._closed.is_set():
                return
            if len(self._items) >= self._max_queue_size:
                self._items.popleft()
                self.dropped += 1
                self._pending_resync_reason = "queue_overflow"
            self._items.append(record)
            self._cond.notify()

    def _wake_stop(self):
        with self._cond:
            self._items.append(_STOP)
            self._cond.notify_all()

    def consume_resync_reason(self):
        with self._q_lock:
            reason = self._pending_resync_reason
            self._pending_resync_reason = None
            return reason

    def get(self, timeout=None, *, stop_event=None):
        """Return next event dict, None on timeout, or None if closed."""
        if self.closed or (stop_event is not None and stop_event.is_set()):
            return None
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        with self._cond:
            while True:
                if self.closed or (stop_event is not None and stop_event.is_set()):
                    return None
                if self._items:
                    item = self._items.popleft()
                    if item is _STOP:
                        return None
                    return item
                if deadline is None:
                    wait = 0.25 if stop_event is not None else 0.5
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    wait = min(remaining, 0.25)
                self._cond.wait(timeout=wait)

    def iter_sse(self, *, heartbeat_seconds=None, stop_event=None):
        """Yield SSE event frames, resync notices, and periodic keepalive comments until closed."""
        interval = (
            self._bus.heartbeat_seconds
            if heartbeat_seconds is None
            else max(0.01, float(heartbeat_seconds))
        )
        last_activity = time.monotonic()
        try:
            while not self.closed and not (stop_event is not None and stop_event.is_set()):
                resync_reason = self.consume_resync_reason()
                if resync_reason:
                    last_activity = time.monotonic()
                    yield format_sse_event(
                        "stream.resync",
                        {
                            "type": "stream.resync",
                            "reason": resync_reason,
                            "boot_id": self._bus.boot_id,
                            "server_seq": self._bus.last_id,
                            "dropped": self.dropped,
                            "timestamp": _utc_now(),
                        },
                        event_id=None,
                    )
                elapsed = time.monotonic() - last_activity
                wait = max(0.01, interval - elapsed)
                event = self.get(timeout=wait, stop_event=stop_event)
                if self.closed or (stop_event is not None and stop_event.is_set()):
                    break
                if event is not None:
                    overflow_reason = self.consume_resync_reason()
                    if overflow_reason:
                        yield format_sse_event(
                            "stream.resync",
                            {
                                "type": "stream.resync",
                                "reason": overflow_reason,
                                "boot_id": self._bus.boot_id,
                                "server_seq": self._bus.last_id,
                                "dropped": self.dropped,
                                "timestamp": _utc_now(),
                            },
                            event_id=None,
                        )
                    last_activity = time.monotonic()
                    yield format_sse_event(event["event"], event["data"], event_id=event["id"])
                elif time.monotonic() - last_activity >= interval - 0.005:
                    last_activity = time.monotonic()
                    yield format_sse_comment(f"keepalive {int(time.time())}")
        finally:
            self.close()

    def close(self):
        if not self._closed.is_set():
            self._closed.set()
            self._bus.unsubscribe(self)
            self._wake_stop()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class EventBus:
    """Thread-safe bounded pub/sub event bus with strictly ordered monotonic event IDs."""

    def __init__(
        self,
        *,
        max_queue_size=DEFAULT_MAX_QUEUE_SIZE,
        max_history=DEFAULT_MAX_HISTORY,
        heartbeat_seconds=DEFAULT_HEARTBEAT_SECONDS,
    ):
        self.max_queue_size = max(1, int(max_queue_size))
        self.heartbeat_seconds = max(0.01, float(heartbeat_seconds))
        self.boot_id = secrets.token_hex(4)
        self._lock = threading.Lock()
        self._seq = 0
        self._next_sub_id = 0
        self._subscribers = {}
        self._history = deque(maxlen=max(0, int(max_history)))
        self._closed = threading.Event()

    @property
    def closed(self):
        return self._closed.is_set()

    @property
    def last_id(self):
        with self._lock:
            return self._seq

    def subscriber_count(self):
        with self._lock:
            return len(self._subscribers)

    def publish(self, event_type, payload=None, *, owner_only=False, actors=None, strict_actors=False):
        """Atomically assign monotonic ID, record in ring buffer, and enqueue to all matching subscribers."""
        if self._closed.is_set():
            return None
        safe_type = (
            event_type.strip()
            if isinstance(event_type, str) and _EVENT_TYPE_RE.fullmatch(event_type.strip())
            else "message"
        )
        safe_data = sanitize_event_payload({} if payload is None else payload)
        if not isinstance(safe_data, dict):
            safe_data = {"value": safe_data}
        actor_set = frozenset(actors) if actors is not None else None
        is_owner_only = bool(owner_only) or safe_type.startswith(OWNER_ONLY_PREFIXES)
        is_strict = bool(strict_actors) or safe_type.startswith("roundtable.")

        with self._lock:
            if self._closed.is_set():
                return None
            self._seq += 1
            event_id = self._seq
            ts = _utc_now()
            envelope = dict(safe_data)
            envelope.setdefault("type", safe_type)
            envelope.setdefault("timestamp", ts)
            record = {
                "id": event_id,
                "event": safe_type,
                "timestamp": ts,
                "data": envelope,
                "owner_only": is_owner_only,
                "actors": actor_set,
                "strict_actors": is_strict,
            }
            self._history.append(record)
            # Enqueue under the same lock so concurrent publishers never interleave out of ID order.
            for sub in self._subscribers.values():
                if sub.matches(record):
                    sub._enqueue(record)

        return {
            "id": record["id"],
            "event": record["event"],
            "timestamp": record["timestamp"],
            "data": record["data"],
        }

    def subscribe(
        self,
        *,
        last_event_id=None,
        event_types=None,
        actor=None,
        is_owner=True,
        session_hash=None,
    ):
        """Atomically replay missed events in order, detect gaps/restarts, and register the subscriber."""
        req_boot, cutoff = _parse_last_event_id(last_event_id)
        with self._lock:
            self._next_sub_id += 1
            sub_id = self._next_sub_id
            resync_reason = None
            replay = []
            if cutoff is not None:
                if req_boot is not None and req_boot != self.boot_id:
                    resync_reason = "server_restarted"
                elif cutoff > self._seq:
                    resync_reason = "cursor_ahead"
                else:
                    if self._history:
                        oldest_id = self._history[0]["id"]
                        if cutoff < oldest_id - 1:
                            resync_reason = "history_gap"
                    elif cutoff < self._seq:
                        resync_reason = "history_gap"
                    replay = [rec for rec in self._history if rec["id"] > cutoff]

            sub = Subscription(
                self,
                sub_id,
                self.max_queue_size,
                event_types=event_types,
                actor=actor,
                is_owner=is_owner,
                session_hash=session_hash,
                snapshot_seq=self._seq,
                resync_reason=resync_reason,
            )
            if self._closed.is_set():
                sub._closed.set()
                return sub
            # Enqueue replay BEFORE registering so live publishes can never overtake replayed history.
            for rec in replay:
                if sub.matches(rec):
                    sub._enqueue(rec)
            self._subscribers[sub_id] = sub
        return sub

    def unsubscribe(self, sub):
        with self._lock:
            self._subscribers.pop(sub.id, None)

    def close_actor(self, actor):
        """Force-close all active subscriptions belonging to `actor` (e.g. on revoke/archive)."""
        if not actor:
            return 0
        with self._lock:
            victims = [sub for sub in self._subscribers.values() if sub.actor == actor]
            for sub in victims:
                self._subscribers.pop(sub.id, None)
        for sub in victims:
            sub._closed.set()
            sub._wake_stop()
        return len(victims)

    def close_session(self, session_hash):
        """Force-close all active subscriptions bound to `session_hash` (e.g. on logout)."""
        if not session_hash:
            return 0
        with self._lock:
            victims = [sub for sub in self._subscribers.values() if sub.session_hash == session_hash]
            for sub in victims:
                self._subscribers.pop(sub.id, None)
        for sub in victims:
            sub._closed.set()
            sub._wake_stop()
        return len(victims)

    def close(self):
        """Close the bus and immediately wake all active subscribers."""
        self._closed.set()
        with self._lock:
            subscribers = list(self._subscribers.values())
            self._subscribers.clear()
        for sub in subscribers:
            sub._closed.set()
            sub._wake_stop()


# ---------------------------------------------------------------------------
# Global default bus + active Relay bus registry for cross-module publishers
# ---------------------------------------------------------------------------

_GLOBAL_LOCK = threading.Lock()
_DEFAULT_BUS = EventBus()
_REGISTERED_BUSES = weakref.WeakSet()


def default_bus():
    return _DEFAULT_BUS


def register_bus(bus):
    """Register a per-Relay EventBus so module-level publish() reaches its clients."""
    if isinstance(bus, EventBus) and bus is not _DEFAULT_BUS:
        with _GLOBAL_LOCK:
            _REGISTERED_BUSES.add(bus)


def unregister_bus(bus):
    """Remove a per-Relay EventBus from module-level fan-out."""
    with _GLOBAL_LOCK:
        _REGISTERED_BUSES.discard(bus)


def publish(event_type, payload=None, *, owner_only=False, actors=None, strict_actors=False, bus=None):
    """Publish to a specific EventBus or fan out to the default bus and active Relay buses."""
    if bus is not None:
        return bus.publish(
            event_type,
            payload,
            owner_only=owner_only,
            actors=actors,
            strict_actors=strict_actors,
        )
    result = _DEFAULT_BUS.publish(
        event_type,
        payload,
        owner_only=owner_only,
        actors=actors,
        strict_actors=strict_actors,
    )
    with _GLOBAL_LOCK:
        targets = list(_REGISTERED_BUSES)
    for target in targets:
        if not target.closed:
            target.publish(
                event_type,
                payload,
                owner_only=owner_only,
                actors=actors,
                strict_actors=strict_actors,
            )
    return result


def subscribe(*, last_event_id=None, event_types=None, actor=None, is_owner=True, bus=None):
    """Subscribe to the given EventBus or the global default EventBus."""
    target = bus if bus is not None else _DEFAULT_BUS
    return target.subscribe(
        last_event_id=last_event_id,
        event_types=event_types,
        actor=actor,
        is_owner=is_owner,
    )
