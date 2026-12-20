"""CSO live-chat API.

What the booking system's "Live Chat" page calls, server to server: the queue, claiming a chat, sending the CSO's messages to the
customer's WhatsApp, releasing / transferring / handing a chat back, and the CSO's availability. Mounted only with
``MENU_AGENT_CSO_HANDOFF`` on; every call carries the shared key and ``X-User-Role: cso`` (as Sales Managers).

The chats themselves are ``channels.whatsapp.cso.CsoDesk``; this package stays transport-only.

Public entry point: :func:`create_router`.
"""

from __future__ import annotations

from .router import create_router

__all__ = ["create_router"]
