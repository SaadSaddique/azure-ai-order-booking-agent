"""Recommendation rules over the erp reference catalogue.

Menu groups are recommended by the model (``prompts/group_choice.py``, rule values in
``prompts/rules.py``); dishes are ranked by the tables below. Both work from what the customer
already told us. This module keeps the Python side: the answer contract (``GroupChoice``), the checks on it,
the groups never recommended, and the dish rules.

Ranking only: the records come from ``MenuService`` (active, approved for the actor) and a
recommendation never selects anything. Pure functions, no I/O.

Since the menus inside a group are recommended by the model (``integrations.llm.menu_recommender``,
the recommendation rules in ``prompts/menu_choice.py``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from . import seminar
from .budget import dollars
from .catalogue import identity, label, norm, original_label

# --------------------------------------------------------------------------
# What the customer told us
# --------------------------------------------------------------------------

# Occasion kinds, recognised in the occasion the model captured (and the customer's words).
# five kinds. Birthday, kids, baby and family gatherings are one "celebration" (the
# menu step still finds kids party and full month menus from the words); high tea is a meal, not an occasion.
KIDS_WORDS = ("kid", "kids", "child", "children", "childrens", "toddler", "school")
OCCASION_WORDS: dict[str, tuple[str, ...]] = {
    "celebration": ("birthday", "bday", "b day", "anniversary", "party", "celebration", "celebrate", "surprise",
                    *KIDS_WORDS, "full month", "100 days", "hundred days", "baby", "newborn",
                    "gathering", "get together", "family", "reunion", "house", "friends", "potluck", "farewell"),
    "wedding": ("wedding", "marriage", "solemnisation", "solemnization", "reception", "engagement", "nikah",
                "bride", "bridal"),
    "corporate": ("meeting", "seminar", "conference", "training", "workshop", "office", "corporate", "townhall",
                  "town hall", "briefing", "company", "staff", "team", "launch"),
    "festive": ("christmas", "xmas", "new year", "chinese new year", "cny", "lunar", "hari raya", "raya",
                "deepavali", "diwali", "thanksgiving", "festive", "festival"),
    # known, but the business has no menus for it yet, so it steers nothing
    "memorial": ("funeral", "wake", "memorial", "remembrance", "bereavement", "condolence", "prayer", "prayers"),
}
# Words that say "a celebration" but not which: they mean a celebration only when no other occasion is named
# ("Christmas party" is festive, "office party" corporate).
GENERIC_OCCASION_WORDS = ("party", "celebration", "celebrate", "surprise")
# ("for now"): ONE main occasion. When several are mentioned, what is being held wins, in
# this order ("birthday lunch" is a birthday, "company Christmas party" is festive). A meal word is never one.
OCCASION_PRIORITY: tuple[str, ...] = ("memorial", "wedding", "celebration", "festive", "corporate")
# a meal word ("team lunch", "dinner") is a hint for the menus that suit that meal, used only while the
# eating time is not known; it never fills in the eating time.
MEAL_WORDS: dict[str, tuple[str, ...]] = {
    "breakfast": ("breakfast", "brekkie", "morning tea"),
    "lunch": ("lunch", "luncheon", "lunchtime"),
    "tea": ("high tea", "tea break", "tea party", "tea time", "teatime", "afternoon tea"),  # was a kind
    "dinner": ("dinner", "supper", "dinner party"),
}


def main_occasion(kinds: Iterable[str]) -> str | None:
    """The one kind that wins (OCCASION_PRIORITY), or None."""
    found = set(kinds)
    return next((kind for kind in OCCASION_PRIORITY if kind in found), None)
DIET_WORDS: dict[str, tuple[str, ...]] = {
    "vegetarian": ("vegetarian", "vegan", "veg", "veggie", "no meat"),
    "halal": ("halal", "muslim"),
    "no_pork": ("no pork", "pork free", "without pork"),
    "no_beef": ("no beef", "beef free", "without beef"),
}


# a corporate order is a buffet or a bento / packed meal order, read from the order's
# own words (occasion, preferences, notes); both or neither: not known, and groups for both styles are suggested.
# Owner never asked as an extra question.
STYLE_WORDS: dict[str, tuple[str, ...]] = {
    "buffet": ("buffet", "buffets", "premium", "seminar", "spread"),
    "bento": ("bento", "bentos", "packed meal", "packed meals", "packed", "rice bowl", "rice bowls", "bowl", "bowls",
              "lunch box", "lunch boxes", "meal box", "meal boxes", "boxed"),
}


def style_in(text: str) -> str | None:
    """"buffet" or "bento" when the words name exactly one style, else None."""
    text = re.sub(r"[^a-z0-9 ]", " ", norm(text or ""))
    found = [style for style, words in STYLE_WORDS.items() if _has(text, words)]
    return found[0] if len(found) == 1 else None


@dataclass(frozen=True)
class Profile:
    kinds: frozenset[str]           # at most one, the main occasion
    diet: frozenset[str]
    guests: int | None
    occasion: str | None
    corporate_style: str | None = None  # "buffet" or "bento" for a corporate order, when known
    meal: str | None = None         # breakfast, lunch, tea or dinner, said in the order's words
    kids: bool = False              # a children's event (kid-friendly dishes first), whatever the kind

    def summary(self) -> str:
        """Short reason line: "for your birthday · 15 guests" (self-collection is not a reason)."""
        parts = [f"for your {self.occasion}"] if self.occasion else []
        if self.guests:
            parts.append(f"{self.guests} guests")
        return " · ".join(parts)


def _has(text: str, words: Iterable[str]) -> bool:
    return any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text) for w in words)


def _turned_down(text: str, words: Iterable[str]) -> bool:
    """"not vegetarian", "non veg": the word appears, but the customer doesn't want it."""
    return any(re.search(rf"(?<![a-z0-9])(?:not|non|no)(?: a| an)? {re.escape(w)}(?![a-z0-9])", text) for w in words)


