"""Catalogue matching API.

A thin, stateless HTTP surface the booking system calls to check order items
against the approved catalogue. It reuses the Menu Agent's own exact matcher and
vector catalogue search, so a match here resolves to the same
``dbo.dev_erp_reference`` ``reference_code`` the conversation engine uses.

Unlike ``/chat`` this surface has no session and no cookie: one request in, one
verdict per item out. The call is accepted immediately (HTTP 202) and the result
is delivered to the caller's own callback endpoint, by an async design.

It is mounted only when ``MENU_AGENT_MATCH_API_KEY`` is set (see ``config``).

Public entry point: :func:`create_router`.
"""

from __future__ import annotations

from .config import enabled
from .router import create_router

__all__ = ["create_router", "enabled"]
