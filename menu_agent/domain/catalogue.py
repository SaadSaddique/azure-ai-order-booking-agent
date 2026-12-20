"""Catalogue rules for the graph path (pure, deterministic).

Authority stays with ``MenuService`` / the DEV reference table: this module
never decides that a record exists. It classifies what the customer is asking
for, identifies records by their database identity
``(reference_domain, reference_code, parent_code)`` and computes which stage a
conversation resumes at after an edit.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .field_specs import (
    DISHES_DONE,
    FIELD_BY_NAME,
    FIRST_CATALOGUE_STAGE,
    REVIEW_STAGE,
    label_for,
    question_for,
)
from .policies import next_missing_field
from .validators import in_words

Identity = tuple[str, str, str]

# Draft flag (not shown to the UI): dishes were finished and the order reached
# review, so an edit of an earlier field returns to the review.
DISHES_FINISHED = DISHES_DONE  # defined with the fields: asks the delivery details once it is set


def identity(record: Mapping[str, Any]) -> Identity:
    return (
        str(record.get("reference_domain", "")),
        str(record.get("reference_code", "")),
        str(record.get("parent_code", "")),
    )


def label(record: Mapping[str, Any]) -> str:
    """The name shown, spoken and given to the model (the display name since)."""
    return str(record.get("reference_label") or record.get("reference_code") or "")


def original_label(record: Mapping[str, Any]) -> str:
    """The catalogue's own ``reference_label`` (``source_label`` once a display name replaced it): booking
    lines, name matching and the rules that read the internal name."""
    return str(record.get("source_label") or record.get("reference_label") or record.get("reference_code") or "")


def norm(text: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", str(text).lower())).strip()


# --------------------------------------------------------------------------
# Message signals (wording only; records are matched elsewhere)
# --------------------------------------------------------------------------

_NEGATIVE = re.compile(
    r"\b(?:don'?t|do\s+not|doesn'?t|no\s+longer|not)\s+(?:want|like|need|choose|select|pick|go\s+with)\b"
    r"|\bnot\s+(?:that|this|the)\b|\bnever\s*mind\b|\bwithout\b",
    re.IGNORECASE,
)
_REMOVE = re.compile(
    r"\b(?:remove|delete|drop|take\s+(?:off|out)|unselect|deselect|exclude|get\s+rid\s+of)\b"
    r"|\btake\b.{1,40}?\b(?:off|out)\b",
    re.IGNORECASE,
)
_ONLY_ASKING = re.compile(
    r"\b(?:only|just)\s+asking\b|\bjust\s+a\s+question\b|\bonly\s+a\s+question\b"
    r"|\b(?:don'?t|do\s+not)\s+(?:select|choose|add|pick)\b|\bnot\s+(?:selecting|choosing|ordering)\b",
    re.IGNORECASE,
)
_CHANGE = re.compile(
    r"\b(?:change|switch|swap|different|another|other|go\s+back|back\s+to|instead|replace)\b",
    re.IGNORECASE,
)
_GROUP_WORD = re.compile(r"\b(?:menu\s+group|group|category|categories)\b", re.IGNORECASE)
_MENU_WORD = re.compile(r"\bmenus?\b|\bpackages?\b", re.IGNORECASE)
_DISH_WORD = re.compile(r"\bdish(?:es)?\b|\bitems?\b", re.IGNORECASE)
_DEICTIC_MENU = re.compile(r"\b(?:that|this|the|my|current|selected)\s+(?:menu|package)\b", re.IGNORECASE)
_DEICTIC_GROUP = re.compile(r"\b(?:that|this|the|my|current|selected)\s+(?:menu\s+)?group\b", re.IGNORECASE)
_VAGUE_ADD = re.compile(
    r"\b(?:something|anything)\s+else\b|\b(?:more|other)\s+(?:options|dishes|items)\b|\badd\s+more\b",
    re.IGNORECASE,
)
_ADD = re.compile(r"\b(?:add|include|also|plus|want|like|have|select|choose|pick|go\s+with)\b", re.IGNORECASE)
_EDIT_DISHES = re.compile(r"\b(?:change|edit|update|modify)\s+(?:the\s+|my\s+)?dish(?:es)?\b", re.IGNORECASE)

# Earlier intake fields a customer can ask to change without giving the value.
_FIELD_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("delivery_date", re.compile(r"\b(?:delivery|collection)\s+date\b", re.IGNORECASE)),
    ("delivery_time_from", re.compile(r"\bdelivery\s+time\b", re.IGNORECASE)),
    # "billing ..." before the delivery fields, which take address, postal code and phone
    ("billing_phone", re.compile(r"\bbilling\s+(?:phone|number|contact\s+number)\b", re.IGNORECASE)),
    ("billing_attention", re.compile(r"\bbilling\s+(?:attention|contact|name)\b|\bbill\s+to\b", re.IGNORECASE)),
    ("billing_address", re.compile(r"\bbilling\s+address\b", re.IGNORECASE)),
    ("billing_postal_code", re.compile(r"\bbilling\s+(?:postal\s+code|postcode)\b", re.IGNORECASE)),
    ("delivery_address", re.compile(r"\baddress\b", re.IGNORECASE)),
    ("delivery_postal_code", re.compile(r"\bpostal\s+code\b|\bpostcode\b", re.IGNORECASE)),
    ("delivery_phone", re.compile(r"\bphone\b", re.IGNORECASE)),
    ("delivery_type", re.compile(r"\b(?:delivery\s+type|fulfil+ment|self[- ]?collect(?:ion)?|pick\s*up)\b", re.IGNORECASE)),
    ("event_date", re.compile(r"\b(?:event\s+)?date\b", re.IGNORECASE)),
    ("packs_count", re.compile(r"\b(?:number\s+of\s+)?(?:guests?|people|pax|packs?|headcount)\b", re.IGNORECASE)),
    ("eating_time", re.compile(r"\b(?:eating|meal|serving)\s+time\b", re.IGNORECASE)),
    ("customer_email", re.compile(r"\be-?mail\b", re.IGNORECASE)),
    ("customer_name", re.compile(r"\bname\b", re.IGNORECASE)),
    ("occasion", re.compile(r"\boccasion\b", re.IGNORECASE)),
)
_FIELD_EDIT_VERB = re.compile(r"\b(?:change|update|edit|correct|fix|go\s+back|add|provide|enter|give)\b",
                              re.IGNORECASE)


_SUGGESTION_WORD = r"(?:suggest\w*|recommend\w*|those|these|them)"
_ACCEPT_SUGGESTIONS = re.compile(
    rf"\b(?:add|take|use|accept|choose|select|go\s+with|yes|sure|ok(?:ay)?|i'?ll\s+have)\b.{{0,40}}\b{_SUGGESTION_WORD}\b"
    r"|^\s*(?:yes|sure|ok(?:ay)?)[\s,.!]*(?:please)?[\s.!]*$",
    re.IGNORECASE,
)
_MORE_SUGGESTIONS = re.compile(
    r"\b(?:other|more|different|new|another\s+set\s+of)\s+(?:suggestions?|recommendations?|options|ideas)\b"
    r"|\b(?:suggest|recommend)\s+(?:something|anything)\s+(?:else|different)\b"
    r"|\bwhat\s+else\b|\bany\s*thing\s+else\s+(?:you\s+)?(?:suggest|recommend)",
    re.IGNORECASE,
)
_ASK_SUGGESTIONS = re.compile(
    r"\b(?:recommend|suggest|suggestions?|recommendations?|what\s+(?:goes|works)\s+well|popular)\b",
    re.IGNORECASE,
)
_PREVIEW = re.compile(
    r"\b(?:preview|show\s+(?:me\s+)?(?:my|the)\s+(?:order|menu|selection|summary)|summary\s+so\s+far"
    r"|what\s+(?:have\s+i|did\s+i)\s+(?:ordered|order|chosen|choose|selected|select)(?:\s+so\s+far)?)\b",
    re.IGNORECASE,
)
_REPLACE = re.compile(r"\b(?:replace|swap|substitute|instead\s+of|change)\b", re.IGNORECASE)
_REPLACE_SPLIT = re.compile(r"\b(?:with|for|to|by)\b", re.IGNORECASE)
_INSTEAD_OF = re.compile(r"\binstead\s+of\b", re.IGNORECASE)


_FINISH = re.compile(
    r"^\s*(?:that'?s\s+(?:all|it|everything)|all\s+done|i'?m\s+done|we'?re\s+done|done|finish(?:ed)?"
    r"|nothing\s+(?:else|more)|no\s+more(?:\s+dishes)?)[\s,.!]*(?:thanks?(?:\s+you)?|please)?[\s.!]*$",
    re.IGNORECASE,
)
_LEAD_IN = re.compile(
    r"\b(?:i'?ll|i'?d|we'?ll|we'?d|let'?s|i'?m|we'?re|i\s+will|we\s+will|take|get|order|go\s+with|have|"
    r"also|too|as\s+well|just|ok(?:ay)?|yes|yeah|yep|sure|great|cool|alright|thanks|thank\s+you|then)\b",
    re.IGNORECASE,
)


def is_finish(message: str) -> bool:
    return bool(_FINISH.match(message))


def strip_lead_in(message: str) -> str:
    """Remove ordering phrases ("I'll take", "let's go with") before exact label matching."""
    return _LEAD_IN.sub(" ", message.replace("\u2019", "'"))


_FRUSTRATION = re.compile(
    r"\b(?:(?:not|don'?t|doesn'?t|aren'?t|isn'?t)\s+(?:understand\w*|listen\w*|get(?:ting)?\s+it|helping)"
    r"|confus\w*|frustrat\w*|useless|annoy\w*|makes?\s+no\s+sense)\b",
    re.IGNORECASE,
)
_WHY = re.compile(r"\bwhy\b", re.IGNORECASE)
_ORDER_TYPE_DECLINED = re.compile(r"\b(?:don'?t|do\s+not|no|not)\b[^.?!]{0,30}\b(?:catering|menu)\b", re.IGNORECASE)


def is_frustrated(message: str) -> bool:
    return bool(_FRUSTRATION.search(message))


def asks_why(message: str) -> bool:
    return bool(_WHY.search(message))



# Fallback only (no model proposal): a bare "no" to the opening offer. With the model on,
# the typed action "decline" decides (LLM-first; latest run #2 "no need").
_PLAIN_DECLINES = {"no", "nope", "nah", "no need", "no thanks", "no thank you", "not now", "not needed",
                   "maybe later"}


def declines_order_type(message: str) -> bool:
    plain = " ".join(message.lower().replace(",", " ").replace(".", " ").replace("!", " ").split())
    return plain in _PLAIN_DECLINES or bool(_ORDER_TYPE_DECLINED.search(message))


LAST_CHANGE = "last_catalogue_change"  # {"action": "removed"/"added"/"replaced", "labels": [...]} (draft, not UI)


def wants_suggestions(message: str) -> bool:
    return bool(_ASK_SUGGESTIONS.search(message))


def accepts_suggestions(message: str) -> bool:
    return bool(_ACCEPT_SUGGESTIONS.search(message)) and not is_negative(message)


def wants_more_suggestions(message: str) -> bool:
    return bool(_MORE_SUGGESTIONS.search(message))


def wants_preview(message: str) -> bool:
    return bool(_PREVIEW.search(message))


def replacement_split(message: str) -> tuple[str, str] | None:
    """(text naming the dish to remove, text naming the dish to add) or None.

    "replace A with B", "swap A for B", "change A to B" -> (A, B);
    "B instead of A" -> (A, B).
    """
    if not _REPLACE.search(message):
        return None
    instead = _INSTEAD_OF.search(message)
    if instead:
        return message[instead.end():], message[:instead.start()]
    verb = _REPLACE.search(message)
    rest = message[verb.end():]
    split = _REPLACE_SPLIT.search(rest)
    if not split:
        return None
    return rest[:split.start()], rest[split.end():]


def is_negative(message: str) -> bool:
    return bool(_NEGATIVE.search(message))


def is_removal(message: str) -> bool:
    return bool(_REMOVE.search(message))


def is_only_asking(message: str) -> bool:
    return bool(_ONLY_ASKING.search(message))


def is_vague_addition(message: str) -> bool:
    return bool(_VAGUE_ADD.search(message))


def has_add_wording(message: str) -> bool:
    return bool(_ADD.search(message))


def change_target(message: str) -> str | None:
    """'menu_group' / 'menu' / 'dish' when the customer asks to change that level."""
    if _EDIT_DISHES.search(message):
        return "dish"
    if not _CHANGE.search(message) and not is_negative(message):
        return None
    if _GROUP_WORD.search(message):
        return "menu_group"
    if _MENU_WORD.search(message):
        return "menu"
    return None


def wants_switch(message: str) -> bool:
    """Explicit change wording ("instead", "switch", "change", "another" ...)."""
    return bool(_CHANGE.search(message))


def refers_to_current(message: str, level: str) -> bool:
    """'that menu', 'this group' and similar point at the current selection."""
    pattern = _DEICTIC_GROUP if level == "menu_group" else _DEICTIC_MENU
    return bool(pattern.search(message))


def mentions_catalogue(message: str) -> bool:
    return bool(_MENU_WORD.search(message) or _DISH_WORD.search(message) or _GROUP_WORD.search(message))


def field_edit_request(message: str) -> str | None:
    """Earlier intake field the customer wants to change, when no value was given."""
    if not _FIELD_EDIT_VERB.search(message):
        return None
    for name, pattern in _FIELD_WORDS:
        if pattern.search(message):
            return name
    return None


# "change the address" / "my phone" names a delivery field by its words; when the
# customer didn't say "delivery", it is the billing one unless only the delivery one was given, and both: ask.
WHICH_ADDRESS = "which_address"
CHANGE_BILLING_ADDRESS, CHANGE_DELIVERY_ADDRESS = "Change billing address", "Change delivery address"
_BILLING_TWIN = {"delivery_address": "billing_address", "delivery_postal_code": "billing_postal_code",
                 "delivery_phone": "billing_phone"}
_SAID_DELIVERY = re.compile(r"\b(?:deliver(?:y|ed|ing)?|venue|event)\b", re.IGNORECASE)


def field_to_change(message: str, state: Mapping[str, Any], named: str | None = None) -> str | None:
    """the earlier field the customer wants to change (no new value given), ``WHICH_ADDRESS`` when "the
    address" could be the billing or the delivery one, or None. ``named``: the field the model read, used when the
    words name none (the words decide between billing and delivery)."""
    worded = field_edit_request(message)
    name = worded or (named if named in FIELD_BY_NAME else None)
    billing = _BILLING_TWIN.get(name or "")
    if billing is None or _SAID_DELIVERY.search(message):
        return name
    given = state.get(name) not in (None, "")
    if given and state.get(billing) not in (None, ""):
        return WHICH_ADDRESS if name in {"delivery_address", "delivery_postal_code"} else billing
    return name if given else billing


WHICH_ADDRESS_QUESTION = "Which address would you like to change: the billing or the delivery address?"


def update_field_parts(name: str, state: Mapping[str, Any]) -> list[str]:
    """"Sure, let's update the billing address. It's currently …" and the field's question (at any step before
    the order is confirmed)."""
    current = state.get(name)
    if isinstance(current, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", current):
        current = in_words(date.fromisoformat(current))
    shown = f" It's currently {current}." if current not in (None, "") else ""
    return [f"Sure, let's update the {label_for(name, state).lower()}.{shown}", question_for(name, dict(state))]


# --------------------------------------------------------------------------
# Request contract (one per catalogue turn; per-turn graph state, not persisted)
# --------------------------------------------------------------------------

ACTIONS = (
    "question",            # answer only, never mutate
    "suggest_dishes",      # show (new) dish suggestions; nothing is selected
    "accept_suggestions",  # add the shown suggestions (re-validated against the menu)
    "replace_dishes",      # remove one selected dish and add another, atomically
    "preview",             # show the current selection and event details (not the final review)
    "select_group",
    "select_menu",         # may also set the parent group
    "add_dishes",
    "remove_dishes",
    "all_dishes",
    "finish_dishes",
    "show_selected",
    "change_group",        # deselect group (and everything below)
    "change_menu",         # deselect menu (and its dishes)
    "edit_dishes",         # from review back to dish selection
    "edit_field",          # re-ask an earlier intake field
    "recommend",           # delegated to the existing recommendation flow
    "clarify",             # nothing applied; explain and ask
    "stale",               # current selection is no longer approved
    "review",              # nothing catalogue-related at review
)


@dataclass
class CatalogueRequest:
    action: str
    stage: str
    group: dict[str, Any] | None = None
    groups: list[dict[str, Any]] = field(default_factory=list)  # every group a question is about
    menu: dict[str, Any] | None = None
    dishes: list[dict[str, Any]] = field(default_factory=list)
    removed: list[dict[str, Any]] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)
    reason: str = ""
    field_name: str | None = None
    source: str = "deterministic"

    def summary(self) -> dict[str, Any]:
        """Safe trace: action, labels and counts only."""
        return {
            "action": self.action,
            "stage": self.stage,
            "group": label(self.group) if self.group else None,
            "menu": label(self.menu) if self.menu else None,
            "dishes": [label(d) for d in self.dishes],
            "removed": [label(d) for d in self.removed],
            "unresolved": len(self.unresolved),
            "ambiguous": len(self.ambiguous),
            "reason": self.reason,
            "field": self.field_name,
            "source": self.source,
        }


# --------------------------------------------------------------------------
# State transitions (pure; the caller supplies backend-validated records)
# --------------------------------------------------------------------------


def clear_menu(state: dict[str, Any]) -> list[str]:
    """Deselect the menu and everything that depends on it (add-ons do not:). Returns removed dish
    labels."""
    removed = [label(d) for d in state.get("dishes") or []]
    state.update(menu=None, menu_record=None, dishes=[], catalogue_reconfirmation_required=False)
    state[DISHES_FINISHED] = False
    state[SUGGESTIONS] = []
    state[SUGGESTIONS_SEEN] = []
    return removed


# the menu picks last shown for the group; a question about a menu lists them again
# without asking the model again (catalogue.shown_menus).
MENU_PICKS = "menu_picks_shown"


def clear_group(state: dict[str, Any]) -> list[str]:
    removed = clear_menu(state)
    state.update(menu_group=None, menu_group_record=None, menu_recommendations=[],
                 recommendation_status=None)
    state.pop(MENU_PICKS, None)
    return removed


def rebind_dishes(selected: Iterable[Mapping[str, Any]], available: list[dict[str, Any]]) -> tuple[list[dict], list[str]]:
    """Keep selected dishes that the new menu offers under the same code *and* label.

    Returns (re-bound records from the new menu, labels that were dropped).
    Provisional (decision): a reused code with the same label is
    treated as the same dish; anything else is dropped and reported.
    """
    kept: list[dict] = []
    dropped: list[str] = []
    for record in selected:
        match = [r for r in available
                 if str(r.get("reference_code")) == str(record.get("reference_code"))
                 and norm(r.get("reference_label")) == norm(record.get("reference_label"))]
        if len(match) == 1:
            kept.append(match[0])
        else:
            dropped.append(label(record))
    return kept, dropped


# --------------------------------------------------------------------------
# Dish suggestions (ranking only; every suggestion is an approved record of the
# selected menu that the caller loaded from the backend)
# --------------------------------------------------------------------------

SUGGESTIONS = "dish_suggestions"          # identities currently shown (draft, not UI)
SUGGESTIONS_SEEN = "dish_suggestions_seen"
SUGGESTION_SIZE = 3


def customer_terms(state: Mapping[str, Any], message: str = "") -> set[str]:
    """Words the customer used that can rank dishes (occasion, preferences, this turn)."""
    text = " ".join(str(x) for x in (state.get("occasion") or "", " ".join(state.get("recommendation_terms") or []),
                                      message))
    return {word for word in norm(text).split() if len(word) > 2}


def suggest_dishes(available: list[dict[str, Any]], selected: Iterable[Mapping[str, Any]],
                   seen: Iterable[Iterable[str]], terms: set[str], limit: int = SUGGESTION_SIZE) -> list[dict]:
    """Rank approved, not-yet-selected dishes: label words matching the customer's
    terms first, then catalogue order; dishes already suggested come last."""
    taken = {identity(d) for d in selected}
    seen_ids = {tuple(item) for item in seen}
    label_counts: dict[str, int] = {}
    for record in available:
        label_counts[norm(label(record))] = label_counts.get(norm(label(record)), 0) + 1
    # Records sharing a label cannot be told apart by the customer: never suggested.
    candidates = [d for d in available if identity(d) not in taken and label_counts[norm(label(d))] == 1]

    def score(indexed: tuple[int, dict]) -> tuple[int, int, int]:
        index, record = indexed
        overlap = len(set(norm(label(record)).split()) & terms)
        return (identity(record) in seen_ids, -overlap, index)

    return [record for _, record in sorted(enumerate(candidates), key=score)[:limit]]


def dish_limits() -> tuple[int | None, int | None]:
    """Optional (min, max) dishes per order from MENU_AGENT_DISH_MIN / _MAX.

    Unset by default: no verified business rule exists (decision P5-D6).
    """
    import os

    def read(name: str) -> int | None:
        value = os.getenv(name, "").strip()
        return int(value) if value.isdigit() and int(value) > 0 else None

    return read("MENU_AGENT_DISH_MIN"), read("MENU_AGENT_DISH_MAX")


def resume_stage(state: Mapping[str, Any]) -> str:
    """Where the conversation continues once intake is complete.

    Keeps catalogue choices that were already made instead of restarting at
    the menu-group step (the behaviour returned to ``menu_group``).
    """
    missing = next_missing_field(state)
    if missing is not None:
        return missing
    if not state.get("menu_group"):
        return FIRST_CATALOGUE_STAGE
    if not state.get("menu"):
        return "menu"
    return REVIEW_STAGE if state.get(DISHES_FINISHED) else "dish"


def field_label(name: str) -> str:
    return FIELD_BY_NAME[name].label.lower()
