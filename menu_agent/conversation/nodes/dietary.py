"""dietary needs are asked when a customer's order starts.

The catalogue has no halal, allergy or vegan field (``stg_erp_reference``), so:

* "No": the order carries on as usual.
* "Vegetarian" (vegan included): the vegetarian menus are listed (the menus whose name says
  vegetarian, veg or vegan: today six bentos and a festive vegan bento), to tap; the tapped menu is kept for the order
  the way Explore's "Order this menu" keeps one (``catalogue.take_explored_menu``). For anything else vegetarian the
  customer is told to email our team.
* "Halal or allergies": our team handles them, so the customer is given the team's email and the order pauses here.
  "Continue without" (or "it's okay, we don't need it") carries on with the order where it was.

Halal or an allergy mentioned at any later step pauses the order the same way ("no allergies" does not). Sales
Managers are not asked. ``MENU_AGENT_ASK_DIETARY=false`` turns the question off (the tests' default).

on a WhatsApp turn that may call a CSO in (``channel["cso"]``, MENU_AGENT_CSO_HANDOFF), the
pause calls a CSO into the chat instead of giving the email (``cso_invite``: ``allergy`` or ``halal``). There, at a
later step only a **disclosure** pauses ("I'm allergic to nuts", "we need halal"); a plain question ("is this
halal?") is answered as any question. At the dietary step itself every halal or allergy answer is one. Elsewhere
(web, phone, flag off) nothing changes.

The answers are read by rules here, before the model (``identify_customer``): nothing said at this step is saved as
an order detail.
"""

from __future__ import annotations

import os
import re

from ...domain.access import CUSTOMER_ROLE
from ...domain.catalogue import label, resume_stage
from ...presentation.copy import CSO_ANNOUNCE, SALES_EMAIL
from ...presentation.ui_blocks import display_name
from ..state import GraphDeps, GraphState, actor_from_state
from .catalogue import EXPLORED_MENU

STAGE = "dietary"
DIET = "dietary_needs"      # "none" | "vegetarian" | "continued" (halal or allergies mentioned, carried on without)
HELD = "dietary_held"       # halal or allergies mentioned: {"stage": the step to go back to}
VEG_SHOWN = "dietary_veg_shown"  # the vegetarian menus were listed
SETTING = "MENU_AGENT_ASK_DIETARY"

NO_NEEDS, VEGETARIAN, HALAL_ALLERGY = "No", "Vegetarian", "Halal or allergies"
CHOICES = [NO_NEEDS, VEGETARIAN, HALAL_ALLERGY]
CONTINUE = "Continue without"
VEG_ID = "Vegetarian menu: "
_SEPARATOR = " | "

QUESTION = "Before we start: does anyone have dietary needs? Tap No, Vegetarian, or Halal or allergies."
UNCLEAR = "Sorry, I didn't quite catch that. I'm looking for No, Vegetarian, or Halal or allergies."
HELD_TEXT = (f"Our team will help you with halal and allergy needs personally: please email them at {SALES_EMAIL}. "
             "I can't confirm these needs in this chat, so I've paused this order here. If you'd like to carry on "
             "without them, tap Continue without.")
STILL_HELD = (f"This order is paused for your halal or allergy needs: please email our team at {SALES_EMAIL}. "
              "Tap Continue without to carry on with this order without them.")
CARRY_ON = "Sure, let's carry on with your order."
NOTED_NONE = "Thanks, noted."
VEG_NONE = (f"Sorry, we don't have vegetarian menus right now. Our team can help: please email them at {SALES_EMAIL}. "
            "Or tap No to carry on with our usual menus.")
VEG_CARD_NO = "No dietary needs"
MENUS_DOWN = "Sorry, I can't load our menus right now. Please try again in a moment."

# halal or an allergy, at any step (strong words only: a dish name can say "nuts")
_NEED = re.compile(r"\bhalal\b|\ballerg(?:y|ies|ic|en|ens)\b|\bintoleran(?:t|ce)\b|\bc(?:o)?eliac\b", re.IGNORECASE)
# at this step only, the other ways people say it
_NEED_HERE = re.compile(r"\bmuslim\b|\bgluten\b|\bnuts?\b|\bpeanuts?\b|\bshellfish\b|\bseafood\b|\blactose\b|"
                        r"\bdairy\b|\beggs?\b|\bpork[- ]?free\b|\bno pork\b|\bno lard\b|\bkosher\b", re.IGNORECASE)
