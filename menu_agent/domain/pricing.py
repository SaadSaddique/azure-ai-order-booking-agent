"""Estimated order price (rules; GST and add-ons). Python only: the model never
sees or makes a price.

Rules (decisions):

* A normal menu is priced per guest (``price``).
* A package menu (``price`` of at least $100 and a minimum of 1 guest, or "PARTY SET" / "BUNDLE" /
  "GRAZING" in its name) is priced per guest as ``price ÷ minPax`` when its minimum is above 1; with a
  minimum of 1 it has no per-guest price yet ("price on request") and is left out of the total.
* Guests up to the menu's minimum (``minPax``) pay the menu price; each guest above it pays
  ``addPaxPrice`` (the menu price when that is missing or 0).
* A chosen premium dish (extra charge ``addPrice``) adds that charge per guest.
* An add-on is priced per item: ``price × quantity``. An add-on without a price is "price on request" and is
  left out of the total.
* A menu without a price is left out of the total ("price on request"); premium dishes and add-ons still count.
* a delivery to a venue without a lift adds a surcharge (``MENU_AGENT_NO_LIFT_SURCHARGE``,
  $80 before GST by default). It is not in the subtotal (the items only, as the booking system sums its lines); it is
  sent as ``extra_delivery_charge``. Self-collection never has it.
* a delivery order adds its menu's delivery fee (``deliveryFee``); a menu without one
  adds $0 and the booking team decides the fee. Self-collection has no delivery fee. Sent as ``delivery_charge``.
* ("All buffet menu is at $80+ delivery and mini, bento packed meal is at $40+, exclude
  self collection"): these kinds of menu have a fixed delivery fee in place of the menu's own, before GST: a buffet
  $80 (``MENU_AGENT_BUFFET_DELIVERY_FEE``), a mini buffet, bento or packed meal $40
  (``MENU_AGENT_SMALL_DELIVERY_FEE``; 0 = the menu's own fee). A menu is one by its group or a word in its name:
  ``MENU_AGENT_SMALL_FEE_GROUPS`` (MINI_TAKEAWAY, BENTO, PACKED_MEAL) and ``MENU_AGENT_SMALL_FEE_WORDS`` (mini, bento,
  packed meal), checked first so a mini buffet is $40; ``MENU_AGENT_BUFFET_FEE_GROUPS`` (BUFFET) and
  ``MENU_AGENT_BUFFET_FEE_WORDS`` (buffet). Other menus keep. The no-lift surcharge still applies.
* GST (``MENU_AGENT_GST_RATE``, 9% by default) is added to the subtotal, the delivery fee and the surcharge: catalogue prices are
  before GST, and a customer's budget is compared with prices before GST.

Money is ``Decimal``; line totals, the subtotal and GST are rounded to cents.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from ..config.settings import gst_rate
from . import validators
from .recommendation import attributes, min_pax

CENT = Decimal("0.01")
PACKAGE_FROM = Decimal(100)
PACKAGE_WORDS = ("PARTY SET", "PARTY_SET", "BUNDLE", "GRAZING")
MAX_ADDON_QUANTITY = 999


@dataclass(frozen=True)
class Line:
    kind: str           # "MENU", "DISH" or "ADDON" (the booking line type)
    code: str
    label: str
    quantity: int       # guests (MENU, DISH) or items (ADDON)
    unit_price: Decimal
    total: Decimal
    detail: str = ""    # e.g. "$17.50 × 25 guests + $16.50 × 17 more guests"


@dataclass(frozen=True)
class Estimate:
    guests: int
    lines: tuple[Line, ...]          # priced lines only (menu, each premium dish, each priced add-on)
    subtotal: Decimal                # the priced lines
    gst: Decimal                     # on the subtotal, the delivery fee and the surcharge
    total: Decimal                   # subtotal + delivery fee + surcharge + GST
    menu_priced: bool                # False: the menu itself is "price on request" and not in the total
    unpriced_addons: tuple[str, ...] = ()   # add-ons chosen without a price ("price on request")
    no_lift_surcharge: Decimal = Decimal(0)  # a delivery to a venue without a lift
    delivery_fee: Decimal | None = None      # the menu's delivery fee (0: the team decides); None: no delivery

    @property
    def menu_line(self) -> Line | None:
        return next((line for line in self.lines if line.kind == "MENU"), None)

    @property
    def premium_lines(self) -> tuple[Line, ...]:
        return tuple(line for line in self.lines if line.kind == "DISH")

    @property
    def addon_lines(self) -> tuple[Line, ...]:
        return tuple(line for line in self.lines if line.kind == "ADDON")

    @property
    def premium_per_guest(self) -> Decimal:
        return sum((line.unit_price for line in self.premium_lines), Decimal(0))

    @property
    def premium_total(self) -> Decimal:
        return sum((line.total for line in self.premium_lines), Decimal(0))


def money(value: Any) -> Decimal | None:
    """A positive amount, or None (missing, 0, "NULL" or not a number)."""
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and amount > 0 else None


def cents(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def gst_fraction() -> Decimal:
    try:
        rate = Decimal(gst_rate())
    except (InvalidOperation, ValueError):
        return Decimal("0.09")
    return rate if rate.is_finite() and rate >= 0 else Decimal("0.09")


def gst_percent() -> str:
    """"9%" (no trailing zeros)."""
    return f"{(gst_fraction() * 100).normalize():f}%"


def _guests(draft: Mapping[str, Any]) -> int | None:
    try:
        count = int(str(draft.get("packs_count")))
    except (TypeError, ValueError):
        return None
    return count if count > 0 else None


def is_package(menu: Mapping[str, Any]) -> bool:
    price = money(menu.get("price"))
    if price is None or price < PACKAGE_FROM:
        return False
    name = f"{menu.get('source_label') or menu.get('reference_label') or ''} {menu.get('reference_code') or ''}".upper()
    return (min_pax(menu) or 1) <= 1 or any(word in name for word in PACKAGE_WORDS)


def per_guest_price(menu: Mapping[str, Any]) -> Decimal | None:
    """The menu's price for one guest, or None when it has none yet ("price on request")."""
    price = money(menu.get("price"))
    if price is None:
        return None
    if is_package(menu):
        minimum = min_pax(menu) or 1
        return price / minimum if minimum > 1 else None
    return price


