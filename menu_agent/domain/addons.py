"""Add-ons: items priced per item, chosen with a quantity after the dishes.

Owner decisions: every active add-on is offered, seasonal ones included (no menu-specific eligibility list
yet); an add-on without a price is "price on request". The add-on categories are the add-on menus
(``CNY_ADD_ON``, ``SIDE_ORDER``…); the items are the active ``PACKAGE_ADDON`` rows under them.

Pure functions: matching the customer's words (or the model's references) to approved add-on records and
applying quantities. Every add-on that can be chosen comes from the catalogue list loaded for the turn.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from . import pricing
from .catalogue import identity, label, norm, original_label

ADDONS_OFFERED = "addons_offered"   # draft key: the add-on question was asked once after the dishes

_NO_ADDONS = re.compile(
    r"^\s*(?:no|nope|nah|no\s+thanks?(?:\s+you)?|no\s+need|not\s+now|skip|none|nothing|no\s+add[\s-]?ons?"
    r"|without\s+add[\s-]?ons?|that'?s\s+(?:all|it|everything)|all\s+done|i'?m\s+done|we'?re\s+done|done"
    r"|finish(?:ed)?|review(?:\s+my\s+order)?|continue|proceed"
    # "Confirm" at the add-on step finishes it and shows the review (with its Confirm), not "not found"
    r"|confirm(?:\s+(?:my\s+|the\s+)?order)?|place\s+(?:my\s+|the\s+)?order)"
    r"(?:\s*[,.!\-–—]*\s*(?:thanks?(?:\s+you)?|please|review\s+my\s+order|no\s+add[\s-]?ons?))*[\s.!]*$",
    re.IGNORECASE,
)
_WANTS_ADDONS = re.compile(r"^\s*(?:yes|yeah|yep|sure|ok(?:ay)?|show(?:\s+me)?(?:\s+the)?\s+add[\s-]?ons?)"
                           r"[\s,.!]*(?:please)?[\s.!]*$", re.IGNORECASE)
_ADDON_WORDS = re.compile(r"\badd[\s-]?ons?\b", re.IGNORECASE)
_REMOVE = re.compile(r"^\s*(?:please\s+)?(?:remove|delete|drop|cancel|take\s+out|no\s+more)\b", re.IGNORECASE)
_LEAD = re.compile(r"^\s*(?:please\s+)?(?:add[\s-]?ons?\s*:|add|include|i(?:'d| would)\s+like|i\s+want|"
                   r"we(?:'d| would)\s+like|also|and|plus|get|order)\s*", re.IGNORECASE)
_QTY_FIRST = re.compile(r"^\s*(\d{1,4})\s*(?:x|×|pcs?|nos?|sets?|units?|of)?\s+(.+?)\s*$", re.IGNORECASE)
_QTY_LAST = re.compile(r"^\s*(.+?)\s*(?:x|×|qty:?|quantity:?)\s*(\d{1,4})\s*$", re.IGNORECASE)
_SPLIT = re.compile(r"\n|;")


@dataclass(frozen=True)
class Category:
    code: str
    name: str
    items: tuple[dict[str, Any], ...]


@dataclass
class AddonRequest:
    """What the customer asked for: quantities to set (0 removes), names not found, problems."""
    quantities: list[tuple[dict[str, Any], int]] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def is_no_addons(message: str) -> bool:
    return bool(_NO_ADDONS.match(message))


def wants_addons(message: str) -> bool:
    return bool(_WANTS_ADDONS.match(message))


def mentions_addons(message: str) -> bool:
    return bool(_ADDON_WORDS.search(message))


def is_removal(message: str) -> bool:
    return bool(_REMOVE.match(message))


# the add-on step as a customer sees it
# 7 at a time, so a WhatsApp list has room for them and More / Other add-ons / Done (10 rows)
PAGE_SIZE = 7                        # items shown at once; "More" shows the next ones
MORE = "More"                        # the button and the word for the next page
ADDON_PAGE = "addon_page"            # draft key: the page of the category shown (0 is the first)
_CODE_PREFIX = re.compile(r"^\s*(?:\([^()]{1,15}\)\s*)+")
# seasonal categories by their code: offered only when the event is in one of these months (no date: always)
SEASONS = {"CHRISTMAS_ADDON": (11, 12), "CNY_ADD_ON": (1, 2), "7TH_SIDE_ADD_ON": (8, 9)}


def clean_name(name: str) -> str:
    """The add-on's name for customers: without the catalogue's codes in front ("(DIY P)", "(P)") and with plain
    spaces. The booking keeps the original (``source_label``)."""
    text = " ".join(str(name or "").replace("\xa0", " ").split())
    return _CODE_PREFIX.sub("", text).strip() or text


def in_season(category_code: str, event_date: Any) -> bool:
    months = SEASONS.get(str(category_code or "").upper())
    if not months or not event_date:
        return True
    try:
        return int(str(event_date)[5:7]) in months
    except ValueError:
        return True


def _priced(item: Mapping[str, Any]) -> bool:
    try:
        return float(str(item.get("price") or 0)) > 0
    except ValueError:
        return False


def categories(items: Iterable[Mapping[str, Any]], names: Mapping[str, str],
               event_date: Any = None) -> list[Category]:
    """Items grouped by add-on menu, categories by name. only seasonal categories in season for the event
    date; items with a price first, then by name; each item shown by its clean name (the original kept)."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        code = str(item.get("parent_code") or "")
        if not in_season(code, event_date):
            continue
        original = original_label(item)
        grouped.setdefault(code, []).append({**dict(item), "source_label": original,
                                             "reference_label": clean_name(label(item))})
    found = sorted(((code, category_name(names.get(code) or code), _unique(sorted(
        rows, key=lambda r: (not _priced(r), label(r).lower())))) for code, rows in grouped.items()),
        key=lambda c: c[1].lower())
    # an add-on is offered once, even when the catalogue lists it under two categories
    # (the first category by name keeps it); a category left empty is not shown
    seen: set[str] = set()
    kept = []
    for code, name, rows in found:
        rows = tuple(r for r in rows if label(r).lower() not in seen)
        seen |= {label(r).lower() for r in rows}
        if rows:
            kept.append(Category(code, name, rows))
    return kept


