"""Shared-key authentication for the matching API.

The caller is another service (the booking system), not a browser, so there is
no session or cookie: it proves itself with a single shared key in the ``X-API-Key``
header, compared in constant time. A missing server-side key means the surface is
misconfigured (503), not open.
"""

from __future__ import annotations

import secrets

from fastapi import Header, HTTPException

from . import config


async def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Reject the request unless it carries the configured shared key."""
    configured = config.api_key()
    if not configured:
        # The router is only mounted when a key is set, so this is defence in depth.
        raise HTTPException(status_code=503, detail="Matching API is not configured.")
    if not x_api_key or not secrets.compare_digest(x_api_key, configured):
        raise HTTPException(status_code=401, detail="Invalid or missing API key.")
