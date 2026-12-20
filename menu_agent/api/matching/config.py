"""Runtime configuration for the catalogue matching API (read at call time).

The configuration contract (all optional unless noted), kept here so the matching
surface is self-contained rather than widening the global settings module:

* ``MENU_AGENT_MATCH_API_KEY``            the shared key callers send as ``X-API-Key``.
                                          REQUIRED: the API is mounted only when it is set.
* ``MENU_AGENT_MATCH_CALLBACK_URL``       the caller's callback endpoint we POST results to.
* ``MENU_AGENT_MATCH_CALLBACK_AUTH``      the value we send to authenticate to that callback.
* ``MENU_AGENT_MATCH_CALLBACK_AUTH_HEADER`` the header the value goes in (default ``Authorization``).
* ``MENU_AGENT_MATCH_CONFIDENCE``         accept a vector match at or above this 0-100 score (default ``80``).
* ``MENU_AGENT_MATCH_MARGIN``             a vector match must also beat the 2nd candidate by this many
                                          confidence points to auto-accept (default ``2``; ``0`` disables the
                                          check). Catches same-label "twins" that tie at margin 0.
* ``MENU_AGENT_MATCH_NAME_SIMILARITY``    a vector match's label must be at least this similar (0-1 difflib
                                          ratio) to the order text to auto-accept (default ``0.7``; ``0`` disables).
* ``MENU_AGENT_MATCH_TIMEOUT``            seconds for the callback POST (default ``10``).
* ``MENU_AGENT_MATCH_MAX_ITEMS``          most items accepted in one request (default ``100``).
* ``MENU_AGENT_MATCH_SUGGESTIONS``        how many "did you mean" candidates to return (default ``5``).
* ``MENU_AGENT_MATCH_CALLBACK_RETRIES``   extra attempts if the callback POST fails (default ``2``).

Secrets (the API key and the callback auth value) live in the environment only,
never in source, a log, or a fixture.
"""

from __future__ import annotations

import os

_DEFAULT_CONFIDENCE = 80
_DEFAULT_MARGIN = 2
_DEFAULT_NAME_SIMILARITY = 0.7
_DEFAULT_TIMEOUT = 10.0
_DEFAULT_MAX_ITEMS = 100
_DEFAULT_SUGGESTIONS = 5
_DEFAULT_RETRIES = 2


def api_key() -> str | None:
    """The configured shared API key, or ``None`` when the surface is disabled."""
    return (os.getenv("MENU_AGENT_MATCH_API_KEY") or "").strip() or None


def enabled() -> bool:
    """The matching API is mounted only when a shared key is configured."""
    return api_key() is not None


def callback_url() -> str | None:
    """Where results are POSTed, or ``None`` until the caller provides their endpoint."""
    return (os.getenv("MENU_AGENT_MATCH_CALLBACK_URL") or "").strip() or None


def callback_auth_header() -> str:
    """The header the callback auth value is sent in (default ``Authorization``)."""
    return (os.getenv("MENU_AGENT_MATCH_CALLBACK_AUTH_HEADER") or "Authorization").strip() or "Authorization"


def callback_auth_value() -> str | None:
    """The secret we send to the caller's callback, or ``None`` when it needs none."""
    return (os.getenv("MENU_AGENT_MATCH_CALLBACK_AUTH") or "").strip() or None


def _positive_int(name: str, default: int) -> int:
    try:
        value = int((os.getenv(name) or "").strip())
    except ValueError:
        return default
    return value if value > 0 else default


def confidence_threshold() -> int:
    """Accept a vector match at or above this 0-100 confidence (default 80)."""
    value = _positive_int("MENU_AGENT_MATCH_CONFIDENCE", _DEFAULT_CONFIDENCE)
    return min(value, 100)


def accept_margin() -> int:
    """Confidence points a vector match must beat the runner-up by to auto-accept (default 2; 0 disables).

    Necessary alongside the confidence threshold, not a replacement for it: it catches same-label
    "twins" (identical label, different code) whose top two candidates tie at margin 0.
    """
    try:
        value = int((os.getenv("MENU_AGENT_MATCH_MARGIN") or "").strip())
    except ValueError:
        return _DEFAULT_MARGIN
    return value if value >= 0 else _DEFAULT_MARGIN


def accept_name_similarity() -> float:
    """Least label-to-order-text similarity (0-1 difflib ratio) to auto-accept a vector match (default 0.7).

    Guards against a plausible-but-wrong neighbour that scores highly yet names a different item;
    ``0`` disables the check.
    """
    try:
        value = float((os.getenv("MENU_AGENT_MATCH_NAME_SIMILARITY") or "").strip())
    except ValueError:
        return _DEFAULT_NAME_SIMILARITY
    return min(max(value, 0.0), 1.0)


def timeout_seconds() -> float:
    """Seconds allowed for the callback POST (default 10)."""
    try:
        value = float((os.getenv("MENU_AGENT_MATCH_TIMEOUT") or "").strip())
    except ValueError:
        return _DEFAULT_TIMEOUT
    return value if value > 0 else _DEFAULT_TIMEOUT


def max_items() -> int:
    """Most items accepted in one request (default 100)."""
    return _positive_int("MENU_AGENT_MATCH_MAX_ITEMS", _DEFAULT_MAX_ITEMS)


def suggestion_count() -> int:
    """How many "did you mean" candidates to return per unmatched item (default 5)."""
    return _positive_int("MENU_AGENT_MATCH_SUGGESTIONS", _DEFAULT_SUGGESTIONS)


def callback_retries() -> int:
    """Extra attempts if the first callback POST fails (default 2)."""
    value = os.getenv("MENU_AGENT_MATCH_CALLBACK_RETRIES")
    if value is None or not value.strip():
        return _DEFAULT_RETRIES
    try:
        parsed = int(value.strip())
    except ValueError:
        return _DEFAULT_RETRIES
    return parsed if parsed >= 0 else _DEFAULT_RETRIES
