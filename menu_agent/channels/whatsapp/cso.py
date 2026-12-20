"""CSO live chat on WhatsApp.

A customer service officer (CSO) working on the booking system's "Live Chat" page joins the customer's own WhatsApp chat, instead
of the customer being sent to our team's email. the booking system calls the ``/cso/*`` API (``api/cso``); ``CsoDesk`` keeps the
chats. On only with ``MENU_AGENT_CSO_HANDOFF=true``; off, nothing here runs and the email behaviour stays.

* ``invite``: the chat waits for a CSO (``invited``), with a reason; the booking system is told (``MENU_AGENT_CSO_EVENTS_URL``).
* ``claim``: a CSO takes it (``active``) and the agent stops answering in it. A CSO may hold several chats at once
  (``MENU_AGENT_CSO_MAX_CHATS``, 0 = no limit).
* While active, the customer's messages go to the CSO and the CSO's go to the customer.
* A CSO who steps away ``release``s the chat (back to the queue), ``transfer``s it to another CSO, or goes offline
  (their chats go back to the queue). ``handback``: the agent carries on from the order as it is.

The chats are kept here, in the app's one process (as ``live_call.LiveCalls``), and written to the session row
(``set_cso_state``, db/fabric/006) so the queue survives a restart. Raw numbers stay in memory only: after a
restart a chat is linked to its number again by the number's keyed hash when the customer next writes. the booking system only
ever sees the session id.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from ...api.facade import graph_engine_for
from ...conversation.nodes.explore import ORDER_ID
from ...domain import pricing
from ...domain import recommendation as recs
from ...domain.access import ActorContext
from ...domain.catalogue import label
from ...domain.field_specs import FIELD_BY_NAME, REVIEW_STAGE
from ...domain.policies import validate_candidate
from ...domain.validators import value_problem
from ...integrations.storage.sqlite_backend import session_summary
from ...presentation import replies
from ...presentation.copy import (
    CSO_HANDED_BACK,
    CSO_JOINED,
    CSO_MENUS,
    CSO_STEPPED_AWAY,
    CSO_TAKING_OVER,
)
from ...presentation.ui_blocks import display_name
from ...services.customer_session import channel_user_hash, identity_key
from .client import WhatsAppSendError
from .config import WhatsAppConfigurationError

logger = logging.getLogger(__name__)

SETTING = "MENU_AGENT_CSO_HANDOFF"
MAX_CHATS_SETTING = "MENU_AGENT_CSO_MAX_CHATS"
EVENTS_URL_SETTING = "MENU_AGENT_CSO_EVENTS_URL"   # the booking system's address for our events (the order UI team: webhook, then SSE)
EVENTS_KEY_SETTING, EVENTS_KEY_HEADER = "MENU_AGENT_WEB_KEY", "X-Menu-Agent-Key"  # the same shared key as
TRUE = {"1", "true", "yes", "on"}

REASONS = ("customer_request", "allergy", "halal", "stuck_step", "validation_failures")
AVAILABILITY = ("available", "standby", "offline")
MAX_MESSAGE = 4000
MAX_CARDS, MAX_LISTED = 10, 50   # menu cards in one message (WhatsApp's list limit); menus listed to the CSO
NOT_EDITABLE = frozenset({"order_type"})  # the CSO's edits take every order detail but the order type
CONFIRM_TEXT = "Confirm"                   # the phrase the confirmation guard takes (policies.is_confirmation)
MENU_SEPARATOR = " | "                     # nodes/explore.py's "Order menu: <group> | <menu>"
# What the CSO sees of the order so far (``summary``)
ORDER_FIELDS = ("order_status", "stage", "order_type", "contact_type", "customer_name", "occasion", "event_date",
                "eating_time", "packs_count", "budget_per_pax", "delivery_type", "delivery_date", "delivery_time_from",
                "delivery_address", "delivery_postal_code", "lift_available", "menu_group", "menu", "dishes",
                "addons", "special_instruction", "confirmed_by")


def enabled() -> bool:
    return os.getenv(SETTING, "").strip().lower() in TRUE


def max_chats() -> int:
    try:
        return max(0, int(os.getenv(MAX_CHATS_SETTING, "").strip() or 0))
    except ValueError:
        return 0


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds") if moment else None


def _moment(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)) if moment else None


def _number_hash(number: str) -> str | None:
    key = identity_key()
    return channel_user_hash(number, key) if key else None


def _first_name(name: str | None) -> str:
    return (name or "").split()[0] if (name or "").split() else "A colleague"


def _confirmed(result: dict[str, Any] | None) -> bool:
    """The turn confirmed and saved the order (as ``webhook.just_confirmed``)."""
    state = (result or {}).get("order_state") or {}
    return (result or {}).get("order_persistence") == "saved" and state.get("order_status") == "CONFIRMED"


class CsoError(Exception):
    """Why a CSO action can't be done (``code``): not_found, not_waiting, not_yours, unavailable, at_capacity,
    unknown_agent, unreachable, not_sent, bad_request."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass
