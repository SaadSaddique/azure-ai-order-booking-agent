"""Resolve order items against the approved catalogue (reuses the agent's own matchers).

Per item, two layers, in order:

1. Exact match (``domain.catalogue_matching.exact_options``) against the active records
   of the item's level. Deterministic; a single hit is reported at confidence 100, and a
   name that maps to several records is reported ``ambiguous`` with every candidate.
2. Vector fallback (the catalogue vector store) when there is no exact hit. The best
   candidate is reported as a match only when it clears a correctness guard (see
   ``_accepts``): the confidence threshold, a margin over the runner-up, and a
   name-similarity floor. Otherwise the item is reported not found, with every candidate
   returned as suggestions so the caller's verify step can pick — rank-1 is often not it.

Both layers resolve to the same ``dbo.dev_erp_reference`` ``reference_code`` the
conversation engine uses, so a verdict here agrees with the agent itself. The service
reads the catalogue fresh on each batch, so results never lag the approved data.

Scope note: this is a validation check ("is this an approved item?"), so it matches
against the whole active catalogue for the level, not a particular caller's visible
subset. The vector confidence is the store's relevance score scaled to 0-100; its
exact scale should be confirmed against a live Azure Search index before the
threshold is relied on in production.
"""

from __future__ import annotations

import difflib
import logging
from typing import Any

from menu_agent.domain.catalogue_matching import exact_options
from menu_agent.integrations.search.factory import store_filter
from menu_agent.integrations.search.filters import SearchFilter
from menu_agent.services.menu_service import addon_fits_group

from . import config
from .models import MatchItem, MatchResult, Suggestion

logger = logging.getLogger(__name__)

#: Item level -> catalogue ``reference_domain``.
LEVEL_DOMAIN: dict[str, str] = {
    "group": "MENU_GROUP",
    "menu": "MENU",
    "dish": "PACKAGE_DISH",
    "addon": "PACKAGE_ADDON",
}

#: Names an exact match is tested against here. Wider than the conversation path's default: a name the
#: booking system resolved via a record's second or display name still validates as approved.
_MATCH_FIELDS = ("reference_code", "reference_label", "source_label", "reference_label_2")


def _is_active(row: dict[str, Any]) -> bool:
    """Whether a catalogue row is currently active (``active_flag`` is 1/true)."""
    value = row.get("active_flag")
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false")
    return bool(value)


def _to_confidence(score: Any) -> int | None:
    """A store relevance score as a 0-100 integer, or ``None`` when its scale is unknown."""
    try:
        value = float(score)
    except (TypeError, ValueError):
        return None
    if 0.0 <= value <= 1.0:
        return round(value * 100)
    return None


def _norm(value: Any) -> str:
    """A code compared loosely (trimmed, case-insensitive); codes are otherwise exact."""
    return str(value or "").strip().casefold()


def _name_similarity(a: str, b: str) -> float:
    """0-1 similarity of two names (difflib ratio on normalised text), as used elsewhere in the agent."""
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def _price(value: Any) -> float | None:
    """A catalogue price as a float, or ``None`` when absent or not a number."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _suggestion_from_record(record: dict[str, Any], confidence: int | None = None) -> Suggestion:
    """A suggestion/candidate carrying a record's full composite identity (code + parent + price)."""
    return Suggestion(
        reference_code=str(record.get("reference_code") or ""),
        label=str(record.get("reference_label") or ""),
        parent_code=(str(record.get("parent_code")) if record.get("parent_code") else None),
        confidence=confidence,
        price=_price(record.get("price")),
    )


def _resolve_addon_group(parent: str, pools: dict[str, list[dict[str, Any]]]) -> str:
    """Interpret an add-on scope code as a menu group code, resolving a menu code to its group.

    The caller may not have the menu group code (it is not in the order data), but it does have the
    menu. So a code that is a menu code is resolved to that menu's parent group; a code that is already
    a group, or is unknown, is used as-is (an unknown code fits nothing, which surfaces as a not-offered
    note rather than a silent pass).
    """
    wanted = _norm(parent)
    if any(_norm(group.get("reference_code")) == wanted for group in pools.get("MENU_GROUP", [])):
        return parent
    for menu in pools.get("MENU", []):
        if _norm(menu.get("reference_code")) == wanted:
            return str(menu.get("parent_code") or "")
    return parent