_NEGATION = re.compile(r"\b(?:no|not|none|without|don'?t|doesn'?t|do not|does not|nobody|no one|isn'?t|aren'?t|"
                       r"never|zero|nil)\b[\w\s,'-]{0,25}$", re.IGNORECASE)
_NOT_NEEDED_AFTER = re.compile(r"^[\w\s,'-]{0,20}\b(?:not (?:needed|required|necessary|an issue|a problem)|"
                               r"is fine|are fine|no problem)\b", re.IGNORECASE)
_VEG = re.compile(r"\bveg(?:etarian|gie|gies|an|ans)?\b|\bplant[- ]based\b|\bno meat\b|\bmeat[- ]?free\b|"
                  r"\bmeatless\b", re.IGNORECASE)
_NONE = re.compile(r"^\s*(?:no|nope|nah|none|nothing|no thanks|no thank you|n/?a|skip|normal|regular|all good|"
                   r"nothing special|no dietary needs?|no (?:dietary )?(?:needs|requirements|restrictions)|"
                   r"no one|nobody|not really|we'?re (?:good|fine|ok(?:ay)?))\s*[.!]*\s*$", re.IGNORECASE)
_CONTINUE = re.compile(r"\bcontinue\b|\bcarry on\b|\bproceed\b|\bgo ahead\b|\bnever ?mind\b|\bit'?s (?:ok(?:ay)?|fine)\b|"
                       r"\b(?:that'?s|that is) (?:ok(?:ay)?|fine)\b|\bdon'?t (?:need|want) (?:it|that|them|halal)\b|"
                       r"\bno need\b|\bwithout (?:it|them|halal)\b|^\s*(?:ok(?:ay)?|fine|sure|yes)\s*[.!]*\s*$",
                       re.IGNORECASE)
# a menu named vegetarian (LOCAL_VEGETARIAN_BENTO_A, INDIAN_VEG_BENTO_A, MISO MUSHROOM BOWL (VEG), …VEGAN_BENTO)
_VEG_MENU = re.compile(r"\bveg(?:etarian|an)?\b", re.IGNORECASE)
# a question about the food, not a need of the customer's ("is this halal?", "do you have nut-free food?")
_QUESTION = re.compile(r"\?\s*$|^\s*(?:is|are|do|does|can|could|any|what|which|how|will|would|have you|got)\b",
                       re.IGNORECASE)
# the customer's own need, said outright (it counts even inside a question)
_DISCLOSURE = re.compile(
    r"\b(?:i|we|i'?m|we'?re|my|our|me|us|he|she|they|someone|somebody|one of|guests?|kids?|child(?:ren)?|son|"
    r"daughter|wife|husband|boss|people|everyone|all of)\b[\w\s,'-]{0,40}\b(?:allerg\w*|halal|intoleran\w*|"
    r"c(?:o)?eliac)\b"
    r"|\ballergic\b"
    r"|\b(?:need|needs|needed|require[sd]?|must|has to|have to|only|strictly)\b[\w\s,'-]{0,20}\bhalal\b"
    r"|\bhalal\b[\w\s,'-]{0,15}\b(?:only|please|required|needed|food|menu|certified)\b(?!\s*\?)", re.IGNORECASE)
# halal rather than an allergy (the reason the booking system shows); anything else, or the button, is an allergy
_HALAL = re.compile(r"\bhalal\b|\bmuslim\b|\bpork[- ]?free\b|\bno pork\b|\bno lard\b", re.IGNORECASE)
_ALLERGY = re.compile(r"\ballerg\w*|\bintoleran\w*|\bc(?:o)?eliac\b", re.IGNORECASE)  # "no allergies" denies it
# a food to keep out: "no peanuts" is the need itself, so these count whatever is said before them
_ALLERGEN = re.compile(r"\bgluten\b|\bnuts?\b|\bpeanuts?\b|\bshellfish\b|\bseafood\b|\blactose\b|\bdairy\b|\beggs?\b",
                       re.IGNORECASE)


def enabled() -> bool:
    return os.getenv(SETTING, "true").strip().lower() not in {"false", "0", "no", "off"}


def cso_on(state: GraphState) -> bool:
    """this turn may call a CSO into the chat (the WhatsApp webhook says so in the channel)."""
    return bool((state.get("channel") or {}).get("cso"))


def need_reason(message: str) -> str:
    """``halal`` when only halal words are said, else ``allergy`` (also for the "Halal or allergies" button)."""
    halal = _mentioned(_HALAL, message)
    allergy = _mentioned(_ALLERGY, message) or bool(_ALLERGEN.search(message or ""))
    return "halal" if halal and not allergy else "allergy"


