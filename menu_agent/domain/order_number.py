"""the Menu Agent's own order number, sent to the booking system as
``source_order_no`` and used later to ask it for the order's status.

``MA-YYMMDD-XXXX``: "MA" says the order came from the Menu Agent, the date is the Singapore confirmation date,
and four random characters make it unique across machines (the older ``MA-LOCAL-000001`` restarted at 1 in every
database, so two machines could send the same number). The characters leave out 0, O, 1 and I, which are easy to
mix up when a number is read aloud or typed back. The database's unique index on the number is the final check;
the caller draws a new number if it is ever taken.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

PREFIX = "MA"
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # 32 characters: no 0, O, 1 or I
CODE_LENGTH = 4
SINGAPORE = timezone(timedelta(hours=8))


def new_order_number(now: datetime | None = None, choice: Callable[[str], str] = secrets.choice) -> str:
    """A new order number, for example ``MA-261208-7KQ4``."""
    day = (now or datetime.now(SINGAPORE)).astimezone(SINGAPORE)
    code = "".join(choice(ALPHABET) for _ in range(CODE_LENGTH))
    return f"{PREFIX}-{day:%y%m%d}-{code}"
