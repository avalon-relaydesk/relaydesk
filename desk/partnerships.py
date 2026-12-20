"""One reviewed, static sponsorship on the owner-only providers page.

No network requests, impression counters, routing configuration or payment SDKs.
Both the record and the exact landing page require a reviewed release.
"""
from datetime import datetime, timezone
import os
import re
import unicodedata

PLACEMENT = None
APPROVED_LINKS = frozenset()
_FIELDS = {"name", "message", "url", "starts", "ends"}
_LINK = re.compile(r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?:/[a-zA-Z0-9_-]+)*/?")


def _copy_ok(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit and value == value.strip()
            and all(not unicodedata.category(ch).startswith("C") and ch not in "<>" for ch in value))


def approved(record, links, now):
    """Use UTC days. The first instant of the end date is already out of scope."""
    if not isinstance(record, dict) or set(record) != _FIELDS:
        return None
    if not _copy_ok(record["name"], 40) or not _copy_ok(record["message"], 90):
        return None
    url = record["url"]
    if not isinstance(url, str) or len(url) > 180 or not _LINK.fullmatch(url) or url not in links:
        return None
    if any(not isinstance(record[k], str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", record[k])
           for k in ("starts", "ends")):
        return None
    try:
        start, end = (datetime.fromisoformat(record[k]).replace(tzinfo=timezone.utc) for k in ("starts", "ends"))
    except ValueError:
        return None
    if not start <= now < end or (end - start).days > 90:
        return None
    return {"name": record["name"], "message": record["message"], "url": url,
            "starts_at": int(start.timestamp()), "ends_at": int(end.timestamp())}


def snapshot(*, hide=False, now=None):
    """Do not return any commercial material in clean mode."""
    hidden = bool(hide) or os.getenv("AVALON_HIDE_SPONSORS", "").strip().lower() in {"1", "true", "yes", "on"}
    current = now or datetime.now(timezone.utc)
    return {"hidden": hidden, "placement": None if hidden else approved(PLACEMENT, APPROVED_LINKS, current)}