_ADD_ON_WORDS = re.compile(r"\s*\b(?:add[\s-]?ons?|addons?)\b\s*$", re.IGNORECASE)


def category_name(name: str) -> str:
    """"Christmas Add On" as "Christmas" (the replies say "add-ons" themselves)."""
    return _ADD_ON_WORDS.sub("", str(name or "")).strip() or str(name or "")


def is_priced(item: Mapping[str, Any]) -> bool:
    return _priced(item)


def _unique(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """one item per shown name in a category (the catalogue repeats some); the first, so a priced one."""
    seen: set[str] = set()
    kept = []
    for row in rows:
        key = label(row).lower()
        if key not in seen:
            seen.add(key)
            kept.append(row)
    return tuple(kept)


def page(category: Category, number: int) -> tuple[int, list[dict[str, Any]], bool]:
    """(the first item's number, the items on page ``number``, whether more follow)."""
    start = max(0, number) * PAGE_SIZE
    return start + 1, list(category.items[start:start + PAGE_SIZE]), start + PAGE_SIZE < len(category.items)


def find_category(message: str, found: list[Category]) -> Category | None:
    """The category the customer named ("show me the CNY add-ons"), if exactly one fits."""
    words = set(norm(_ADDON_WORDS.sub(" ", message)).split()) - {"show", "me", "the", "see", "please", "list",
                                                                   "what", "are", "options", "items", "on", "add"}
    if not words:
        return None
    fits = [c for c in found if words <= set(norm(c.name.replace("Add On", "")).split()) | set(norm(c.code).split())]
    return fits[0] if len(fits) == 1 else None


def numbered(found: Iterable[Category]) -> list[dict[str, Any]]:
    """Every add-on offered, category by category as listed (name matching and keeping chosen add-ons). The
    numbers a customer types are per category since (see ``read_numbers``)."""
    return [item for category in found for item in category.items]


# "3", "1 x 2", "1x2, 3x6", "remove 3": the add-on's number, then the quantity (optional).
# number first, as customers write it ("1x2" is two of item 1; it was read the other way round)
_NUMBER_PIECE = re.compile(r"^\s*(?:item|no\.?|number)?\s*#?(\d{1,3})\s*(?:[x×*]\s*(\d{1,4}))?\s*$", re.IGNORECASE)


def read_numbers(message: str, items: list[dict[str, Any]]) -> AddonRequest | None:
    """A message made only of add-on numbers (with quantities) as a request, or None for any other message.
    ``items`` are the add-ons in their numbered order. No quantity means the item's minimum."""
    removing = is_removal(message)
    text = re.sub(r"^\s*(?:please\s+)?(?:remove|delete|drop|cancel|take\s+out|no\s+more)\s*", "", message,
                  flags=re.IGNORECASE) if removing else _LEAD.sub("", message.strip(), count=1)
    pieces = [p for p in re.split(r",|;|\n|\band\b|&", text) if p.strip()]
    found = [_NUMBER_PIECE.match(p) for p in pieces]
    if not pieces or not all(found):
        return None
    request = AddonRequest()
    for match in found:
        number = int(match.group(1))
        if not 1 <= number <= len(items):
            request.problems.append(f"There's no add-on {number}: the add-ons are numbered 1 to {len(items)}.")
            continue
        _add(request, items[number - 1], 0 if removing else (int(match.group(2)) if match.group(2) else None))
    return request


def chosen(draft: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [dict(a) for a in draft.get("addons") or [] if isinstance(a, Mapping) and pricing.addon_quantity(a) > 0]


def _match(text: str, items: list[dict[str, Any]], preferred: str | None = None) -> dict[str, Any] | None:
    """One add-on for the words: exact label, then a unique label containing the words, then a close spelling.
    Two add-ons with the same name in different categories: the one in ``preferred`` (else the first)."""
    wanted = norm(text)
    if not wanted:
        return None
    exact = [i for i in items if wanted in {norm(label(i)), norm(original_label(i))}]  # shown or original name
    if not exact:
        exact = [i for i in items if wanted in norm(label(i))]
        if len({norm(label(i)) for i in exact}) != 1:
            exact = []
    if not exact:
        names = {norm(label(i)): i for i in items}
        close = difflib.get_close_matches(wanted, list(names), n=2, cutoff=0.88)
        exact = [i for i in items if close and norm(label(i)) == close[0]] if len(close) == 1 else []
    if not exact:
        return None
    return next((i for i in exact if preferred and i.get("parent_code") == preferred), exact[0])


def _chunks(message: str) -> list[str]:
    text = _LEAD.sub("", message.strip(), count=1)
    pieces = [p.strip(" .") for p in _SPLIT.split(text) if p.strip(" .")]
    out: list[str] = []
    for piece in pieces:
        piece = _LEAD.sub("", piece, count=1).strip(" .")
        if piece:
            out.append(piece)
    return out


def _quantity(text: str) -> tuple[str, int | None]:
    first = _QTY_FIRST.match(text)
    if first:
        return first.group(2), int(first.group(1))
    last = _QTY_LAST.match(text)
    if last:
        return last.group(1), int(last.group(2))
    return text, None


_FILLER = re.compile(r"^(?:the|a|an|some|my|our)\s+|\s+(?:please|pls)$", re.IGNORECASE)


def _resolve(piece: str, items: list[dict[str, Any]], preferred: str | None) -> tuple[dict | None, int | None]:
    name, quantity = _quantity(_FILLER.sub("", _ADDON_WORDS.sub(" ", piece).strip()).strip())
    record = _match(name, items, preferred)
    if record is None and "," in name:  # "2 x A, 1 x B" typed on one line
        return None, None
    return record, quantity


def read_request(message: str, items: list[dict[str, Any]], preferred: str | None = None) -> AddonRequest:
    """Quantities from the customer's words: "2 x Big Huat Kueh", "Big Huat Kueh x 2", one per line or ";";
    "remove Big Huat Kueh" sets 0. A name without a number means 1 (or the item's minimum)."""
    request = AddonRequest()
    removing = is_removal(message)
    text = re.sub(r"^\s*(?:please\s+)?(?:remove|delete|drop|cancel|take\s+out|no\s+more)\s*", "", message,
                  flags=re.IGNORECASE) if removing else message
    for piece in _chunks(text):
        record, quantity = _resolve(piece, items, preferred)
        if record is None:
            parts = [p for p in re.split(r",|\band\b", piece) if p.strip()]
            resolved = [_resolve(p.strip(), items, preferred) for p in parts] if len(parts) > 1 else []
            if resolved and all(r for r, _ in resolved):
                for record_part, quantity_part in resolved:
                    _add(request, record_part, 0 if removing else quantity_part)
                continue
            request.unknown.append(piece)
            continue
        _add(request, record, 0 if removing else quantity)
    return request


def from_references(references: Iterable[Mapping[str, Any]], items: list[dict[str, Any]],
                    preferred: str | None = None) -> AddonRequest:
    """The model's add-on references (kind "addon"): labels copied from the options, with a quantity."""
    request = AddonRequest()
    for reference in references:
        if reference.get("kind") != "addon" or reference.get("action") not in {"select", "remove"}:
            continue
        record = _match(str(reference.get("label") or ""), items, preferred)
        if record is None:
            request.unknown.append(str(reference.get("label") or ""))
            continue
        quantity = reference.get("quantity")
        _add(request, record, 0 if reference.get("action") == "remove" else
             (int(quantity) if isinstance(quantity, int) else None))
    return request


def _add(request: AddonRequest, record: dict[str, Any], quantity: int | None) -> None:
    if quantity is None:
        quantity = pricing.addon_min_quantity(record)
    request.quantities = [(r, q) for r, q in request.quantities if identity(r) != identity(record)]
    request.quantities.append((record, quantity))


def apply(draft: dict[str, Any], request: AddonRequest) -> tuple[list[str], list[str], list[str]]:
    """Set the quantities on the draft. Returns (changed, removed, problems) as customer-facing phrases."""
    current = {identity(a): dict(a) for a in chosen(draft)}
    changed, removed, problems = [], [], list(request.problems)
    for record, quantity in request.quantities:
        key = identity(record)
        name = label(record)
        if quantity <= 0:
            if key in current:
                current.pop(key)
                removed.append(name)
            else:
                problems.append(f"{name} is not in your add-ons.")
            continue
        minimum = pricing.addon_min_quantity(record)
        if quantity < minimum:  # say how to add the minimum
            problems.append(f"Not added: {name}. The minimum order is {minimum}, so reply "
                            f"\"{minimum} x {name}\" to add {minimum}.")
            continue
        if quantity > pricing.MAX_ADDON_QUANTITY:
            problems.append(f"Not added: {name}. For more than {pricing.MAX_ADDON_QUANTITY}, please contact our team.")
            continue
        current[key] = {**record, "quantity": quantity}
        # an add-on without a price is added, and the reply says our team confirms its price.
        # the line's price is said, so a wrong item or quantity is easy to spot
        price = pricing.addon_price(record)
        changed.append(f"{name} × {quantity}" + (f" ({pricing.show(price * quantity)})" if price
                                                  else " (price on request)"))
    draft["addons"] = list(current.values())
    return changed, removed, problems


def keep_available(draft: dict[str, Any], items: list[dict[str, Any]]) -> list[str]:
    """Drop chosen add-ons that are no longer active; returns their names."""
    active = {identity(i): i for i in items}
    kept, dropped = [], []
    for addon in chosen(draft):
        record = active.get(identity(addon))
        if record is None:
            dropped.append(label(addon))
        else:
            kept.append({**record, "quantity": pricing.addon_quantity(addon)})
    draft["addons"] = kept
    return dropped


def price_text(item: Mapping[str, Any]) -> str:
    price = pricing.addon_price(item)
    minimum = pricing.addon_min_quantity(item)
    shown = pricing.show(price) if price else "price on request"
    return shown + (f" · min. qty {minimum}" if minimum > 1 else "")
