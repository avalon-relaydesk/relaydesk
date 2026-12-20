"""Detect recognizable private references before sharing project discussion material."""
import re

from .secret_patterns import COMBINED_SECRET_RE, SECRET_PATTERNS, iter_secret_matches, redact_secrets

# Superset of shared 2026 secret patterns plus RelayDesk internal private markers
# (UUIDs, short synthetic Bearer/sk- tokens, native/codex thread IDs, local paths).
_LEGACY_PRIVATE_EXTRAS = (
    r"(?i:\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b)"
    r"|(?i:(?:Bearer\s+|sk-)[A-Za-z0-9_.-]+)"
    r'|(?i:(?:app_secret|access_token|refresh_token|api_key|nativeThreadId|codexThreadId)["\s]*[:=]\s*\S+)'
)

PRIVATE_MATERIAL = re.compile(
    f"(?:{COMBINED_SECRET_RE.pattern})|{_LEGACY_PRIVATE_EXTRAS}"
)

__all__ = [
    "COMBINED_SECRET_RE",
    "PRIVATE_MATERIAL",
    "SECRET_PATTERNS",
    "iter_secret_matches",
    "redact_secrets",
]