def _int(value: Any) -> int | None:
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def profile(draft: Mapping[str, Any], message: str = "") -> Profile:
    occasion = str(draft.get("occasion") or "").strip() or None
    text = norm(" ".join([occasion or "", " ".join(draft.get("recommendation_terms") or []),
                          str(draft.get("special_instruction") or ""), message]))
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    # the model's main occasion when it read one ("other": an occasion we have no kind for); without it,
    # the words, reduced to the one that wins
    read = draft.get("occasion_kind")
    if read in OCCASION_WORDS:
        kinds = {read}
    elif read == "other":
        kinds = set()
    else:
        named = {kind for kind, words in OCCASION_WORDS.items()
                 if _has(text, [w for w in words if w not in GENERIC_OCCASION_WORDS])}
        if not named and _has(text, GENERIC_OCCASION_WORDS):
            named = {"celebration"}
        main = main_occasion(named)
        kinds = {main} if main else set()
    meal = draft.get("meal") if draft.get("meal") in MEAL_WORDS else next(
        (name for name, words in MEAL_WORDS.items() if _has(text, words)), None)
    if str(draft.get("contact_type") or "").upper() == "COMPANY" and not kinds:
        kinds.add("corporate")
    style = None
    if "corporate" in kinds:
        style = style_in(text)
    return Profile(
        kinds=frozenset(kinds),
        diet=frozenset(kind for kind, words in DIET_WORDS.items() if _has(text, words) and not _turned_down(text, words)),
        guests=_int(draft.get("packs_count")),
        occasion=occasion,
        corporate_style=style,
        meal=meal,
        kids="celebration" in kinds and _has(text, KIDS_WORDS),
    )


def early(draft: Mapping[str, Any]) -> bool:
    """eating up to 10:30 (breakfast)."""
    match = re.match(r"^\s*(\d{1,2}):(\d{2})", str(draft.get("eating_time") or ""))
    return bool(match) and (int(match.group(1)), int(match.group(2))) <= (10, 30)


# --------------------------------------------------------------------------
# Catalogue facts read from the erp record (extra_attributes, price)
# --------------------------------------------------------------------------


def attributes(record: Mapping[str, Any]) -> dict[str, Any]:
    raw = record.get("extra_attributes")
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def min_pax(record: Mapping[str, Any]) -> int | None:
    return _int(attributes(record).get("minPax"))


def item_count(record: Mapping[str, Any]) -> int | None:
    """Items in the package; 99/999 in the data mean "pick freely" (no fixed set)."""
    count = _int(attributes(record).get("noItem"))
    return count if count and count < 50 else None


def price(record: Mapping[str, Any]) -> float | None:
    try:
        value = float(str(record.get("price")))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def fits(menu: Mapping[str, Any], guests: int | None) -> bool:
    minimum = min_pax(menu)
    return guests is None or minimum is None or guests >= minimum


