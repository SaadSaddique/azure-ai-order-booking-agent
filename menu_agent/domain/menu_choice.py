"""Menu recommendation contract (recommendation phases 2-3).

When the customer opens a menu group, the model picks every related menu of that group (before, up to three) for the customer (``MenuChoice``, schema-enforced by structured output). The model only proposes: the
picks are validated again with the menus that were actually offered (Pydantic validation
context), so a pick can never be a menu that is not in the group, not public, or that needs
more guests than the customer has. The customer-facing reason is written from the ``fit``
codes, never from model prose.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..contracts.recommendation import (  # noqa: F401 - re-exported
    MAX_PICKS,
    Fit,
    MenuChoice,
    MenuPick,
)

# one wording, "suits your …", shown under every suggested menu
_FIT_WORDS = {"budget": "suits your budget", "eating_time": "suits your eating time",
              "occasion": "suits your occasion", "preferences": "suits your preferences",
              "guest_count": "suits your guest count",
              "closest_alternative": "closest match"}


def reason(pick: MenuPick) -> str:
    """"suits your budget · suits your eating time" (fixed wording per fit code)."""
    return " · ".join(dict.fromkeys(_FIT_WORDS[f] for f in pick.fit))


def picked_records(choice: MenuChoice, menus: list[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], str]]:
    by_code = {str(m.get("reference_code")): m for m in menus}
    return [(by_code[p.code], reason(p)) for p in choice.picks if p.code in by_code]


ABOVE_BUDGET = "just above your budget"


def budget_order(picks: list[tuple[Mapping[str, Any], str]], orderable: list[Mapping[str, Any]],
                 budget: Any) -> list[tuple[Mapping[str, Any], str]]:
    """with a budget, the menus at the next price above it come first (a $16 budget:
    the $17 menus, added from the group when the model did not pick them), then the picks within the budget,
    closest to it first, then the other picks in the model's order. ``orderable``: the group's menus for the
    guest count. Packages and menus without a price are never placed by price."""
    from . import pricing
    from .recommendation import price

    if budget is None or not picks:
        return picks

    def per_guest(menu: Mapping[str, Any]) -> float | None:
        amount = price(menu)
        return None if amount is None or amount <= 0 or pricing.is_package(menu) else amount

    above = [p for p in (per_guest(m) for m in orderable) if p is not None and p > budget.high]
    next_price = min(above) if above else None
    reasons = {str(menu.get("reference_code")): why for menu, why in picks}
    first = [(menu, " · ".join(dict.fromkeys(w for w in (ABOVE_BUDGET, reasons.get(str(menu.get("reference_code"))))
                                                if w)))
             for menu in orderable if next_price is not None and per_guest(menu) == next_price]
    placed = {str(menu.get("reference_code")) for menu, _ in first}
    within = sorted((pick for pick in picks if str(pick[0].get("reference_code")) not in placed
                     and (amount := per_guest(pick[0])) is not None and amount <= budget.high),
                    key=lambda pick: -(per_guest(pick[0]) or 0))
    placed |= {str(menu.get("reference_code")) for menu, _ in within}
    rest = [pick for pick in picks if str(pick[0].get("reference_code")) not in placed]
    return first + within + rest