class Handoff:
    """One chat that waits for, or is with, a CSO."""

    session_id: str
    reason: str
    status: str = "invited"                # invited / active
    invited_at: datetime = field(default_factory=_now)
    number_hash: str | None = None
    actor_id: str | None = None
    actor_name: str | None = None
    joined_at: datetime | None = None
    unsaved: list[dict[str, Any]] = field(default_factory=list)  # messages the session row couldn't take yet


@dataclass
class Agent:
    """A CSO as this process knows them (from their calls to the API)."""

    actor_id: str
    name: str | None = None
    availability: str = "available"
    chats: set[str] = field(default_factory=set)


def post_event(payload: dict[str, Any]) -> None:
    """Send one event to the booking system (``MENU_AGENT_CSO_EVENTS_URL``); nothing when it isn't set. Failures are logged."""
    url = os.getenv(EVENTS_URL_SETTING, "").strip()
    if not url:
        return
    headers = {EVENTS_KEY_HEADER: os.getenv(EVENTS_KEY_SETTING, "").strip()}
    try:
        httpx.post(url, json=payload, headers=headers, timeout=5.0).raise_for_status()
    except httpx.HTTPError as error:
        logger.warning("cso_event_not_sent type=%s category=%s", payload.get("type"), type(error).__name__)


def in_background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True).start()


