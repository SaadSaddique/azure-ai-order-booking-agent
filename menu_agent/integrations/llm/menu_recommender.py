"""Model access for menu and menu group recommendations (recommendation).

One structured ``MenuChoice`` call when the customer opens a menu group, and one ``GroupChoice`` call
at the menu group step. Answers are cached by customer details, so the text reply, the
cards and "show more" share one call; it is asked again only when something they depend on changes.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ...contracts import recommendation as contract
from ...contracts.base import CallSpec, call_structured
from ...domain import recommendation as recs
from ...domain.budget import parse_budget, show_budget
from ...domain.catalogue import MENU_PICKS, label
from ...domain.menu_choice import MenuChoice, budget_order, picked_records
from ...prompts import group_choice, menu_choice
from ..search import catalogue_search as vector_catalogue
from .understanding_model import classify_model_error, failure_cause

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 20.0  # one call per group visit, with reasoning
CACHE_SIZE = 128


@dataclass(frozen=True)
class Recommendation:
    picks: list[tuple[Mapping[str, Any], str]]  # (menu record, reason for the customer)
    festive_unavailable: bool
    only_closest: bool = False  # every pick is only the nearest option: nothing really fits
    source: str = "catalogue"   # where the model's menus came from: "vector_store" or "catalogue"
    prompt: str = ""            # the prompt id that answered ("menu_choice@2.0.0")
    problems: tuple[str, ...] = ()  # rule problems found in the model's answers (contracts/recommendation.py)
    corrections: int = 0        # correction messages sent to the model


class AzureMenuRecommender:
    """``responses.parse`` with the existing OpenAI/Azure client and deployment."""

    def __init__(self, client: Any, deployment: str, *, reasoning_effort: str | None = None,
                 timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS, max_attempts: int = 2) -> None:
        self._client = client.with_options(timeout=timeout_seconds, max_retries=0)
        self._deployment = deployment
        self._options = {"reasoning": {"effort": reasoning_effort}} if reasoning_effort else {}
        self._max_attempts = max(1, max_attempts)

    def choose(self, messages: list[dict[str, str]]) -> MenuChoice | None:
        return self._ask(messages, MenuChoice)

    def choose_groups(self, messages: list[dict[str, str]]) -> recs.GroupChoice | None:
        return self._ask(messages, recs.GroupChoice)

    def _ask(self, messages: list[dict[str, str]], answer: type) -> Any:
        started = time.perf_counter()
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._client.responses.parse(model=self._deployment, input=messages,
                                                        text_format=answer, **self._options)
            except Exception as error:  # noqa: BLE001 - classified, never re-raised
                status = classify_model_error(error)
                logger.warning("menu_choice_call_failed category=%s attempt=%s cause=%s", status, attempt,
                               failure_cause(error))
                if status not in {"timeout", "connection", "rate_limited", "server_error"}:
                    return None
                continue
            parsed = getattr(response, "output_parsed", None)
            logger.info("menu_choice_call answer=%s ok=%s ms=%.0f", answer.__name__, isinstance(parsed, answer),
                        (time.perf_counter() - started) * 1000)
            return parsed if isinstance(parsed, answer) else None
        return None


# The answer contracts of both calls: schema + the prompt's rules + one correction at most.
MENU_CONTRACT = CallSpec("menu_choice", menu_choice.PROMPT, MenuChoice, contract.check_menus, contract.repair_menus)
GROUP_CONTRACT = CallSpec("group_choice", group_choice.PROMPT, recs.GroupChoice, contract.check_groups,
                          contract.repair_groups)

_recommender: AzureMenuRecommender | None = None
_cache: OrderedDict[str, Any] = OrderedDict()
_lock = threading.Lock()


def configure_menu_recommender(recommender: Any) -> None:
    """Attach the recommender (app start-up); ``None`` switches model recommendations off."""
    global _recommender
    with _lock:
        _recommender = recommender
        _cache.clear()


def _customer(draft: Mapping[str, Any]) -> dict[str, Any]:
    budget = draft.get("budget_per_pax")
    customer = {"occasion": draft.get("occasion"), "guests": draft.get("packs_count"),
                "eating_time": draft.get("eating_time"), "event_date": draft.get("event_date"),
                "budget_per_guest": show_budget(budget) if budget else None}
    who = recs.profile(draft)
    if who.corporate_style:  # a corporate order's buffet or bento
        customer["corporate_style"] = who.corporate_style
    if who.kinds:  # the one main occasion
        customer["occasion_kind"] = next(iter(who.kinds))
    if who.meal and not draft.get("eating_time"):  # a meal stands for its eating window until a time is given
        customer["meal"] = who.meal
    return customer
    # no "fulfilment": delivery or self-collect does not decide which menus suit an order


def _customer_key(draft: Mapping[str, Any]) -> str:
    """The order facts a menu recommendation depends on, without the food words."""
    return json.dumps({**_customer(draft), "contact_type": draft.get("contact_type")}, sort_keys=True, default=str)


def shown(draft: Mapping[str, Any], menus: list[Mapping[str, Any]]) -> Recommendation | None:
    """the picks last shown for this group and these order facts, or ``None``.

    A question such as "What does Mindef Western Banquet $68 include?" added "western" to the food words, so the
    list under the answer and its cards asked the model again (12.7 s); with the question itself the turn passed
    the order UI's 30-second limit. The list and its cards now repeat the picks already shown."""
    saved = draft.get(MENU_PICKS) or {}
    if saved.get("group") != draft.get("menu_group") or saved.get("customer") != _customer_key(draft):
        return None
    by_code = {str(menu.get("reference_code")): menu for menu in menus}
    picks = [(by_code[code], why) for code, why in saved.get("picks") or [] if code in by_code]
    if not picks:
        return None
    return Recommendation(picks, bool(saved.get("festive_unavailable")), bool(saved.get("only_closest")))


