"""Masking of credentials in text before it reaches logs or terminal output."""

import re
from collections.abc import Iterable

MASK = "***"

# scheme://user:password@host -> scheme://user:***@host
_URL_PASSWORD = re.compile(
    r"(?P<prefix>\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s:/@]*:)(?P<password>[^\s@/]+)(?=@)"
)
# password=..., token=..., api_key=... in query strings or key=value text
_KEY_VALUE = re.compile(
    r"(?P<key>\b(?:password|passwd|pwd|secret|token|access_token|api_key|apikey)\b\s*[=:]\s*)"
    r"(?P<value>[^\s&,;]+)",
    re.IGNORECASE,
)

SENSITIVE_KEY_PARTS = ("password", "passwd", "secret", "token", "api_key", "apikey")


def redact_url(url: str) -> str:
    """Mask the password component of a URL, keeping scheme, user, host and path."""
    return _URL_PASSWORD.sub(rf"\g<prefix>{MASK}", url)


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Mask URL passwords, ``key=value`` credentials and any explicitly known secret values."""
    # Longest first, so a full connection string is masked before its password substring.
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, MASK)
    text = _URL_PASSWORD.sub(rf"\g<prefix>{MASK}", text)
    return _KEY_VALUE.sub(rf"\g<key>{MASK}", text)


def is_sensitive_key(key: str) -> bool:
    """True for field names that should never have their values logged."""
    lowered = key.lower()
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)