def discloses_need(message: str) -> bool:
    """halal or an allergy is the customer's own need, not just asked about."""
    return mentions_need(message) and (not _QUESTION.search(message or "") or bool(_DISCLOSURE.search(message or "")))


def _customer(state: GraphState) -> bool:
    try:
        return actor_from_state(state).role == CUSTOMER_ROLE
    except (KeyError, TypeError):
        return True


def _mentioned(pattern: re.Pattern[str], message: str) -> bool:
    """The words are said, and not denied ("no allergies", "halal is not needed")."""
    for found in pattern.finditer(message or ""):
        before, after = message[:found.start()], message[found.end():]
        if not _NEGATION.search(before) and not _NOT_NEEDED_AFTER.search(after):
            return True
    return False


def mentions_need(message: str) -> bool:
    """Halal or an allergy is asked for (any step)."""
    return _mentioned(_NEED, message)


def should_ask(draft: dict, state: GraphState) -> bool:
    """The question comes once, when a customer's order starts (before a menu is chosen)."""
    return (enabled() and _customer(state) and draft.get("order_type") == "MENU" and DIET not in draft
            and draft.get("order_status") != "CONFIRMED" and not draft.get("menu") and not draft.get(HELD)
            and not draft.get("billing_address"))


def ask_first(draft: dict, state: GraphState) -> str | None:
    """The dietary question as the order's next question (the stage becomes "dietary"); None when not asked."""
    if not should_ask(draft, state):
        return None
    draft["stage"] = STAGE
    return QUESTION


def holds(draft: dict, state: GraphState) -> bool:
    """Halal or an allergy said at a later step of an order that isn't confirmed: the order pauses. on a turn
    that may call a CSO in, only when the customer discloses the need (a question is answered as usual)."""
    message = state["message"] or ""
    if (state.get("channel") or {}).get("cso_active"):  # a CSO is dealing with the needs already
        return False
    said = discloses_need(message) if cso_on(state) else mentions_need(message)
    return (enabled() and _customer(state) and draft.get("stage") != STAGE
            and draft.get("order_status") != "CONFIRMED" and said)


def hold(draft: dict, state: GraphState | None = None) -> tuple[list[str], dict]:
    """The order pauses. on a turn that may call a CSO in, the CSO is called (``cso_reason``) instead of the
    email being given."""
    draft[HELD] = {"stage": draft.get("stage")}
    draft["stage"] = STAGE
    if state is not None and cso_on(state):
        draft[HELD]["cso"] = need_reason(state["message"] or "")
        return [CSO_ANNOUNCE], {"ui": None, "quick_replies": []}
    return [HELD_TEXT], {"ui": None, "quick_replies": [CONTINUE]}


def lift_hold(draft: dict) -> bool:
    """a CSO acts on an order paused for halal or allergy needs (shows menus, edits, confirms): the
    CSO is dealing with the needs, so the pause ends and the order is back at the step it paused on. False when the
    order wasn't paused."""
    held = draft.pop(HELD, None)
    if not held:
        return False
    draft.pop(VEG_SHOWN, None)
    draft[DIET] = "cso"
    back = held.get("stage") if isinstance(held, dict) else None
    draft["stage"] = back if back and back != STAGE else resume_stage(draft)
    return True


def cso_reason(draft: dict, state: GraphState) -> str | None:
    """why this turn calls a CSO in (the order is paused for a disclosed halal or allergy need), or None."""
    held = draft.get(HELD)
    return str(held["cso"]) if cso_on(state) and isinstance(held, dict) and held.get("cso") else None


def _veg_menus(deps: GraphDeps, state: GraphState) -> list[tuple[dict, dict]]:
    actor = actor_from_state(state)
    found = []
    for group in deps.catalogue.menu_groups(actor):
        for menu in deps.catalogue.menus(group["reference_code"], actor):
            if _VEG_MENU.search(str(label(menu)).replace("_", " ")):
                found.append((group, menu))
    return found