def menu_details(menu: Mapping[str, Any]) -> str:
    """"$28/pax · min 20 guests · 11 items" from the record; "price on request" when it has no price."""
    parts = []
    amount, minimum = price(menu), min_pax(menu)
    if amount is not None:
        # uom is "pax" on every menu, but menus with minPax 1 include whole party sets ($158, $350):
        # "/pax" is shown only where a minimum group size makes it a per-guest price (to confirm).
        parts.append(f"{dollars(amount)}/pax" if minimum and minimum > 1 else dollars(amount))
    elif "minPax" in attributes(menu):  # a real catalogue menu with no price: said before it is picked
        parts.append("price on request")
    if minimum and minimum > 1:
        parts.append(f"min {minimum} guests")
    count = item_count(menu)
    if count:
        parts.append(f"{count} items")
    return " · ".join(parts)


# --------------------------------------------------------------------------
# Menu groups
# --------------------------------------------------------------------------

MAX_GROUPS = 3
#, changed the CORPORATE group (seminar and breakfast menus;
# labelled "entry" in Fabric dev_erp_reference, "CORPORATE" in stg_erp_reference) is recommended only for a
# corporate order that is not bento / packed meal, or eating up to 10:30. Known by its code, not its label.
CORPORATE_GROUP = "CORPORATE"
NEVER_RECOMMENDED = frozenset({"entry"})  # the old Fabric label of the same group


def recommendable(group: Mapping[str, Any], draft: Mapping[str, Any] | None = None) -> bool:
    code = str(group.get("reference_code") or "").strip().upper()
    name = str(group.get("source_label") or group.get("reference_label") or "").strip().lower()
    if code != CORPORATE_GROUP and name not in NEVER_RECOMMENDED:
        return True
    if draft is None:
        return False
    who = profile(draft)
    return ("corporate" in who.kinds and who.corporate_style != "bento") or early(draft)


from ..contracts.recommendation import (  # noqa: F401 - re-exported
    GroupChoice,
    checked_groups,
)


@dataclass(frozen=True)
class GroupPick:
    group: dict
    menus: int
    from_price: float | None
    per_guest: int = -1  # menus for the guest count that are not sets or packages (-1: not counted)


def group_pick(group: dict, menus_by_group: Mapping[str, list[dict]], who: Profile) -> GroupPick | None:
    """The group with its menus for the guest count; ``None`` when it has none."""
    from .pricing import is_package

    fitting = [m for m in menus_by_group.get(group.get("reference_code"), []) if fits(m, who.guests)]
    if not fitting:
        return None
    prices = [p for p in (price(m) for m in fitting) if p is not None]
    return GroupPick(group, len(fitting), min(prices) if prices else None,
                     sum(1 for m in fitting if not is_package(m)))


def suggestable(pick: GroupPick) -> bool:
    """A group is suggested only with a menu for the guest count that is priced per
    guest; BUFFET for 10 guests had only the $688 grazing table. It can still be chosen by name."""
    return pick.per_guest != 0


# --------------------------------------------------------------------------
# Menus
# --------------------------------------------------------------------------

# Menus are recommended by the model (``integrations.llm.menu_recommender``); only the order of the
# full list is decided here.


def order_menus(menus: list[dict], who: Profile) -> list[dict]:
    """Menus that fit the guest count first (catalogue order), then the ones that need more guests."""
    return [m for m in menus if fits(m, who.guests)] + [m for m in menus if not fits(m, who.guests)]


# --------------------------------------------------------------------------
# Dishes
# --------------------------------------------------------------------------

# The dish category is the two letters after the prefix of the erp code: "BUF-CH00030" → CH.
CATEGORY_NAMES: dict[str, str] = {
    "RI": "Rice", "ND": "Noodles & pasta", "CH": "Chicken", "FH": "Fish", "SF": "Seafood", "BF": "Beef",
    "PO": "Pork", "MU": "Mutton & lamb", "EG": "Egg & tofu", "VG": "Vegetarian", "VE": "Vegetables",
    "DF": "Fried bites", "FF": "Finger food", "IN": "Grill", "SL": "Salads", "DS": "Desserts",
    "DH": "Hot desserts", "PS": "Pastries & cakes", "RT": "Desserts", "DK": "Drinks",
    "SO": "Soups", "SU": "Sushi",  # 208 soups and a sushi platter were listed as "Other"
}
COURSES: dict[str, frozenset[str]] = {
    "carb": frozenset({"RI", "ND"}),
    "main": frozenset({"CH", "FH", "SF", "BF", "PO", "MU", "EG", "VG"}),
    "veg": frozenset({"VE", "VG"}),
    "starter": frozenset({"DF", "FF", "SL", "IN", "SO", "SU"}),
    "dessert": frozenset({"DS", "DH", "PS", "RT"}),
    "drink": frozenset({"DK"}),
}
# A balanced set is filled in this order until the menu's item count is reached.
COURSE_PLAN = ("carb", "main", "main", "veg", "starter", "dessert", "drink", "main", "starter", "carb", "dessert",
               "main", "veg", "starter", "dessert", "main")