class CsoDesk:
    """The chats waiting for or with a CSO, and the CSOs. Shared by the WhatsApp webhook (worker threads, each
    holding its number's lock) and the ``/cso`` API. State changes happen under ``_lock``; messages to the customer
    are sent afterwards, under the number's lock, so the two locks are never taken the other way round."""

    def __init__(self, conversation: Any, clock: Callable[[], datetime] = _now) -> None:
        self.conversation = conversation
        self.clock = clock
        self.post: Callable[[dict[str, Any]], None] = post_event
        self.run_later: Callable[[Callable[[], None]], None] = in_background  # tests run it at once
        self._lock = threading.RLock()
        self._handoffs: dict[str, Handoff] = {}
        self._agents: dict[str, Agent] = {}
        self._numbers: dict[str, str] = {}     # session id -> number (memory only)
        self._sessions: dict[str, str] = {}    # number -> session id

    # ------------------------------------------------------------------------- the customer's side (webhook)
    def handoff_for(self, number: str) -> Handoff | None:
        """The chat of this number that waits for or is with a CSO, or None."""
        with self._lock:
            session_id = self._sessions.get(number)
            if session_id is None and self._handoffs:  # after a restart: found again by the number's hash
                number_hash = _number_hash(number)
                found = next((h for h in self._handoffs.values()
                              if number_hash and h.number_hash == number_hash and h.session_id not in self._numbers),
                             None)
                if found is not None:
                    self._link(found.session_id, number)
                    session_id = found.session_id
            return self._handoffs.get(session_id) if session_id else None

    def invite(self, session_id: str, number: str, reason: str) -> tuple[Handoff, bool]:
        """The chat now waits for a CSO: (its handoff, True when it wasn't waiting or with one already)."""
        if reason not in REASONS:
            raise ValueError(f"Unknown CSO reason: {reason}")
        with self._lock:
            current = self._handoffs.get(session_id)
            if current is not None:
                self._link(session_id, number)
                return current, False
            handoff = Handoff(session_id, reason, invited_at=self.clock(), number_hash=_number_hash(number))
            self._handoffs[session_id] = handoff
            self._link(session_id, number)
        self._save(session_id, cso_status="invited", cso_reason=reason, cso_invited_at=handoff.invited_at,
                   cso_actor_id=None, cso_joined_at=None, cso_ended_at=None)
        logger.info("cso_invited reason=%s", reason)
        self._event("invite", handoff)
        return handoff, True

    def from_customer(self, number: str, text: str) -> Handoff | None:
        """A customer's message while their chat waits for or is with a CSO: kept for the CSO and sent to the booking system.
        None when the chat isn't with a CSO (the agent answers as usual)."""
        handoff = self.handoff_for(number)
        if handoff is None:
            return None
        self._keep(handoff, {"role": "user", "content": text, "at": _iso(self.clock())})
        self._event("customer_message", handoff, text=text)
        return handoff

    def cancel(self, number: str) -> Handoff | None:
        """The customer carries on without a CSO (only while the chat waits); None when it doesn't wait."""
        with self._lock:
            handoff = self.handoff_for(number)
            if handoff is None or handoff.status != "invited":
                return None
            self._drop(handoff)
        self._save(handoff.session_id, cso_status="none", cso_ended_at=self.clock())
        self._event("cancelled", handoff)
        return handoff

    def available_now(self) -> bool:
        """a CSO could take a new chat right now (Available, and under the chat limit)."""
        limit = max_chats()
        with self._lock:
            return any(a.availability == "available" and (not limit or len(a.chats) < limit)
                       for a in self._agents.values())

    # ------------------------------------------------------------------------- the CSO's side (/cso API)
    def agent(self, actor: ActorContext) -> Agent:
        """The CSO behind ``actor`` (first seen: available); their name is kept up to date."""
        with self._lock:
            agent = self._agents.setdefault(str(actor.actor_id), Agent(str(actor.actor_id)))
            agent.name = actor.name or agent.name
            return agent

    def queue(self, actor: ActorContext) -> dict[str, Any]:
        """The chats waiting for a CSO (oldest first) and this CSO's own chats."""
        with self._lock:
            agent = self.agent(actor)
            waiting = sorted((h for h in self._handoffs.values() if h.status == "invited"), key=lambda h: h.invited_at)
            mine = sorted((h for h in self._handoffs.values()
                           if h.status == "active" and h.actor_id == agent.actor_id), key=lambda h: h.invited_at)
            availability = agent.availability
        return {"availability": availability, "waiting": [self._card(h) for h in waiting],
                "mine": [self._card(h) for h in mine]}

    def claim(self, session_id: str, actor: ActorContext) -> dict[str, Any]:
        with self._lock:
            agent = self.agent(actor)
            handoff = self._get(session_id)
            if handoff.status != "invited":
                raise CsoError("not_waiting", "Another CSO already has this chat.")
            self._check_can_take(agent)
            handoff.status, handoff.actor_id, handoff.actor_name = "active", agent.actor_id, agent.name
            handoff.joined_at = self.clock()
            agent.chats.add(session_id)
            number = self._numbers.get(session_id)
        self._save(session_id, cso_status="active", cso_actor_id=agent.actor_id, cso_joined_at=handoff.joined_at,
                   cso_involved=1)
        self._mark(session_id, number, agent.actor_id)
        if number:
            self._send(number, CSO_JOINED.format(name=_first_name(agent.name)))
        logger.info("cso_claimed reason=%s", handoff.reason)
        self._event("claimed", handoff)
        return self._card(handoff)

    def message(self, session_id: str, actor: ActorContext, text: str) -> dict[str, Any]:
        """The CSO's message, sent to the customer's WhatsApp."""
        text = (text or "").strip()
        if not text or len(text) > MAX_MESSAGE:
            raise CsoError("bad_request", f"A message is 1 to {MAX_MESSAGE} characters.")
        with self._lock:
            handoff = self._mine(session_id, actor)
            number = self._numbers.get(session_id)
        if not number:
            raise CsoError("unreachable", "The customer hasn't written since the agent restarted; wait for them.")
        self._send(number, text, strict=True)
        entry = {"role": "cso", "content": text, "author": handoff.actor_id, "at": _iso(self.clock())}
        self._keep(handoff, entry)
        return entry

    def release(self, session_id: str, actor: ActorContext) -> dict[str, Any]:
        """Back to the queue for another CSO (the CSO steps away)."""
        with self._lock:
            handoff = self._mine(session_id, actor)
            number = self._unassign(handoff)
        self._requeued(handoff, number)
        return self._card(handoff)

    def transfer(self, session_id: str, actor: ActorContext, to_actor_id: str) -> dict[str, Any]:
        """To another CSO, who must be available (and under the chat limit)."""
        with self._lock:
            handoff = self._mine(session_id, actor)
            target = self._agents.get(str(to_actor_id or ""))
            if target is None or target.actor_id == handoff.actor_id:
                raise CsoError("unknown_agent", "Choose another CSO who is signed in to Live Chat.")
            self._check_can_take(target)
            self._agents[str(handoff.actor_id)].chats.discard(session_id)
            target.chats.add(session_id)
            handoff.actor_id, handoff.actor_name = target.actor_id, target.name
            number = self._numbers.get(session_id)
        self._save(session_id, cso_actor_id=target.actor_id)
        self._mark(session_id, number, target.actor_id)
        if number:
            self._send(number, CSO_TAKING_OVER.format(name=_first_name(target.name)))
        self._event("transferred", handoff)
        return self._card(handoff)

    def handback(self, session_id: str, actor: ActorContext) -> dict[str, Any]:
        """The agent carries on from the order as it is; the customer sees the step the order is on."""
        with self._lock:
            handoff = self._mine(session_id, actor)
            number = self._numbers.get(session_id)
            self._drop(handoff)
        self._save(session_id, cso_status="ended", cso_ended_at=self.clock())
        if number:
            self._send(number, CSO_HANDED_BACK, show_step=True)
        logger.info("cso_handed_back reason=%s", handoff.reason)
        self._event("handed_back", handoff)
        return {**self._card(handoff), "cso_status": "ended"}

    def set_availability(self, actor: ActorContext, availability: str) -> dict[str, Any]:
        """available / standby (keeps their chats, takes no new one) / offline (their chats go back to the queue)."""
        if availability not in AVAILABILITY:
            raise CsoError("bad_request", f"Availability is one of {', '.join(AVAILABILITY)}.")
        with self._lock:
            agent = self.agent(actor)
            agent.availability = availability
            released = [(self._handoffs[s], self._unassign(self._handoffs[s]))
                        for s in sorted(agent.chats) if availability == "offline" and s in self._handoffs]
        for handoff, number in released:
            self._requeued(handoff, number)
        return {"availability": availability, "released": [h.session_id for h, _number in released]}

    def summary(self, session_id: str, actor: ActorContext) -> dict[str, Any]:
        """Why the CSO was called, the order so far, and the conversation."""
        with self._lock:
            self.agent(actor)
            handoff = self._get(session_id)
            unsaved = list(handoff.unsaved)
        state, conversation = self._saved(session_id)
        estimate = pricing.estimate(state) if state else None
        return {**self._card(handoff, state),
                "order": {k: state[k] for k in ORDER_FIELDS if state.get(k) not in (None, "", [], {})},
                "estimate": {"subtotal": str(estimate.subtotal), "gst": str(estimate.gst),
                             "total": str(estimate.total)} if estimate else None,
                "transcript": [*conversation, *unsaved]}

    # ------------------------------------------------------------------------- the CSO and the order
    def catalogue(self, session_id: str, actor: ActorContext, group: str | None = None,
                  query: str | None = None) -> dict[str, Any]:
        """Our public menus, as the customer can order them: the menu groups; a group's menus; or menus whose name
        has ``query`` (any group). Halal or allergen facts aren't in the catalogue: the CSO judges by the menus."""
        with self._lock:
            self.agent(actor)
            self._get(session_id)
        catalogue, public = self._catalogue(), ActorContext.anonymous_customer()
        groups = list(catalogue.menu_groups(public))
        if not group and not query:
            return {"groups": [{"group": str(g["reference_code"]), "name": replies.group_name(g)} for g in groups]}
        wanted = " ".join(str(query or "").lower().split())
        menus = []
        for g in groups:
            if group and str(g["reference_code"]) != group:
                continue
            for m in catalogue.menus(g["reference_code"], public):
                name = display_name(label(m))
                if wanted and wanted not in f"{name} {label(m)} {m.get('reference_code')}".lower().replace("_", " "):
                    continue
                menus.append({"group": str(g["reference_code"]), "group_name": replies.group_name(g),
                              "menu": str(m["reference_code"]), "name": name, "details": recs.menu_details(m) or None})
        return {"menus": menus[:MAX_LISTED]}

    def present(self, session_id: str, actor: ActorContext, menus: list[dict[str, Any]],
                note: str | None = None) -> dict[str, Any]:
        """Menu cards to the customer's WhatsApp. A tap is the customer's choice: it goes into the order through the
        agent's own menu step ("Order this menu": still offered, fits the guests and the delivery), not here."""
        with self._lock:
            handoff = self._mine(session_id, actor)
            number = self._numbers.get(session_id)
        if not number:
            raise CsoError("unreachable", "The customer hasn't written since the agent restarted; wait for them.")
        if not menus or len(menus) > MAX_CARDS:
            raise CsoError("bad_request", f"Send 1 to {MAX_CARDS} menus.")
        catalogue, public = self._catalogue(), ActorContext.anonymous_customer()
        groups = {str(g["reference_code"]): g for g in catalogue.menu_groups(public)}
        cards, names = [], []
        for item in menus:
            group = groups.get(str(item.get("group") or ""))
            menu = next((m for m in catalogue.menus(group["reference_code"], public)
                         if str(m["reference_code"]) == str(item.get("menu") or "")), None) if group else None
            if menu is None:
                raise CsoError("bad_request", f"Not on our menus: {item.get('group')} / {item.get('menu')}.")
            details = recs.menu_details(menu)
            names.append(display_name(label(menu)))
            cards.append({"title": names[-1], "value": f"{ORDER_ID}{group['reference_code']}{MENU_SEPARATOR}"
                                                       f"{menu['reference_code']}",
                          "facts": details.split(" · ") if details else []})
        body = (note or "").strip()[:MAX_MESSAGE] or CSO_MENUS
        with self.conversation.sessions.lock_for(number):
            self.conversation.send_cards(number, body, {"type": "choice_cards", "level": "menu", "title": "Menus",
                                                        "cards": cards})
        self._keep(handoff, {"role": "cso", "content": body + "\n" + "\n".join(f"• {n}" for n in names),
                             "author": handoff.actor_id, "at": _iso(self.clock())})
        return {"presented": [{"title": c["title"], "value": c["value"]} for c in cards]}

    def edit(self, session_id: str, actor: ActorContext, field_name: str, value: Any) -> dict[str, Any]:
        """One order detail changed by the CSO, through the agent's own checks (the value, the calendar and the
        other details, then what depends on it). The customer is told what changed."""
        with self._lock:
            handoff = self._mine(session_id, actor)
            number = self._numbers.get(session_id)
        if not number:
            raise CsoError("unreachable", "The customer hasn't written since the agent restarted; wait for them.")
        spec = FIELD_BY_NAME.get(field_name)
        text = " ".join(str(value if value is not None else "").split())
        if spec is None or field_name in NOT_EDITABLE or not text:
            raise CsoError("bad_request", "Choose an order detail and give its new value.")
        state, _conversation = self._saved(session_id)
        if state.get("order_status") == "CONFIRMED":
            raise CsoError("not_ready", "This order is confirmed and can't be changed here.")
        accepted, parsed = validate_candidate(field_name, text)
        if not accepted:
            raise CsoError("rejected", f"That isn't a valid {spec.label.lower()}.")
        problem = value_problem(field_name, parsed, {**state, field_name: parsed})
        if problem:
            raise CsoError("rejected", str(problem))
        old = state.get(field_name)
        if old == parsed:
            return {"changed": False, "field": field_name, "value": parsed}
        with self.conversation.sessions.lock_for(number):
            result = self.conversation.cso_order_turn(number, f"[CSO] {spec.label}: {text}", None, handoff.actor_id,
                                                      edit={"field": field_name, "value": text})
            after, _conversation = self._saved(session_id)
            if result is None or after.get(field_name) != parsed:
                raise CsoError("rejected", str((result or {}).get("reply") or "The change wasn't taken."))
            self.conversation.send_text_safely(number, replies.updated([(field_name, spec.label, old, parsed)]))
        self._event("order_updated", handoff, field=field_name, stage=after.get("stage"))
        return {"changed": True, "field": field_name, "value": parsed, "stage": after.get("stage"),
                "reply": result.get("reply")}

    def confirm(self, session_id: str, actor: ActorContext) -> dict[str, Any]:
        """The CSO confirms the order on the customer's behalf, through the agent's own confirmation (the review,
        the guest minimum, the business rules, the booking hand-off), as if the customer had said "Confirm"; the
        customer gets the usual confirmation. Recorded as ``confirmed_by`` = cso."""
        with self._lock:
            handoff = self._mine(session_id, actor)
            number = self._numbers.get(session_id)
        if not number:
            raise CsoError("unreachable", "The customer hasn't written since the agent restarted; wait for them.")
        state, _conversation = self._saved(session_id)
        if state.get("order_status") == "CONFIRMED":
            raise CsoError("not_ready", "This order is already confirmed.")
        if state.get("stage") != REVIEW_STAGE:
            raise CsoError("not_ready", f"The order isn't complete yet (it's at the {state.get('stage')} step).")
        with self.conversation.sessions.lock_for(number):
            result = None
            for _attempt in (1, 2):  # the first may only show the order's review (the confirmation guard's rule)
                result = self.conversation.cso_order_turn(number, CONFIRM_TEXT, None, handoff.actor_id, confirm=True)
                if result is None or _confirmed(result):
                    break
            if not _confirmed(result):
                raise CsoError("not_ready", str((result or {}).get("reply") or "The order couldn't be confirmed."))
            self.conversation.send_reply(number, result)
        self._save(session_id, confirmed_by="cso")
        reference = ((result or {}).get("order_state") or {}).get("fabric_order_id")
        logger.info("cso_confirmed reason=%s", handoff.reason)
        self._event("order_confirmed", handoff, order_reference=reference)
        return {"confirmed": True, "order_reference": reference}

    def order_changed(self, number: str, text: str, result: dict[str, Any]) -> None:
        """The customer changed the order (a tap or a form) while a CSO is in the chat: the booking system is told."""
        handoff = self.handoff_for(number)
        if handoff is not None:
            self._event("order_updated", handoff, text=text, stage=(result.get("order_state") or {}).get("stage"),
                        reply=result.get("reply"))

    def restore(self) -> int:
        """After a restart: the chats waiting for or with a CSO, from the session rows. Returns how many."""
        store = getattr(self.conversation.chat_service, "customer_store", None)
        if store is None or not hasattr(store, "cso_sessions"):
            return 0
        rows = store.cso_sessions()
        with self._lock:
            for row in rows:
                handoff = Handoff(row["session_id"], row.get("cso_reason") or "customer_request",
                                  status=row["cso_status"], invited_at=_moment(row.get("cso_invited_at")) or _now(),
                                  number_hash=row.get("channel_user_hash"), actor_id=row.get("cso_actor_id"),
                                  joined_at=_moment(row.get("cso_joined_at")))
                self._handoffs[handoff.session_id] = handoff
                if handoff.status == "active" and handoff.actor_id:
                    self._agents.setdefault(handoff.actor_id, Agent(handoff.actor_id)).chats.add(handoff.session_id)
        return len(rows)

    # ------------------------------------------------------------------------- inside
    def _get(self, session_id: str) -> Handoff:
        handoff = self._handoffs.get(session_id)
        if handoff is None:
            raise CsoError("not_found", "This chat isn't waiting for or with a CSO.")
        return handoff

    def _mine(self, session_id: str, actor: ActorContext) -> Handoff:
        handoff = self._get(session_id)
        if handoff.status != "active" or handoff.actor_id != str(actor.actor_id):
            raise CsoError("not_yours", "Claim this chat first.")
        return handoff

    def _check_can_take(self, agent: Agent) -> None:
        if agent.availability != "available":
            raise CsoError("unavailable", "Set your status to Available to take a chat.")
        limit = max_chats()
        if limit and len(agent.chats) >= limit:
            raise CsoError("at_capacity", f"You already have {limit} chats.")

    def _link(self, session_id: str, number: str) -> None:
        self._numbers[session_id] = number
        self._sessions[number] = session_id

    def _unassign(self, handoff: Handoff) -> str | None:
        """Back to waiting (under ``_lock``); the number, when known."""
        agent = self._agents.get(str(handoff.actor_id))
        if agent is not None:
            agent.chats.discard(handoff.session_id)
        handoff.status, handoff.actor_id, handoff.actor_name, handoff.joined_at = "invited", None, None, None
        return self._numbers.get(handoff.session_id)

    def _requeued(self, handoff: Handoff, number: str | None) -> None:
        self._save(handoff.session_id, cso_status="invited", cso_actor_id=None, cso_joined_at=None)
        if number:
            self._send(number, CSO_STEPPED_AWAY)
        self._event("released", handoff)

    def _drop(self, handoff: Handoff) -> None:
        """No longer waiting for or with a CSO (under ``_lock``)."""
        self._handoffs.pop(handoff.session_id, None)
        agent = self._agents.get(str(handoff.actor_id))
        if agent is not None:
            agent.chats.discard(handoff.session_id)
        number = self._numbers.pop(handoff.session_id, None)
        if number is not None and self._sessions.get(number) == handoff.session_id:
            del self._sessions[number]

    def _catalogue(self) -> Any:
        """The catalogue the conversation graph reads (the same snapshot and rules as the agent)."""
        return graph_engine_for(self.conversation.chat_service).deps.catalogue

    def _mark(self, session_id: str, number: str | None, actor_id: str | None) -> None:
        """The order in memory records the CSO (the booking hand-off carries it), in order with the number's turns.
        A CSO's turn of the order records it too (``escalation.cso_marks``), also after a restart."""
        def mark() -> None:
            draft = self.conversation.chat_service.sessions.get(session_id)
            if draft is not None and draft.get("order_status") != "CONFIRMED":
                draft["cso_involved"], draft["cso_actor_id"] = True, actor_id

        if number:
            with self.conversation.sessions.lock_for(number):
                mark()
        else:
            mark()

    def _send(self, number: str, text: str, *, strict: bool = False, show_step: bool = False) -> None:
        """A message to the customer, in order with the webhook's turns (the number's lock)."""
        with self.conversation.sessions.lock_for(number):
            try:
                self.conversation.send_cso_text(number, text)
            except (WhatsAppSendError, WhatsAppConfigurationError) as error:
                logger.warning("cso_message_not_sent category=%s", type(error).__name__)
                if strict:
                    raise CsoError("not_sent", "WhatsApp didn't take the message. Try again.") from error
                return
            if show_step:
                self.conversation.after_cso(number)

    def _save(self, session_id: str, **fields: Any) -> None:
        """The session row's CSO columns; a failure is logged and the chat goes on (held here)."""
        store = getattr(self.conversation.chat_service, "customer_store", None)
        if store is None or not hasattr(store, "set_cso_state"):
            return
        try:
            store.set_cso_state(session_id, **fields)
        except Exception as error:  # noqa: BLE001 - e.g. db/fabric/006 not run yet: the live chat still works
            logger.warning("cso_state_not_saved category=%s", type(error).__name__)

    def _keep(self, handoff: Handoff, entry: dict[str, Any]) -> None:
        """A message of the CSO chat into the session's conversation (held here when the row can't take it)."""
        store = getattr(self.conversation.chat_service, "fabric_store", None)
        saved = False
        if store is not None and hasattr(store, "append_conversation"):
            try:
                saved = store.append_conversation(handoff.session_id, entry)
            except Exception as error:  # noqa: BLE001 - kept in memory instead
                logger.warning("cso_message_not_saved category=%s", type(error).__name__)
        if not saved:
            with self._lock:
                handoff.unsaved.append(entry)
        self._touch(handoff.session_id)

    def _touch(self, session_id: str) -> None:
        """The conversation is in use: its in-memory session isn't expired while a CSO chats (24-hour TTL)."""
        seen = getattr(self.conversation.chat_service, "session_last_seen", None)
        if isinstance(seen, dict) and session_id in seen:
            seen[session_id] = time.monotonic()  # the clock ChatService uses

    def _saved(self, session_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """(the order state, the saved conversation) of a session."""
        chat = self.conversation.chat_service
        state = dict(chat.sessions.get(session_id) or {})
        conversation: list[dict[str, Any]] = []
        store = getattr(chat, "customer_store", None)
        if store is not None:
            try:
                row = store.load_session(session_id) or {}
            except Exception as error:  # noqa: BLE001 - the summary still shows what this process has
                logger.warning("cso_summary_read_failed category=%s", type(error).__name__)
                row = {}
            conversation = [m for m in row.get("conversation_json") or [] if isinstance(m, dict)]
            if not state and isinstance(row.get("state_json"), dict):
                state = row["state_json"]
        return state, conversation

    def _card(self, handoff: Handoff, state: dict[str, Any] | None = None) -> dict[str, Any]:
        """How the booking system lists a chat: never the number."""
        if state is None:
            state = dict(self.conversation.chat_service.sessions.get(handoff.session_id) or {})
        return {"session_id": handoff.session_id, "cso_status": handoff.status, "cso_reason": handoff.reason,
                "cso_actor_id": handoff.actor_id, "label": state.get("customer_name") or "WhatsApp customer",
                "order_summary": session_summary(state) if state else None,
                "invited_at": _iso(handoff.invited_at), "joined_at": _iso(handoff.joined_at),
                "reachable": handoff.session_id in self._numbers}

    def _event(self, kind: str, handoff: Handoff, **extra: Any) -> None:
        payload = {"type": kind, "at": _iso(self.clock()), **self._card(handoff), **extra}
        self.run_later(lambda: self.post(payload))
