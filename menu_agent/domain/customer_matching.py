"""rank ERP customer-lookup rows. Pure, no I/O.

Shared by the ``/match/customer`` endpoint and (later) the conversation engine, so the ranking
lives here rather than in the API layer — the same split as ``catalogue_matching`` for menu items.

Given the rows ERP returned for a name/email search, this: de-duplicates by ``CustID``, maps each
row's ``ContactType`` to ``PERSON``/``COMPANY`` and drops the ones that don't match what was asked,
scores a 0-100 ``confidence`` (exact email beats a fuzzy name, as in the menu-match guard), records
whether it matched on email, name or both, and returns the rows ranked highest first.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass

from menu_agent.integrations.erp.client import ErpCustomer

#: How similar a name must be (0-1 difflib ratio) to count as a strong name match (→ "both" with an email hit).
NAME_STRONG = 0.7
#: Confidence for an exact-email hit (no strong name). Email is a unique key, so it beats any name-only match.
EMAIL_CONFIDENCE = 97
#: A name-only match is capped below the email score, so an exact email always outranks even a perfect name.
NAME_ONLY_CAP = 95

# OPEN: ERP returns ContactType inconsistently across endpoints ("PERSON" on create,
# "Corporate" on SOLookup, unconfirmed on CustomerLookup). This alias table is pluggable until the real
# CustomerLookup values are confirmed; map raw -> PERSON/COMPANY, else None (unknown).
_CONTACT_TYPE_ALIASES: dict[str, str] = {
    "PERSON": "PERSON", "INDIVIDUAL": "PERSON", "P": "PERSON",
    "COMPANY": "COMPANY", "CORPORATE": "COMPANY", "ORGANISATION": "COMPANY", "ORGANIZATION": "COMPANY", "C": "COMPANY",
}


def map_contact_type(raw: str | None) -> str | None:
    """Raw ERP ``ContactType`` -> ``PERSON`` / ``COMPANY``, or None when the value is unknown."""
    return _CONTACT_TYPE_ALIASES.get((raw or "").strip().upper())


@dataclass(frozen=True)
class CustomerMatch:
    cust_id: str
    cust_name: str
    cust_email: str
    contact_type: str          # the mapped PERSON/COMPANY, or the raw value when unmapped (kept, see rank)
    confidence: int            # 0-100
    matched_on: str            # "email" | "name" | "both"
    record: dict[str, str]     # the ERP contact/address block for the response's customer{}


def _norm(value: str) -> str:
    return " ".join((value or "").split()).casefold()


def _email_equal(a: str, b: str) -> bool:
    return bool(a) and bool(b) and a.strip().casefold() == b.strip().casefold()


def _name_similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def _classify(customer: ErpCustomer, name: str, email: str) -> tuple[int, str]:
    """A row's (confidence, matched_on) against the searched name/email."""
    email_hit = _email_equal(customer.cust_email, email)
    name_sim = _name_similarity(customer.cust_name, name) if name else None
    if email_hit:
        if name_sim is not None and name_sim >= NAME_STRONG:
            return 100, "both"
        return EMAIL_CONFIDENCE, "email"
    if name_sim is not None:
        return min(round(name_sim * 100), NAME_ONLY_CAP), "name"
    return 0, "name"  # a row with no usable signal (should not occur: it came from one of the searches)


def rank(customers: list[ErpCustomer], name: str, email: str, contact_type: str,
         *, keep_unmapped_contact_type: bool = True) -> list[CustomerMatch]:
    """De-duplicate by ``CustID``, filter by ``contact_type``, score, and rank highest first.

    ``keep_unmapped_contact_type`` (default True while the ERP ``ContactType`` values are unconfirmed):
    a row whose type does not map to PERSON/COMPANY is kept (with its raw type) rather than silently
    dropped, so an incomplete alias table never hides a real match. Once the real values are confirmed,
    set this False to drop non-matching rows strictly, per the spec.
    """
    name, email = (name or "").strip(), (email or "").strip()
    wanted = contact_type.strip().upper()
    best: dict[str, CustomerMatch] = {}
    for customer in customers:
        cust_id = customer.cust_id.strip()
        if not cust_id:
            continue
        mapped = map_contact_type(customer.contact_type)
        if mapped is not None and mapped != wanted:
            continue  # a known, non-matching contact type: drop
        if mapped is None and not keep_unmapped_contact_type:
            continue
        confidence, matched_on = _classify(customer, name, email)
        match = CustomerMatch(
            cust_id=cust_id, cust_name=customer.cust_name, cust_email=customer.cust_email,
            contact_type=mapped or customer.contact_type, confidence=confidence, matched_on=matched_on,
            record=customer.record,
        )
        existing = best.get(cust_id)
        if existing is None or match.confidence > existing.confidence:
            best[cust_id] = match
    return sorted(best.values(), key=lambda m: m.confidence, reverse=True)