FREE_CHOICE_SET = 6  # menus without a fixed item count ("pick freely"): suggest this many
MEAT_CATEGORIES = frozenset({"CH", "FH", "SF", "BF", "PO", "MU"})
_PORK = ("pork", "bacon", "lard", "char siew", "char siu", "babi", "luncheon meat")
_MEAT = ("chicken", "beef", "pork", "mutton", "lamb", "fish", "prawn", "prawns", "shrimp", "crab", "crabmeat",
         "crabstick", "duck", "ham", "bacon", "sausage", "seafood", "squid", "sotong", "salmon", "tuna", "dory",
         "anchovy", "anchovies", "ikan bilis", "scallop", "oyster", "abalone", "otah", "ebi", "unagi", "char siew",
         "lup cheong", "hae bee", "dried shrimp", "fishball", "fish ball", "cuttlefish", "meat", "meatball",
         "non veg", "nonveg")
SWEET_OR_DRINK = frozenset({"DS", "DH", "PS", "RT", "DK"})
_KIDS_LIKE = ("nugget", "sausage", "fries", "pasta", "spaghetti", "mac", "pudding", "jelly", "cake", "chicken",
              "juice", "cheese", "sandwich")
_SPICY = ("spicy", "mala", "sambal", "chilli", "chili", "rendang", "assam", "tom yum", "vindaloo")


def category(dish: Mapping[str, Any]) -> str | None:
    match = re.match(r"^[A-Za-z0-9]+-([A-Za-z]{2})\d", str(dish.get("reference_code") or ""))
    code = match.group(1).upper() if match else None
    return code if code in CATEGORY_NAMES else None


def _dish_text(dish: Mapping[str, Any]) -> str:
    # both names: a display name can drop a mark such as "(V)" that the original keeps
    names = f"{label(dish)} {original_label(dish)}"
    return " " + re.sub(r"[^a-z0-9]+", " ", names.lower()) + " "


def _allowed(dish: Mapping[str, Any], who: Profile) -> bool:
    text, code = _dish_text(dish), category(dish)
    if "vegetarian" in who.diet:
        # strict: a vegetarian marker ("(V)", "vegetarian", VG/VE category) or a sweet/drink,
        # and never a meat or seafood word ("non-veg" counts as meat)
        marked = " v " in text or " veg " in text or "vegetarian" in text or code in {"VG", "VE"}
        if code in MEAT_CATEGORIES or any(f" {w} " in text for w in _MEAT):
            return False
        if not (marked or code in SWEET_OR_DRINK):
            return False
    if who.diet & {"halal", "no_pork"} and (code == "PO" or any(f" {w} " in text for w in _PORK)):
        return False
    return not ("no_beef" in who.diet and (code == "BF" or " beef " in text))


def _extra_cost(dish: Mapping[str, Any]) -> bool:
    try:
        return float(attributes(dish).get("addPrice") or 0) > 0
    except (TypeError, ValueError):
        return False


def _dish_rank(dish: Mapping[str, Any], who: Profile, terms: set[str]) -> int:
    text = _dish_text(dish)
    score = 3 * len(set(text.split()) & terms)
    if who.kids:
        score += 2 * any(f" {w}" in text for w in _KIDS_LIKE) - 3 * any(f" {w}" in text for w in _SPICY)
    if "vegetarian" in who.diet and (" v " in text or " veg " in text or "vegetarian" in text):
        score += 1
    return score - 2 * _extra_cost(dish)


