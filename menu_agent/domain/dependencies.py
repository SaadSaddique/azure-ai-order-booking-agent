"""Dependent-field invalidation rules (one place for every dependency)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Asked only for DELIVERY (field_specs) and shown as "Not applicable" for
# SELF_COLLECT by the legacy review. ``special_instruction`` is deliberately
# excluded: whether it is generic or delivery-only is a configurable decision.
DELIVERY_ONLY_FIELDS: tuple[str, ...] = (
    "delivery_address",
    "delivery_postal_code",
    "delivery_attention",
    "delivery_phone",
    "lift_available",
    "parking_available",
    "setup_required",
)

def invalidate_for_fulfilment(
    state: dict[str, Any], previous_delivery_type: str | None
) -> list[str]:
    """Clear delivery-only data when the fulfilment mode changes. Returns cleared fields."""
    current = state.get("delivery_type")
    if previous_delivery_type in (None, current):
        return []
    cleared = []
    for field in DELIVERY_ONLY_FIELDS:
        if state.get(field) is not None:
            cleared.append(field)
        state[field] = None
    state["skipped_fields"] = [
        field for field in (state.get("skipped_fields") or []) if field not in DELIVERY_ONLY_FIELDS
    ]
    return cleared


def clear_menu_selection(state: dict[str, Any]) -> None:
    """A menu change invalidates the dishes and recommendation state chosen under it. Add-ons are kept: they do
    not depend on the menu (every add-on is offered with every menu)."""
    state.update(menu=None, menu_record=None, dishes=[], catalogue_reconfirmation_required=False,
                 menu_recommendations=[], recommendation_status=None, recommendation_query=None,
                 recommendation_seen=[])


def clear_group_selection(state: dict[str, Any]) -> None:
    """A menu-group change invalidates the menu and everything under it."""
    state.update(menu_group=None, menu_group_record=None)
    clear_menu_selection(state)


def unskip(state: dict[str, Any], field: str) -> None:
    state["skipped_fields"] = [
        skipped for skipped in (state.get("skipped_fields") or []) if skipped != field
    ]


# --------------------------------------------------------------------------
# every dependency rule in one call
# --------------------------------------------------------------------------

# The fulfilment date and time mean different things for delivery and
# self-collection (delivery start vs collection time), so a switch re-asks them.
FULFILMENT_TIMING_FIELDS: tuple[str, ...] = ("delivery_date", "delivery_time_from")


def apply_dependencies(state: dict[str, Any], before: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Clear values that an edit made stale. Returns (cleared fields, customer notes).

    * fulfilment type changed  -> delivery-only fields and the fulfilment date/time are cleared and re-asked;
    * event date changed       -> a delivery/collection date after the new event date is cleared and re-asked;
    * guest count changed      -> no catalogue dependency is applied (no approved rule; P6-D5).
    Catalogue revalidation happens at review (``revalidate_catalogue``).
    """
    from .validators import (
        value_problem,  # local: validators has no dependency on this module
    )

    cleared: list[str] = []
    notes: list[str] = []
    previous_type = before.get("delivery_type")
    if previous_type not in (None, state.get("delivery_type")):
        cleared += invalidate_for_fulfilment(state, previous_type)
        timing = [f for f in FULFILMENT_TIMING_FIELDS if state.get(f) not in (None, "")]
        for field in FULFILMENT_TIMING_FIELDS:
            state[field] = None
            unskip(state, field)
        cleared += timing
        if cleared:
            word = "self-collection" if state.get("delivery_type") == "SELF_COLLECT" else "delivery"
            notes.append(f"Since this is now {word}, I've cleared the earlier delivery/collection details "
                         "and will ask for what's needed.")
    if (before.get("event_date") != state.get("event_date") and state.get("delivery_date") not in (None, "")
            and value_problem("delivery_date", state["delivery_date"], state)):
        cleared.append("delivery_date")
        state["delivery_date"] = None
        unskip(state, "delivery_date")
        notes.append("The delivery/collection date no longer fits the new event date, so I'll ask for it again.")
    # a delivery address that was the billing address follows a billing address change
    same = (before.get("billing_address") not in (None, "")
            and before.get("delivery_address") == before.get("billing_address")
            and before.get("delivery_postal_code") == before.get("billing_postal_code"))
    followed = False
    for field, source in (("delivery_address", "billing_address"), ("delivery_postal_code", "billing_postal_code")):
        if same and state.get(source) not in (None, "") and state.get(source) != before.get(source) \
                and state.get(field) == before.get(field):
            state[field] = state[source]
            followed = True
    if followed:
        notes.append("Your delivery address was the same as the billing address, so I've updated it too.")
    if before.get("occasion") != state.get("occasion") and state.get("dish_suggestions"):
        # Suggestions are ranked with the occasion; a new occasion gets fresh ones (latest-run #27).
        state["dish_suggestions"] = []
        state["dish_suggestions_seen"] = []
    state["unknown_fields"] = [f for f in (state.get("unknown_fields") or []) if state.get(f) in (None, "")]
    return list(dict.fromkeys(cleared)), notes
