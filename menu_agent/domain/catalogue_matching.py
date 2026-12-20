"""Exact matching of customer text against approved catalogue records (pure functions).

Deterministic and channel independent (web, WhatsApp, voice transcripts). The model's
catalogue references are resolved elsewhere; these functions are the authoritative
exact matcher and the fallback when no model proposal is available. Nothing here
selects anything by itself: callers decide what to do with the matches.
(Moved from ``ChatService`` on.)
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from menu_agent.services.menu_service import MenuService

from .catalogue import identity

_SKIP_WORDS = frozenset({"skip", "none", "na", "n a", "not applicable", "no thanks", "not now"})
_FINISH_DISHES = frozenset({
    "finish", "finish dishes", "done", "done with dishes", "no more dishes", "thats all", "that is all",
    "continue", "continue to addons", "continue without dishes",
})
_ALL_DISHES = frozenset({"all", "all dishes", "select all", "all of them", "i want all"})
_CONTINUE = frozenset({"yes", "y", "ok", "okay", "sure", "continue", "continue without it",
                       "continue without them", "no problem"})
_REMOVE_PREFIX = re.compile(r"^\s*(?:remove|delete|drop|take off|unselect)\s+", re.IGNORECASE)
REMOVE_REQUEST = re.compile(r"^\s*(?:remove|delete|drop|take off|unselect)\b", re.IGNORECASE)
# Words that may surround dish names without being an unknown dish themselves.
_FILLER_WORDS = frozenset({
    "a", "add", "also", "and", "adding", "can", "could", "choose", "below", "available", "approved", "dishes",
    "for", "following", "from", "give", "have", "i", "include", "in", "like", "me", "need", "of", "on", "order",
    "please", "list", "listed", "more", "one", "options", "or", "plus", "select", "some", "the", "these", "to",
    "want", "would",
})


def normalized_message(message: str) -> str:
    return re.sub(r"[^a-z0-9 ]", " ", message.lower()).strip()


def is_skip(value: str, *, allow_no: bool = False) -> bool:
    normalized = re.sub(r"[^a-z ]", "", value.lower()).strip()
    return normalized in _SKIP_WORDS or (allow_no and normalized == "no")


def is_finish_dishes(message: str) -> bool:
    return normalized_message(message) in _FINISH_DISHES


def is_all_dishes(message: str) -> bool:
    return normalized_message(message) in _ALL_DISHES


def is_addon_request(message: str) -> bool:
    return bool(re.search(r"\badd ons?\b|\baddons?\b", normalized_message(message)))


def continue_without(value: str, item_label: str) -> bool:
    normalized = re.sub(r"[^a-z ]", "", value.lower()).strip()
    return normalized in _CONTINUE or normalized in {
        f"continue without {item_label}", f"without {item_label}", f"no {item_label}", f"no {item_label}s",
    }


def remove_prefix(message: str) -> str:
    return _REMOVE_PREFIX.sub("", message)


#: The record fields an exact match is tested against by default (display name or the original).
_MATCH_FIELDS = ("reference_code", "reference_label", "source_label")


def exact_option(message: str, records: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The one record whose code or label is the message (or, failing that, the only one it contains)."""
    wanted = MenuService.normalize(message)
    exact = [r for r in records if wanted and any(MenuService.normalize(r.get(f, "")) == wanted for f in _MATCH_FIELDS)]
    if len(exact) == 1:
        return exact[0]
    contained = [r for r in records
                 if any(MenuService.normalize(r.get(f, "")) in wanted for f in _MATCH_FIELDS if r.get(f))]
    return contained[0] if len(contained) == 1 else None


def exact_options(
    message: str,
    records: list[Mapping[str, Any]],
    *,
    fields: tuple[str, ...] = _MATCH_FIELDS,
) -> list[Mapping[str, Any]]:
    """Every record the message resolves to: all exact code/label matches, or, failing those, all it contains.

    Unlike :func:`exact_option`, this surfaces a name that maps to more than one record instead of
    discarding it. A non-empty exact set wins outright (the message IS one or more records' name/code);
    only when there is no exact match does it fall back to records contained in the message. The caller
    decides what a multi-record result means. ``fields`` lets a caller widen the tested names (e.g. the
    matching API also checks ``reference_label_2``).
    """
    wanted = MenuService.normalize(message)
    if not wanted:
        return []
    exact = [r for r in records if any(MenuService.normalize(r.get(f, "")) == wanted for f in fields)]
    if exact:
        return exact
    return [r for r in records if any(MenuService.normalize(r.get(f, "")) in wanted for f in fields if r.get(f))]


def dish_matches(
    message: str, records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Resolve approved dish names/codes and report unresolved text.

    Returns ``(matched records, ambiguous labels, unresolved text)``. Matching is exact
    against the current approved records; the unresolved fragment lets callers reject a
    mixed request atomically instead of accepting only the recognised dishes.
    """
    text = normalized_message(message)
    hits: list[tuple[int, int, dict[str, Any]]] = []
    for record in records:
        values = {normalized_message(str(record.get(f, "")))
                  for f in ("reference_code", "reference_label", "source_label") if record.get(f)}
        positions = []
        for value in values:
            match = re.search(rf"(?<![a-z0-9]){re.escape(value)}(?![a-z0-9])", text) if value else None
            if match:
                positions.append((match.start(), len(value)))
        if positions:
            # Longest phrase at the earliest position: a code such as "TEA" must not
            # shadow the label "Tea and Coffee" of the same record.
            position, length = min(positions, key=lambda item: (item[0], -item[1]))
            hits.append((position, -length, record))

    # Prefer the longest approved phrase when one label contains another; a genuinely
    # ambiguous label is reported instead of choosing an arbitrary record.
    hits.sort(key=lambda item: (item[0], item[1]))
    selected: list[dict[str, Any]] = []
    ambiguous: list[str] = []
    occupied: list[tuple[int, int]] = []
    covered: list[tuple[int, int]] = []
    for start, negative_length, record in hits:
        end = start - negative_length
        if any(start < used_end and end > used_start for used_start, used_end in occupied):
            continue
        same_position = [item for item in hits if item[0] == start and item[1] == negative_length]
        if len({identity(item[2]) for item in same_position}) > 1:
            ambiguous.append(str(record.get("reference_label") or record.get("reference_code")))
            covered.append((start, end))
            continue
        selected.append(record)
        occupied.append((start, end))
        covered.append((start, end))

    is_covered = [False] * len(text)
    for start, end in covered:
        for index in range(start, end):
            is_covered[index] = True
    leftover = "".join(" " if is_covered[i] else ch for i, ch in enumerate(text))
    tokens = [token for token in leftover.split() if token not in _FILLER_WORDS]
    return selected, list(dict.fromkeys(ambiguous)), ([" ".join(tokens)] if tokens else [])