def balanced_set(available: list[dict], menu: Mapping[str, Any] | None, who: Profile,
                 selected: Iterable[Mapping[str, Any]] = (), seen: Iterable[Iterable[str]] = (),
                 terms: set[str] | None = None) -> list[dict] | None:
    """A full, balanced dish set for the menu (rice/noodles, mains of different kinds, vegetables,
    a starter, dessert and a drink), sized by the menu's item count.

    Returns None when the dishes carry no category (other catalogues): the caller then uses its
    plain suggestion rule. Dishes sharing a label, already selected or already suggested are skipped
    when others are available.
    """
    if seminar.is_package(menu):  # a balanced set for each part, sized by the part's item count
        chosen_parts: list[dict] = []
        any_categorised = False
        taken_all = list(selected)
        for part in seminar.parts(menu):
            mine = [d for d in available if seminar.part_menu(d) == part["menu_id"]]
            picks = balanced_set(mine, {"extra_attributes": {"noItem": part.get("noItem")}}, who,
                                 [d for d in taken_all if seminar.part_menu(d) == part["menu_id"]], seen, terms)
            any_categorised = any_categorised or picks is not None
            chosen_parts += picks or []
        return chosen_parts if any_categorised else None
    categorised = [d for d in available if category(d)]
    if not categorised:
        return None
    terms = terms or set()
    taken = {identity(d) for d in selected}
    seen_ids = {tuple(i) for i in seen}
    counts: dict[str, int] = {}
    for dish in available:
        counts[norm(label(dish))] = counts.get(norm(label(dish)), 0) + 1
    pool = [d for d in categorised if identity(d) not in taken and counts[norm(label(d))] == 1 and _allowed(d, who)]
    fresh = [d for d in pool if identity(d) not in seen_ids]
    pool = fresh or pool
    target = (item_count(menu) if menu else None) or FREE_CHOICE_SET
    target = max(target - len(taken), 0)
    if len(pool) <= target:
        return pool  # a fixed set: the menu has no more dishes than its item count
    ranked = sorted(enumerate(pool), key=lambda item: (-_dish_rank(item[1], who, terms), item[0]))
    chosen: list[dict] = []
    used_categories: set[str] = set()
    for course in COURSE_PLAN * 2:
        if len(chosen) >= target:
            break
        options = [d for _, d in ranked if category(d) in COURSES[course] and d not in chosen]
        # different kinds of mains first (chicken, fish, ...), then any
        options.sort(key=lambda d: category(d) in used_categories)
        if options:
            chosen.append(options[0])
            used_categories.add(category(options[0]))
    return chosen


def numbered_dishes(dishes: list[dict]) -> list[dict]:
    """the menu's dishes in the order they are numbered for the customer: by category
    in course order, as the web chat's dish picker groups them. Number 1 is the first."""
    sections = by_category(dishes)
    return [dish for _, group in sections for dish in group] if sections else list(dishes)


def by_category(dishes: list[dict]) -> list[tuple[str, list[dict]]] | None:
    """Dishes grouped under readable category names in course order; None without categories. A seminar
    package's dishes are grouped by part instead ("Lunch (up to 9)"), each in course order."""
    parts = seminar.sections(dishes)
    if parts:
        return [(name, [d for _, group in (_course_sections(part) or [("", part)]) for d in group])
                for name, part in parts]
    return _course_sections(dishes)


def _course_sections(dishes: list[dict]) -> list[tuple[str, list[dict]]] | None:
    if not dishes or not any(category(d) for d in dishes):
        return None
    order = [c for course in ("carb", "main", "veg", "starter", "dessert", "drink") for c in CATEGORY_NAMES
             if c in COURSES[course]]
    groups: dict[str, list[dict]] = {}
    for dish in dishes:
        name = CATEGORY_NAMES.get(category(dish) or "", "Other")
        groups.setdefault(name, []).append(dish)
    names = list(dict.fromkeys(CATEGORY_NAMES[c] for c in order)) + ["Other"]
    fixed = {name: place for place, name in enumerate(names)}
    # the menu's own course order (the catalogue's dish "seq") comes first; the fixed course
    # order above only breaks ties and orders dishes without a seq
    first = {name: min((_seq(d) for d in group), default=_NO_SEQ) for name, group in groups.items()}
    return [(name, groups[name]) for name in sorted(groups, key=lambda n: (first[n], fixed[n]))]


_NO_SEQ = 10**9


def _seq(dish: Mapping[str, Any]) -> int:
    value = _int(attributes(dish).get("seq"))
    return _NO_SEQ if value is None else value
