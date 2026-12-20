"""MCP server for the booking hand-off (local, stdio): lets an AI client check and resend hand-offs.

The automatic send on every confirmed order is unchanged (``BookingHandoff.send``, called by the chatbot); this
server only reads the same hand-off records and can resend a SKIPPED or FAILED one. It never writes anything of its
own: the only thing it can send is what was already recorded for a confirmed order (the intake JSON).

An AI client starts it itself; register this command (absolute paths) in the MCP client's settings::

    <Menu_Agent>/menu_venv/bin/python -m menu_agent.integrations.booking_handoff.mcp_server     (working directory: <Menu_Agent>)

Tools: list_handoffs, handoff_status, show_handoff (read only) and resend_handoff (sends; ask first).

stdio transport: the client talks to it over stdin/stdout, so nothing here may print to stdout (logs go to
stderr). It reads the same ``.env`` and ``data/booking_handoff_outbox.db`` as the server and the CLI.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from . import BookingHandoff, email_body
from .outbox import HandoffRecord

MAX_LIST = 100
INSTRUCTIONS = (
    "Booking hand-off of the Menu Agent. Every confirmed order is sent automatically to the Booking "
    "Order Agent's intake API as JSON; these tools check that hand-off and resend it when it was SKIPPED or FAILED. "
    "Statuses: SENT, PENDING (sending), SKIPPED (HANDOFF_ENABLED was off), FAILED (see last_error). "
    "Ask the user before calling resend_handoff."
)


def _summary(record: HandoffRecord) -> dict[str, Any]:
    return {"reference": record.booking_reference, "status": record.status, "attempts": record.attempts,
            "last_error": record.last_error, "created_at": record.created_at, "updated_at": record.updated_at,
            "sent_at": record.sent_at, "method": record.method, "intake_id": record.response_ref}


def build_server(handoff: BookingHandoff) -> MCPServer:
    server = MCPServer("select-booking-handoff", instructions=INSTRUCTIONS)
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @server.tool(annotations=read_only)
    def list_handoffs(limit: int = 20) -> list[dict[str, Any]]:
        """The latest hand-offs (newest first): reference, status, attempts and last error."""
        return [_summary(record) for record in handoff.outbox.recent(max(1, min(limit, MAX_LIST)))]

    @server.tool(annotations=read_only)
    def handoff_status(reference: str) -> dict[str, Any]:
        """Whether a confirmed order (e.g. MA-000024) was sent to the booking system."""
        record = handoff.outbox.get(reference.strip())
        if record is None:
            return {"reference": reference, "status": "NOT_FOUND",
                    "note": "No hand-off record: the order is not confirmed, or was confirmed before the hand-off "
                            "existed."}
        return _summary(record)

    @server.tool(annotations=read_only)
    def show_handoff(reference: str) -> dict[str, Any]:
        """What was recorded for a confirmed order: the intake JSON, the email as readable text, and its status."""
        record = handoff.outbox.get(reference.strip())
        if record is None:
            return {"reference": reference, "status": "NOT_FOUND"}
        return {**_summary(record), "intake_json": record.payload, "subject": record.subject,
                "body": email_body.text_view(record.body)}

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                             open_world_hint=True))
    def resend_handoff(reference: str) -> dict[str, Any]:
        """Send a SKIPPED or FAILED hand-off again. A SENT one is never sent twice. Needs HANDOFF_ENABLED=true.
        Ask the user to confirm first: it sends the order to the booking system."""
        reference = reference.strip()
        try:
            status = handoff.resend(reference)
        except KeyError:
            return {"reference": reference, "status": "NOT_FOUND"}
        record = handoff.outbox.get(reference)
        result = _summary(record) if record else {"reference": reference}
        if status == "SKIPPED":
            result["note"] = "Not sent: HANDOFF_ENABLED is off in .env."
        return {**result, "status": status}

    return server


def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[3] / ".env", override=True)
    build_server(BookingHandoff.from_env()).run()  # stdio


if __name__ == "__main__":
    main()