def budget_price(menu: Mapping[str, Any], guests: Any) -> Decimal | None:
    """the menu's price per guest, as compared with the budget. A set without a
    per-guest price (a party set: $430 per set) counts as its price divided by the guests ($430 / 15 = $28.67);
    other menus use their per-guest price. None: no price, or a set before the guests are known."""
    per_guest = per_guest_price(menu)
    if per_guest is not None:
        return per_guest if per_guest > 0 else None
    price = money(menu.get("price"))
    if price is None or price <= 0 or not is_package(menu):
        return None
    count = _guests({"packs_count": guests})
    return cents(price / count) if count else None


def premium_charge(dish: Mapping[str, Any]) -> Decimal | None:
    """A premium dish's extra charge per guest (``addPrice``), or None for a dish included in the menu."""
    return money(attributes(dish).get("addPrice"))


def addon_price(addon: Mapping[str, Any]) -> Decimal | None:
    """An add-on's price per item, or None ("price on request")."""
    return money(addon.get("price"))


def addon_min_quantity(addon: Mapping[str, Any]) -> int:
    """The add-on's minimum quantity (``minQty``); 1 when none is set."""
    try:
        minimum = int(Decimal(str(attributes(addon).get("minQty") or 0)))
    except (InvalidOperation, ValueError):
        minimum = 0
    return max(minimum, 1)


def addon_quantity(addon: Mapping[str, Any]) -> int:
    try:
        return max(int(str(addon.get("quantity"))), 0)
    except (TypeError, ValueError):
        return 0


def _menu_line(menu: Mapping[str, Any], guests: int) -> Line | None:
    base = per_guest_price(menu)
    if base is None:
        return None
    minimum = max(min_pax(menu) or 1, 1)
    extra = base if is_package(menu) else (money(attributes(menu).get("addPaxPrice")) or base)
    first, more = min(guests, minimum), max(guests - minimum, 0)
    total = cents(base * first + extra * more)
    if more and extra != base:
        detail = f"{show(base)} × {first} guests + {show(extra)} × {more} more guests"
    else:
        detail = f"{show(base)} × {guests} guests"
    return Line("MENU", str(menu.get("reference_code") or ""), str(menu.get("reference_label") or ""),
                guests, base, total, detail)


def _dish_lines(dishes: list[Any], guests: int) -> list[Line]:
    lines = []
    for dish in dishes:
        if not isinstance(dish, Mapping):
            continue
        charge = premium_charge(dish)
        if charge is None:
            continue
        lines.append(Line("DISH", str(dish.get("reference_code") or ""), str(dish.get("reference_label") or ""),
                          guests, charge, cents(charge * guests), f"+{show(charge)} × {guests} guests"))
    return lines