def _veg_list(deps: GraphDeps, state: GraphState, draft: dict) -> tuple[list[str], dict]:
    menus = _veg_menus(deps, state)
    if not menus:
        return [VEG_NONE], {"ui": None, "quick_replies": [NO_NEEDS]}
    draft[VEG_SHOWN] = True
    names = "\n".join(f"• {display_name(label(m))}" for _g, m in menus)
    text = (f"Our vegetarian menus are these:\n{names}\n\nTap one to use it for your order. If you'd like something "
            f"else vegetarian, please email our team at {SALES_EMAIL} and they'll help you.")
    cards = [{"title": display_name(label(m)), "value": f"{VEG_ID}{g['reference_code']}{_SEPARATOR}{m['reference_code']}",
              "facts": []} for g, m in menus][:9]
    cards.append({"title": VEG_CARD_NO, "value": NO_NEEDS, "facts": ["Our usual menus"]})
    return [text], {"ui": {"type": "choice_cards", "level": "menu", "title": "Vegetarian menus", "cards": cards},
                    "quick_replies": []}


def _carry_on(deps: GraphDeps, draft: dict, state: GraphState, lead: str) -> list[str]:
    from .identify_customer import (
        next_question,  # here: identify_customer imports this module
    )

    held = draft.pop(HELD, None)
    draft.pop(VEG_SHOWN, None)
    back = (held or {}).get("stage")
    draft["stage"] = back if back and back != STAGE else resume_stage(draft)
    return [lead, next_question(deps, draft, state)]


def answer(state: GraphState, deps: GraphDeps, draft: dict) -> tuple[list[str], dict | None]:
    """The reply to a message at the dietary step: (parts, its own buttons / list, or None for the step's own)."""
    message = (state["message"] or "").strip()
    if message.startswith(VEG_ID):  # a vegetarian menu tapped: kept for the order
        codes = [part.strip() for part in message[len(VEG_ID):].split(_SEPARATOR.strip())]
        chosen = next(((g, m) for g, m in _veg_menus(deps, state)
                       if len(codes) > 1 and g["reference_code"] == codes[0] and m["reference_code"] == codes[1]), None)
        if chosen is None:
            return _veg_list(deps, state, draft)
        draft[DIET] = "vegetarian"
        draft[EXPLORED_MENU] = {"group": chosen[0]["reference_code"], "menu": chosen[1]["reference_code"]}
        return _carry_on(deps, draft, state, f"Great choice: {display_name(label(chosen[1]))}. "
                                             "I'll keep this menu for your order."), None
    if draft.get(HELD):  # paused for halal or allergies
        if message == CONTINUE or (_CONTINUE.search(message) and not mentions_need(message)):
            draft[DIET] = "continued"
            return _carry_on(deps, draft, state, CARRY_ON), None
        if cso_on(state):  # still paused (e.g. the CSO chat was lost in a restart): call one in again
            draft[HELD].setdefault("cso", need_reason(message))
            return [CSO_ANNOUNCE], {"ui": None, "quick_replies": []}
        return [STILL_HELD], {"ui": None, "quick_replies": [CONTINUE]}
    if message == HALAL_ALLERGY or _mentioned(_NEED, message) or _mentioned(_NEED_HERE, message):
        draft.pop(VEG_SHOWN, None)
        draft[HELD] = {"stage": None}
        if cso_on(state):  # the answer to "any dietary needs?" is a disclosure: a CSO is called in
            draft[HELD]["cso"] = need_reason(message)
            return [CSO_ANNOUNCE], {"ui": None, "quick_replies": []}
        return [HELD_TEXT], {"ui": None, "quick_replies": [CONTINUE]}
    if message == VEGETARIAN or _mentioned(_VEG, message):
        return _veg_list(deps, state, draft)
    denied = bool(_NEED.search(message) or _NEED_HERE.search(message))  # said, and all of it denied above
    if message in {NO_NEEDS, VEG_CARD_NO} or _NONE.match(message) or (denied and not _VEG.search(message)):
        draft[DIET] = "none"
        return _carry_on(deps, draft, state, NOTED_NONE), None
    if draft.get(VEG_SHOWN):  # a vegetarian menu typed by name
        typed = f" {deps.catalogue.normalize(message)} "
        named = [(g, m) for g, m in _veg_menus(deps, state)
                 if f" {deps.catalogue.normalize(display_name(label(m)))} " in typed]
        if len(named) == 1:
            state = {**state, "message": f"{VEG_ID}{named[0][0]['reference_code']}{_SEPARATOR}"
                                         f"{named[0][1]['reference_code']}"}
            return answer(state, deps, draft)
        return _veg_list(deps, state, draft)
    return [UNCLEAR, QUESTION], None


__all__ = ["CHOICES", "CONTINUE", "DIET", "HELD", "QUESTION", "STAGE", "answer", "ask_first", "cso_on", "cso_reason",
           "discloses_need", "hold", "holds", "lift_hold", "mentions_need", "need_reason", "should_ask"]
