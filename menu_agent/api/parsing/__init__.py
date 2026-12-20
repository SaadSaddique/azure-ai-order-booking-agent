"""Address parsing API.

A thin, stateless HTTP surface the booking system calls to split a Singapore
address string into its parts. It reuses the Menu Agent's own parser
(``split_address``), so the parts here are the ones the conversation engine reads.

Like the matching API it has no session and no cookie, but parsing is instant, so
the parts come straight back (HTTP 200): no callback. It is text only: no OneMap
lookup and no Singapore-only check.

It shares the matching API's key: callers send the same ``X-API-Key``, and it is
mounted only when ``MENU_AGENT_MATCH_API_KEY`` is set (see ``matching.config``).

Public entry point: :func:`create_router`.
"""

from __future__ import annotations

from .router import create_router

__all__ = ["create_router"]