def _addon_lines(addons: list[Any]) -> tuple[list[Line], list[str]]:
    lines, unpriced = [], []
    for addon in addons:
        if not isinstance(addon, Mapping):
            continue
        quantity = addon_quantity(addon)
        if quantity <= 0:
            continue
        name = str(addon.get("reference_label") or addon.get("reference_code") or "")
        price = addon_price(addon)
        if price is None:
            unpriced.append(f"{name} × {quantity}")
            continue
        lines.append(Line("ADDON", str(addon.get("reference_code") or ""), name, quantity, price,
                          cents(price * quantity), f"{show(price)} × {quantity}"))
    return lines, unpriced


def estimate(draft: Mapping[str, Any]) -> Estimate | None:
    """The estimate for the chosen menu, dishes, add-ons and guests; None until a menu and the guest count are
    known."""
    menu, guests = draft.get("menu_record"), _guests(draft)
    if not isinstance(menu, Mapping) or not menu or guests is None:
        return None
    menu_line = _menu_line(menu, guests)
    addon_lines, unpriced = _addon_lines(list(draft.get("addons") or []))
    lines = ([menu_line] if menu_line else []) + _dish_lines(list(draft.get("dishes") or []), guests) + addon_lines
    subtotal = cents(sum((line.total for line in lines), Decimal(0)))
    surcharge = no_lift_surcharge(draft)
    fee = delivery_fee(draft)
    gst = cents((subtotal + (fee or 0) + surcharge) * gst_fraction())
    return Estimate(guests, tuple(lines), subtotal, gst, subtotal + (fee or 0) + surcharge + gst,
                    menu_line is not None, tuple(unpriced), surcharge, fee)


def _listed(name: str, default: str) -> tuple[str, ...]:
    raw = os.getenv(name)
    return tuple(part.strip().lower() for part in (default if raw is None else raw).split(",") if part.strip())


def _menu_is(menu: Mapping[str, Any], groups: str, words: str, defaults: tuple[str, str]) -> bool:
    if str(menu.get("parent_code") or "").lower() in _listed(groups, defaults[0]):
        return True
    text = " ".join(str(menu.get(key) or "") for key in ("reference_label", "reference_label_2"))
    name = re.sub(r"[_\W]+", " ", text).lower()  # "MINI_BUFFET_A" -> "mini buffet a"
    return any(re.search(rf"\b{re.escape(word)}\b", name) for word in _listed(words, defaults[1]))


def fixed_delivery_fee(menu: Mapping[str, Any] | None) -> Decimal | None:
    """the fixed delivery fee for this kind of menu (a mini buffet, bento or packed meal
    $40, else a buffet $80), or None: the menu's own fee."""
    if not isinstance(menu, Mapping) or not menu:
        return None
    rules = validators.policy()
    if _menu_is(menu, "MENU_AGENT_SMALL_FEE_GROUPS", "MENU_AGENT_SMALL_FEE_WORDS",
                ("MINI_TAKEAWAY,BENTO,PACKED_MEAL", "mini,bento,packed meal")):
        fee = money(rules.small_delivery_fee)
    elif _menu_is(menu, "MENU_AGENT_BUFFET_FEE_GROUPS", "MENU_AGENT_BUFFET_FEE_WORDS", ("BUFFET", "buffet")):
        fee = money(rules.buffet_delivery_fee)
    else:
        return None
    return fee if fee and fee > 0 else None


def delivery_fee(draft: Mapping[str, Any]) -> Decimal | None:
    """the chosen menu's delivery fee for a delivery order; 0 when the menu has none (the
    booking team decides it). a buffet, mini buffet, bento or packed meal has its fixed fee instead. None: not
    a delivery (self-collection, or not chosen yet)."""
    if draft.get("delivery_type") != "DELIVERY":
        return None
    menu = draft.get("menu_record")
    fixed = fixed_delivery_fee(menu if isinstance(menu, Mapping) else None)
    if fixed is not None:
        return cents(fixed)
    fee = money(attributes(menu).get("deliveryFee")) if isinstance(menu, Mapping) else None
    return cents(fee) if fee and fee > 0 else Decimal(0)


def no_lift_surcharge(draft: Mapping[str, Any]) -> Decimal:
    """the surcharge for a delivery whose venue has no lift (the answer "No"); 0 for
    self-collection, a lift, or no answer yet."""
    lift = draft.get("lift_available")
    if draft.get("delivery_type") != "DELIVERY" or lift is None or lift != 0:  # False (or a stored 0): no lift
        return Decimal(0)
    return cents(money(validators.policy().no_lift_surcharge) or Decimal(0))


def show(amount: Decimal) -> str:
    """$1,050.00 (two decimals, thousands separated)."""
    return f"${cents(amount):,.2f}"
