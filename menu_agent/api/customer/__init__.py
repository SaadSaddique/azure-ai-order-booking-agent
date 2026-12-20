"""Customer-lookup API.

A thin, stateless HTTP surface the booking system calls to find an existing ERP customer
(by name and/or email) to attach an order to, instead of calling ERP ``CustomerLookup`` directly.
Synchronous (HTTP 200 with the ranked list; no callback), like ``/parse/address``, and it shares the
matching API's ``X-API-Key`` — mounted only when ``MENU_AGENT_MATCH_API_KEY`` is set.

The lookup + ranking is ``services.customer_lookup`` + ``domain.customer_matching``, reused by the
conversation engine, so this package stays transport-only.

Public entry point: :func:`create_router`.
"""

from __future__ import annotations

from .router import create_router

__all__ = ["create_router"]
