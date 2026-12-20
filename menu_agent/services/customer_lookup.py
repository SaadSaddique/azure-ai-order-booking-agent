"""find an existing ERP customer to attach an order to.

The orchestration both the ``/match/customer`` endpoint and the conversation engine use, so it lives
in ``services`` (not the API layer): call ERP ``CustomerLookup`` and rank the rows
(``domain.customer_matching``). The ERP client is injected, so tests and internal callers supply
their own.

Search order (per the spec):
1. Search with **both** name and email when both are given.
2. If that returns nothing, search each **individually, email first**.
3. If the email search already has a confident (exact-email) hit, skip the name search.
4. Combine, de-duplicate, filter by contact type, score, rank, and return the top ``MATCH_LIMIT``.

Owner tuning (confirmed against the live ERP demo): the name search is slow there
(a common surname returned ~16,700 rows in 11-24s), so it is **off by default** — only the email
search runs, and name-only matches are excluded — keeping every call sub-second and well within the
10s budget. Turn it on with ``MENU_AGENT_CUSTOMER_NAME_SEARCH=true`` once a faster instance is used.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from menu_agent.domain.customer_matching import CustomerMatch, rank
from menu_agent.integrations.erp.client import (
    ErpCustomer,
    ErpCustomerLookupClient,
)

DEFAULT_MATCH_LIMIT = 10


def match_limit() -> int:
    """``MENU_AGENT_CUSTOMER_MATCH_LIMIT``: most ranked matches returned (default 10)."""
    try:
        value = int((os.getenv("MENU_AGENT_CUSTOMER_MATCH_LIMIT") or "").strip())
    except ValueError:
        return DEFAULT_MATCH_LIMIT
    return value if value > 0 else DEFAULT_MATCH_LIMIT


def name_search_enabled() -> bool:
    """``MENU_AGENT_CUSTOMER_NAME_SEARCH``: run the (slow) name search and keep name-only matches.

    Off by default: only the email search runs, so a lookup stays within the caller's budget.
    """
    return os.getenv("MENU_AGENT_CUSTOMER_NAME_SEARCH", "").strip().lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class CustomerLookupResult:
    status: str                                   # "matched" | "no_match"
    message: str
    matches: list[CustomerMatch] = field(default_factory=list)


class CustomerLookupService:
    """Look up and rank existing ERP customers. Raises ``ErpUnavailable`` when ERP can't be asked."""

    def __init__(self, client: ErpCustomerLookupClient) -> None:
        self.client = client

    def lookup(self, name: str = "", email: str = "", contact_type: str = "PERSON") -> CustomerLookupResult:
        name, email = (name or "").strip(), (email or "").strip()
        with_name = name_search_enabled()
        rows = self._search(name, email, with_name)
        matches = rank(rows, name, email, contact_type)
        if not with_name:
            matches = [m for m in matches if m.matched_on != "name"]  # email/both only; name-only excluded
        matches = matches[:match_limit()]
        if matches:
            return CustomerLookupResult("matched", f"{len(matches)} matching customer(s).", matches)
        return CustomerLookupResult("no_match", "No matching ERP customer found.")

    def _search(self, name: str, email: str, with_name: bool) -> list[ErpCustomer]:
        """The ERP search. With the name search off (default) only the email search runs."""
        if not with_name:
            return self.client.lookup(email=email) if email else []
        if name and email:
            both = self.client.lookup(name, email)
            if both:
                return both
        email_rows = self.client.lookup(email=email) if email else []
        if email_rows and self._email_confident(email_rows, email):
            return email_rows  # a confident email hit: do not run the name search
        name_rows = self.client.lookup(name=name) if name else []
        return [*email_rows, *name_rows]

    @staticmethod
    def _email_confident(rows: list[ErpCustomer], email: str) -> bool:
        """An exact (case-insensitive) email match is confident enough to skip the name search."""
        target = email.strip().casefold()
        return any(row.cust_email.strip().casefold() == target for row in rows)
