"""Check or resend hand-offs from the command line (run from ``Menu_Agent/``):

    menu_venv/bin/python -m menu_agent.integrations.booking_handoff status                   # latest hand-offs
    menu_venv/bin/python -m menu_agent.integrations.booking_handoff show MA-261208-7KQ4      # one order: status and the intake JSON
    menu_venv/bin/python -m menu_agent.integrations.booking_handoff email MA-261208-7KQ4     # one order: the email (as text)
    menu_venv/bin/python -m menu_agent.integrations.booking_handoff resend MA-261208-7KQ4    # send a SKIPPED or FAILED one (switch must be on)
    menu_venv/bin/python -m menu_agent.integrations.booking_handoff booking MA-261208-7KQ4   # ask the booking system where it stands
"""

from __future__ import annotations

import sys
from pathlib import Path

from dotenv import load_dotenv

from . import BookingHandoff, email_body


def main(argv: list[str]) -> int:
    load_dotenv(Path(__file__).resolve().parents[3] / ".env", override=True)
    handoff = BookingHandoff.from_env()
    command, *rest = argv or ["status"]
    if command == "status":
        for record in handoff.outbox.recent():
            print(f"{record.booking_reference:<20} {record.status:<8} tries={record.attempts} "
                  f"{record.updated_at}  {record.last_error or ''}")
        return 0
    if command in {"show", "email", "resend", "booking"} and rest:
        record = handoff.outbox.get(rest[0])
        if record is None:
            print(f"No hand-off for {rest[0]}.")
            return 1
        if command in {"show", "email"}:
            print(f"Status: {record.status}  tries={record.attempts}  method={record.method or '-'}  "
                  f"intake ID={record.response_ref or '-'}  stored as={record.booking_order_no or '-'}  "
                  f"outcome={record.booking_outcome or '-'}  error={record.last_error or '-'}\n")
            if command == "show":
                print(record.payload or "No intake JSON recorded for this order (confirmed before intake JSON was recorded).")
            else:
                print(f"Subject: {record.subject}\n\n{email_body.text_view(record.body)}")
            return 0
        if command == "booking":
            if not handoff.settings.status_api_key:
                print("BOOKING_STATUS_API_KEY is not set in .env.")
                return 1
            print(f"{rest[0]}: {handoff.booking_status(rest[0]) or 'unknown (not sent, or the lookup failed)'}")
            return 0
        print(f"{rest[0]}: {handoff.resend(rest[0])}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
