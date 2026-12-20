"""Answer contracts of the two recommendation calls: group choice and menu choice (moved here).

``GroupChoice`` and ``MenuChoice`` are sent to the API as strict JSON schemas; ``check_*`` and ``repair_*``
enforce the rules of ``prompts/group_choice.py`` and ``prompts/menu_choice.py`` that a schema cannot express.
Both calls share this file: they share their inputs and the budget and package rules. ``domain/menu_choice.py``
and ``domain/recommendation.py`` re-export the models.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal, TypedDict

from pydantic import Field, ValidationInfo, model_validator

from .base import Fix, Problem, StrictModel

MAX_GROUP_PICKS = 3

# every related menu is picked (no fixed number). MAX_PICKS only caps an answer; at most
# MAX_CLOSEST closest alternatives when nothing is related (prompts/rules.py MAX_CLOSEST_MENUS).
MAX_PICKS = 20
MAX_CLOSEST = 3
RELATED = frozenset({"budget", "eating_time", "occasion", "preferences"})  # a pick needs one of these

Fit = Literal["budget", "eating_time", "occasion", "preferences", "guest_count", "closest_alternative"]


class MenuPick(StrictModel):
    code: str = Field(max_length=100)       # a code from the offered menus
    fit: list[Fit] = Field(max_length=5)    # why it suits the customer


class MenuChoice(StrictModel):
    """Untrusted proposal; ``checked`` re-validates it against the offered menus."""

    picks: list[MenuPick] = Field(max_length=MAX_PICKS)
    festive_unavailable: bool  # a festive occasion, but no festive menu in this group

    @model_validator(mode="after")
    def _only_offered_menus(self, info: ValidationInfo) -> MenuChoice:
        """With ``context={"menus": {code: min_pax}, "guests": n}``: keep valid picks only."""
        context = info.context if isinstance(info.context, Mapping) else None
        if context is None:
            return self
        menus: Mapping[str, int | None] = context["menus"]
        guests: int | None = context.get("guests")
        kept: list[MenuPick] = []
        for pick in self.picks:
            if pick.code not in menus or any(pick.code == k.code for k in kept):
                continue  # invented or repeated
            minimum = menus[pick.code]
            if guests is not None and minimum is not None and guests < minimum:
                continue  # needs more guests than the customer has
            kept.append(pick)
        self.picks = kept[:MAX_PICKS]
        return self

    def checked(self, menus: Mapping[str, int | None], guests: int | None) -> MenuChoice:
        return MenuChoice.model_validate(self.model_dump(), context={"menus": menus, "guests": guests})


class GroupChoice(StrictModel):
    """Untrusted proposal; ``checked_groups`` keeps only groups that were offered."""

    picks: list[str] = Field(max_length=6)  # codes from the offered groups, best first


def checked_groups(choice: GroupChoice, offered: Iterable[str]) -> list[str]:
    allowed = set(offered)
    return [code for code in dict.fromkeys(choice.picks) if code in allowed][:MAX_GROUP_PICKS]


# --------------------------------------------------------------------------
# Inputs (the labelled parts the prompts receive)
# --------------------------------------------------------------------------

class MenuOffer(TypedDict, total=False):
    code: str
    name: str
    price: float | None
    min_guests: int | None
    items: int | None
    dishes: str


class MenuCustomer(TypedDict, total=False):
    occasion: str | None
    guests: int | str | None
    eating_time: str | None
    event_date: str | None
    budget_per_guest: str | None
    preferences: str


class MenuContext(TypedDict):
    menus: list[MenuOffer]
    customer: MenuCustomer
    guests: int | None


class GroupOffer(TypedDict, total=False):
    code: str
    name: str
    menus: str


class GroupContext(TypedDict):
    groups: list[GroupOffer]


# --------------------------------------------------------------------------
# Group choice: rules of prompts/group_choice.py
# --------------------------------------------------------------------------

def check_groups(answer: GroupChoice, context: GroupContext) -> list[Problem]:
    offered = [str(group.get("code")) for group in context["groups"]]
    problems, seen = [], set()
    for index, code in enumerate(answer.picks):
        if code not in offered:
            problems.append(Problem(f"picks[{index}]", "not_offered", f'"{code}" is not a code in <groups>.', Fix.DROP))
        elif code in seen:
            problems.append(Problem(f"picks[{index}]", "repeated", f'"{code}" is picked twice.', Fix.DROP))
        seen.add(code)
    valid = len(set(answer.picks) & set(offered))
    required = min(MAX_GROUP_PICKS, len(offered))
    if valid < required:
        problems.append(Problem("picks", "too_few_picks", f"picks has {valid} valid codes, but <groups> has "
                                f"{len(offered)}. Return exactly {required} codes from <groups>.", Fix.RETRY))
    return problems


def repair_groups(answer: GroupChoice, problems: list[Problem], context: GroupContext) -> GroupChoice:
    return GroupChoice(picks=checked_groups(answer, [str(group.get("code")) for group in context["groups"]]))


# --------------------------------------------------------------------------
# Menu choice: rules of prompts/menu_choice.py
# --------------------------------------------------------------------------

def _orderable(offer: MenuOffer, guests: int | None) -> bool:
    minimum = offer.get("min_guests")
    return guests is None or minimum is None or int(minimum) <= guests


def _record(offer: MenuOffer) -> dict:
    """The offer as a catalogue record, for ``domain.pricing``."""
    return {"price": offer.get("price"), "reference_label": offer.get("name") or "",
            "reference_code": offer.get("code") or "", "extra_attributes": {"minPax": str(offer.get("min_guests") or 1)}}


def _budget_problem(offer: MenuOffer, budget: Any) -> str | None:
    """Why "budget" is wrong for this menu, or None when it is right."""
    from ..domain import pricing

    if pricing.money(offer.get("price")) is None:
        return "budget_without_price"
    if pricing.is_package(_record(offer)):
        return "budget_on_package"
    price = float(offer["price"])
    if budget is not None and not (budget.low <= price <= budget.high if budget.low < budget.high else price <= budget.high):
        return "budget_outside"
    return None


def _festive(occasion: Any) -> bool:
    from ..prompts import rules

    text = str(occasion or "").lower()
    kind = next(kind for kind in rules.OCCASION_KINDS if kind.name == "festive")
    return any(word in text for word in kind.words)


def _budget(context: MenuContext) -> Any:
    from ..domain.budget import parse_budget

    value = context["customer"].get("budget_per_guest")
    return parse_budget(str(value)) if value else None


_BUDGET_WORDS = {"budget_without_price": "has no price", "budget_on_package": "is a package",
                 "budget_outside": "is not within the budget"}


def check_menus(answer: MenuChoice, context: MenuContext) -> list[Problem]:
    offers = {str(offer.get("code")): offer for offer in context["menus"]}
    guests, budget = context["guests"], _budget(context)
    problems: list[Problem] = []
    seen: set[str] = set()
    valid = 0
    for index, pick in enumerate(answer.picks):
        where, offer = f"picks[{index}]", offers.get(pick.code)
        if offer is None:
            problems.append(Problem(f"{where}.code", "not_offered", f'"{pick.code}" is not a code in <menus>.', Fix.DROP))
            continue
        if pick.code in seen:
            problems.append(Problem(f"{where}.code", "repeated", f'"{pick.code}" is picked twice.', Fix.DROP))
            continue
        seen.add(pick.code)
        if not _orderable(offer, guests):
            problems.append(Problem(f"{where}.code", "needs_more_guests",
                                    f'"{pick.code}" needs {offer.get("min_guests")} guests; the customer has {guests}.',
                                    Fix.DROP))
            continue
        valid += 1
        if not pick.fit:
            problems.append(Problem(f"{where}.fit", "no_fit", "fit is empty. Give at least one true fit code.",
                                    Fix.RETRY))
        if "budget" in pick.fit and (why := _budget_problem(offer, budget)):
            problems.append(Problem(f"{where}.fit", why, f'"budget" is wrong: "{pick.code}" {_BUDGET_WORDS[why]}.',
                                    Fix.REPAIR))
        if "closest_alternative" in pick.fit and len(set(pick.fit)) > 1:
            problems.append(Problem(f"{where}.fit", "closest_with_other_fits",
                                    "closest_alternative must be the only fit code.", Fix.REPAIR))
    for index, pick in enumerate(answer.picks):
        if pick.fit and not set(pick.fit) & (RELATED | {"closest_alternative"}):
            problems.append(Problem(f"picks[{index}].fit", "unrelated",
                                    f'"{pick.code}" has only guest_count: it is unrelated. Leave it out.', Fix.DROP))
    related = [p for p in answer.picks if set(p.fit) & RELATED]
    closest = [p for p in answer.picks if "closest_alternative" in p.fit]
    if related and closest:
        problems.append(Problem("picks", "closest_with_related",
                                "closest_alternative picks are only for when no menu is related; drop them.", Fix.DROP))
    if len(closest) > MAX_CLOSEST:
        problems.append(Problem("picks", "too_many_closest",
                                f"at most {MAX_CLOSEST} closest_alternative picks.", Fix.REPAIR))
    orderable = sum(1 for offer in context["menus"] if _orderable(offer, guests))
    if valid == 0 and orderable:
        problems.append(Problem("picks", "too_few_picks", f"picks has no valid menu, but {orderable} can be ordered. "
                                "Return every related menu, or the closest with closest_alternative.", Fix.RETRY))
    if answer.festive_unavailable and not _festive(context["customer"].get("occasion")):
        problems.append(Problem("festive_unavailable", "festive_flag_without_festive_occasion",
                                "festive_unavailable is true, but the occasion is not festive.", Fix.REPAIR))
    return problems


def repair_menus(answer: MenuChoice, problems: list[Problem], context: MenuContext) -> MenuChoice:
    """Drop invalid picks, remove wrong fit codes, and clear a wrong festive flag."""
    offers = {str(offer.get("code")): offer for offer in context["menus"]}
    guests, budget = context["guests"], _budget(context)
    kept: list[MenuPick] = []
    for pick in answer.picks:
        offer = offers.get(pick.code)
        if offer is None or any(k.code == pick.code for k in kept) or not _orderable(offer, guests):
            continue
        fits = [fit for fit in dict.fromkeys(pick.fit) if fit != "budget" or not _budget_problem(offer, budget)]
        if "closest_alternative" in fits:
            fits = ["closest_alternative"]
        # a pick with no related fit left is unrelated and dropped (never put a wrong "budget" back)
        if set(fits) & (RELATED | {"closest_alternative"}):
            kept.append(MenuPick(code=pick.code, fit=fits))
    if any(set(p.fit) & RELATED for p in kept):
        kept = [p for p in kept if "closest_alternative" not in p.fit]  # related menus exist: no closest ones
    else:
        kept = kept[:MAX_CLOSEST]
    festive = answer.festive_unavailable and _festive(context["customer"].get("occasion"))
    return MenuChoice(picks=kept[:MAX_PICKS], festive_unavailable=festive)
