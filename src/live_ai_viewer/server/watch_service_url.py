"""Transport policy shared by private model settings, discovery, and inference."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

import httpx

_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
# No user info, escaped host, IPv6 zone identifier, bracket suffix, or empty port.
_AUTHORITY = re.compile(r"(?:\[[a-fA-F0-9:.]+\]|[^:@%\[\]]+)(?::[0-9]+)?")


class HttpsRequired(ValueError):
    """A previously supported cleartext remote destination is not safe to use."""


def service_url(value: str) -> httpx.URL:
    """Accept HTTP only for explicitly named loopback, never based on DNS or a prefix."""
    if (not isinstance(value, str) or not value.isprintable()
            or any(c.isspace() or c in "?#\\" for c in value)):
        raise ValueError("invalid url")
    try:
        parts = urlsplit(value)
        if (parts.scheme not in {"https", "http"} or not parts.hostname
                or not _AUTHORITY.fullmatch(parts.netloc) or parts.port == 0):
            raise ValueError
        wire = httpx.URL(value)
        local = parts.hostname in _LOOPBACK
        if local != (wire.raw_host.decode("ascii") in _LOOPBACK):
            # Do not let wire normalization change the transport/proxy decision.
            raise ValueError
    except (ValueError, httpx.InvalidURL):
        raise ValueError("invalid url") from None
    if wire.scheme == "http" and not local:
        raise HttpsRequired("https_required")
    return wire


def is_loopback_url(value: str | httpx.URL) -> bool:
    # A predicate for already-validated destinations, not a substitute for validation.
    try:
        return service_url(str(value)).raw_host.decode("ascii") in _LOOPBACK
    except ValueError:
        return False