def remember(draft: dict[str, Any], picked: Recommendation | None) -> None:
    """Keep the picks shown in the order, for ``shown``."""
    if picked is not None and picked.picks:
        draft[MENU_PICKS] = {"group": draft.get("menu_group"), "customer": _customer_key(draft),
                             "picks": [[str(record.get("reference_code")), why] for record, why in picked.picks],
                             "festive_unavailable": picked.festive_unavailable, "only_closest": picked.only_closest}


def _offered(menu: Mapping[str, Any]) -> dict[str, Any]:
    return {"code": str(menu.get("reference_code")), "name": label(menu), "price": recs.price(menu),
            "min_guests": recs.min_pax(menu), "items": recs.item_count(menu)}


def recommend(draft: Mapping[str, Any], menus: list[Mapping[str, Any]]) -> Recommendation | None:
    """Up to three validated picks for the chosen group, or ``None`` when no model answer is available."""
    if _recommender is None or not menus:
        return None
    group = (draft.get("menu_group_record") or {}).get("reference_label") or str(draft.get("menu_group") or "")
    # (latency): menus needing more guests than the customer has are never picked, so the
    # model is not shown them (a shorter prompt); the Pydantic check below still enforces it.
    orderable = [m for m in menus if recs.fits(m, _guests(draft))]
    if not orderable:
        return Recommendation([], False)
    customer = _customer(draft)
    customer["contact_type"] = draft.get("contact_type")  # a company order counts as corporate
    preference = vector_catalogue.preference(draft)
    if preference:
        customer["preferences"] = preference
    scope = vector_catalogue.searcher().catalogue_scope  # customer and Sales Manager answers never mix
    # the prompt id is in the key: a new prompt version never reuses an older prompt's answer
    key = json.dumps([menu_choice.PROMPT.id, scope, group, customer, [str(m.get("reference_code")) for m in orderable]],
                     sort_keys=True, default=str)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    # The store gives the model its menus; the approved list only decides what may be offered, and is
    # used on its own when the store can't answer. After the cache: searched once per answer.
    found = vector_catalogue.menu_candidates(draft, orderable, group)
    offered = found if found is not None else [_offered(m) for m in orderable]
    source = "vector_store" if found is not None else "catalogue"
    logger.info("menu_recommendation prompt=%s source=%s offered=%s", menu_choice.PROMPT.id, source, len(offered))
    # the answer contract: the prompt's rules checked, one correction if needed, the rest repaired
    called = call_structured(_recommender.choose, MENU_CONTRACT, menu_choice.render_messages(group, customer, offered),
                             {"menus": offered, "customer": customer, "guests": _guests(draft)})
    choice = called.answer
    if choice is None:
        return None  # not cached: the next turn asks again
    checked = choice.checked({o["code"]: o["min_guests"] for o in offered}, _guests(draft))
    only_closest = bool(checked.picks) and all(set(p.fit) <= {"closest_alternative"} for p in checked.picks)
    picks = picked_records(checked, orderable)
    if not only_closest:  # the next price above the budget first, then within it
        budget = customer.get("budget_per_guest")
        picks = budget_order(picks, orderable, parse_budget(str(budget)) if budget else None)
    result = Recommendation(picks, checked.festive_unavailable, only_closest,
                            source, menu_choice.PROMPT.id, tuple(called.problem_codes), called.corrections)
    with _lock:
        _cache[key] = result
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return result


def recommend_groups(draft: Mapping[str, Any], groups: list[dict],
                     menus_by_group: Mapping[str, list[dict]]) -> list[recs.GroupPick]:
    """Up to three groups from the model; none when it can't answer, and every group is still listed."""
    if _recommender is None:
        return []
    who = recs.profile(draft)
    picks = {str(g.get("reference_code")): p for g in groups
             if recs.recommendable(g, draft) and (p := recs.group_pick(g, menus_by_group, who)) and recs.suggestable(p)}
    if not picks:
        return []
    customer = {k: v for k, v in _customer(draft).items() if k != "budget_per_guest"}
    customer["contact_type"] = draft.get("contact_type")
    preference = vector_catalogue.preference(draft)
    if preference:
        customer["preferences"] = preference
    key = json.dumps([group_choice.PROMPT.id, vector_catalogue.searcher().catalogue_scope, customer, list(picks)],
                     sort_keys=True, default=str)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    eligible = [pick.group for pick in picks.values()]
    offered = vector_catalogue.group_candidates(draft, eligible) or [
        {"code": str(g.get("reference_code")), "name": label(g)} for g in eligible]
    logger.info("group_recommendation prompt=%s offered=%s", group_choice.PROMPT.id, len(offered))
    called = call_structured(_recommender.choose_groups, GROUP_CONTRACT,
                             group_choice.render_messages(customer, offered), {"groups": offered})
    choice = called.answer
    if choice is None:
        return []  # not cached: the next turn asks again
    result = [picks[code] for code in recs.checked_groups(choice, picks)]
    with _lock:
        _cache[key] = result
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return result


def _guests(draft: Mapping[str, Any]) -> int | None:
    try:
        return int(draft.get("packs_count"))
    except (TypeError, ValueError):
        return None