class MenuMatchService:
    """Match a batch of order items against the approved catalogue.

    :param catalogue_repository: anything exposing ``list_all_for_index`` (Fabric,
        SQLite, or synthetic); the authoritative source of approved records.
    :param retriever: the catalogue vector retriever (its ``store`` is searched), or
        ``None`` to run exact-only.
    """

    def __init__(self, catalogue_repository: Any, retriever: Any | None = None) -> None:
        self._catalogue_repository = catalogue_repository
        self._retriever = retriever

    def match_all(self, items: list[MatchItem]) -> list[MatchResult]:
        """One verdict per item; an unexpected per-item failure becomes an ``error`` result."""
        pools = self._active_records_by_domain()
        threshold = config.confidence_threshold()
        results: list[MatchResult] = []
        for item in items:
            try:
                results.append(self._match_one(item, pools, threshold))
            except Exception as error:  # noqa: BLE001 - one bad item must not sink the batch
                logger.warning("match_item_failed level=%s category=%s", item.level, type(error).__name__)
                results.append(
                    MatchResult(ref=item.ref, name=item.name, level=item.level,
                                matched=False, status="error")
                )
        return results

    def _match_one(self, item: MatchItem, pools: dict[str, list[dict[str, Any]]], threshold: int) -> MatchResult:
        domain = LEVEL_DOMAIN[item.level]
        pool = pools.get(domain, [])
        parent = (item.parent_code or "").strip()
        scoped = self._scoped(item.level, pool, parent, pools)

        # The name is always the authority; the scoping code only narrows the search.
        hits = exact_options(item.name, scoped, fields=_MATCH_FIELDS)
        if len(hits) == 1:
            hit = hits[0]
            return MatchResult(
                ref=item.ref, name=item.name, level=item.level, matched=True,
                reference_code=str(hit.get("reference_code") or ""),
                parent_code=(str(hit.get("parent_code")) if hit.get("parent_code") else None),
                confidence=100, status="approved", method="exact",
            )
        if len(hits) > 1:
            # The name is approved but maps to several records; the caller disambiguates (it holds the
            # price, code-prefix and second-name signals this validation surface deliberately does not).
            return MatchResult(
                ref=item.ref, name=item.name, level=item.level, matched=False,
                reference_code=None, parent_code=None, confidence=None,
                status="ambiguous", method="exact",
                candidates=[_suggestion_from_record(record, confidence=100) for record in hits],
            )

        # A scope was given but the name is not in it: say so, and surface it if it exists elsewhere.
        note: str | None = None
        lead: list[Suggestion] = []
        if parent:
            elsewhere = exact_options(item.name, pool, fields=_MATCH_FIELDS)
            if elsewhere:
                note = (
                    "Add-on exists but may not be offered with this menu group."
                    if item.level == "addon"
                    else "Name found under a different menu, not the one given."
                )
                lead = [_suggestion_from_record(record) for record in elsewhere]

        # Add-on group eligibility is not a vector-store field, so its fallback searches by name only.
        vector_scope = None if item.level == "addon" else (parent or None)
        vector = self._vector_suggestions(item.name, domain, vector_scope)
        suggestions = lead + vector
        best = vector[0] if vector else None
        accepted, guard_note = self._accepts(item.name, vector, threshold)
        if accepted:
            return MatchResult(
                ref=item.ref, name=item.name, level=item.level, matched=True,
                reference_code=best.reference_code, parent_code=best.parent_code,
                confidence=best.confidence, status="approved", method="vector",
                note=note, suggestions=[s for s in suggestions if s is not best],
            )

        # A below-threshold miss, or a top hit the guard sent to review: surface every candidate
        # (top-k) so the caller's verify step can pick the right one — rank-1 is often not it.
        return MatchResult(
            ref=item.ref, name=item.name, level=item.level, matched=False,
            reference_code=None, parent_code=None,
            confidence=(best.confidence if best else None),
            status="not_found", method=("vector" if best else None),
            note=note or guard_note, suggestions=suggestions,
        )

    def _accepts(self, name: str, vector: list[Suggestion], threshold: int) -> tuple[bool, str | None]:
        """Whether the top vector candidate is safe to auto-approve, and a review note when it is not.

        The confidence threshold is necessary but not sufficient: a plausible-but-wrong neighbour can
        score as high as the right record. Before auto-accepting the top hit must also

        * clear the next *different* candidate by ``config.accept_margin`` confidence points — so
          same-label "twins" (identical label, different code) that tie at margin 0 go to review; and
        * name the same thing: its label must be at least ``config.accept_name_similarity`` similar
          to the order text.

        A hit that clears the threshold but fails either check is routed to the verify step rather than
        auto-solved (its candidates still ride back as suggestions).
        """
        best = vector[0] if vector else None
        if best is None or best.confidence is None or best.confidence < threshold:
            return False, None
        runner_up = next(
            (s for s in vector[1:]
             if (s.reference_code, s.parent_code) != (best.reference_code, best.parent_code)), None)
        margin = (best.confidence - runner_up.confidence
                  if runner_up is not None and runner_up.confidence is not None else best.confidence)
        if margin < config.accept_margin():
            return False, "Top catalogue candidates are too close to tell apart; please pick from the suggestions."
        if _name_similarity(name, best.label) < config.accept_name_similarity():
            return False, "Closest catalogue name differs from the order text; please confirm the right item."
        return True, None

    @staticmethod
    def _scoped(level: str, pool: list[dict[str, Any]], parent: str,
                pools: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """Narrow the candidate pool by the caller's scoping code, per level.

        Dishes and menus scope by ``parent_code`` (the menu / group they sit under). Add-ons are bound
        to menu groups by the catalogue's own eligibility rule, scoped through ``addon_fits_group``; the
        code given for an add-on may be a menu group code or a menu code (we resolve the latter to its
        group). No code given: no scoping.
        """
        if not parent:
            return pool
        if level == "addon":
            group = _resolve_addon_group(parent, pools)
            return [record for record in pool if addon_fits_group(record, group)]
        return [record for record in pool if _norm(record.get("parent_code")) == _norm(parent)]

    def _active_records_by_domain(self) -> dict[str, list[dict[str, Any]]]:
        """Active catalogue rows grouped by ``reference_domain`` (read fresh each batch)."""
        pools: dict[str, list[dict[str, Any]]] = {domain: [] for domain in LEVEL_DOMAIN.values()}
        for row in self._catalogue_repository.list_all_for_index():
            domain = str(row.get("reference_domain") or "")
            if domain in pools and _is_active(row):
                pools[domain].append(row)
        return pools

    def _vector_suggestions(self, name: str, domain: str, parent_code: str | None = None) -> list[Suggestion]:
        """Top catalogue candidates for a name, from the vector store, with confidences.

        When a ``parent_code`` is given the search is scoped to that parent (e.g. a dish
        within its menu); otherwise it ranges over the whole domain.
        """
        store = getattr(self._retriever, "store", None)
        if store is None:
            return []
        # active records only. The index also holds inactive ones, and a scored search
        # auto-accepted an inactive add-on over the active record with the same name.
        equals: dict[str, Any] = {"reference_domain": domain, "active_flag": True}
        if parent_code:
            equals["parent_code"] = parent_code
        try:
            search_filter = store_filter(SearchFilter(equals=equals))
            pairs = store.similarity_search_with_relevance_scores(
                name, k=config.suggestion_count(), filter=search_filter,
            )
        except Exception as error:  # noqa: BLE001 - no suggestions is a valid, non-fatal outcome
            logger.warning("match_vector_failed domain=%s category=%s", domain, type(error).__name__)
            return []

        suggestions: list[Suggestion] = []
        for document, score in pairs:
            code = str(document.metadata.get("reference_code") or "")
            if not code:
                continue
            suggestions.append(
                Suggestion(
                    reference_code=code,
                    label=str(document.metadata.get("reference_label") or ""),
                    parent_code=(str(document.metadata.get("parent_code") or "") or None),
                    confidence=_to_confidence(score),
                    price=_price(document.metadata.get("price")),
                )
            )
        return suggestions
