"""WhatsApp Cloud API webhook: one customer message → one agent turn → one reply.

Register ``https://<public address>/whatsapp/webhook`` in the Meta app (WhatsApp → Configuration) with
the same verify token as ``WHATSAPP_VERIFY_TOKEN`` and subscribe to ``messages``. With ``WHATSAPP_WEBHOOK_PATH_KEY``
set, the address is ``/whatsapp/webhook/<key>`` and the plain ``/whatsapp/webhook`` answers
404: another Meta app (another business's number) had this address as its callback URL.

* GET: Meta's one-time check of the URL (echo ``hub.challenge`` when the verify token matches).
* POST: incoming events. Meta gets 200 at once (it resends slow or failed deliveries); the turn runs
  in the background, through the same ``run_conversation_turn`` as the web chat.

Text messages, taps on the reply's buttons or list, and the intake forms as WhatsApp Flows (``flows.py``). Without ``MENU_AGENT_IDENTITY_KEY`` (or without the local customer
store) the number → session map lives in memory, so after a restart a new conversation starts. With both
 the number's conversation is found in ``stg_menu_agent_session`` by a keyed hash of the number,
its session key is derived from the secret, and repeated deliveries are checked against the saved message
ids, so a restart loses nothing. The number identifies the customer: no customer ID is typed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
from collections import OrderedDict
from datetime import date
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import PlainTextResponse

from menu_agent.domain.access import ActorContext, SessionAccessError
from menu_agent.services.chat_service import ChatService

from ...api.facade import run_conversation_turn
from ...conversation.nodes import dietary
from ...conversation.nodes.dietary import CONTINUE
from ...integrations.storage.sqlite_backend import (
    OPEN_STATUSES,
    has_details,
    is_phone_code,
)
from ...presentation.copy import (
    CHANGES_BY_EMAIL,
    CSO_ANNOUNCE,
    CSO_ASKED,
    CSO_BUSY,
    CSO_CARRY_ON,
    CSO_HELP,
    CSO_OFFER,
    CSO_RETRY,
    CSO_STILL_WAITING,
    CSO_STILL_WAITING_RETRY,
    TALK_TO_TEAM,
)
from ...services.customer_session import (
    channel_user_hash,
    identity_key,
    whatsapp_capability,
)
from ..live_call import (
    ALREADY_CALLING,
    CALL_AGAIN,
    CALL_CHOICE,
    CALL_CHOICE_BOTH,
    CALL_ENDED,
    CALL_FAILED,
    CALL_NO,
    CALL_REFUSED,
    CALL_TIME_UP,
    CALL_US_PAID,
    CALL_WAYS,
    CALL_YES,
    CALLING_YOU,
    CARRY_ON,
    CONNECTED,
    GET_CALL,
    LINK_ASK,
    LINK_BUTTON,
    LINK_DONE,
    NO_ANSWER,
    NO_ANSWER_CHAT,
    OPENING_QUESTION,
    SAY_LINKED,
    VOICEMAIL,
    CallbackRules,
    Callbacks,
    LiveCalls,
    call_number,
    call_us,
    callback_rules,
    e164,
    on_whatsapp_words,
    split_question,
    wants_call,
    wants_person,
)
from . import cso, flows
from .client import (
    CARD_SECTIONS,
    MAX_CARD_ROWS,
    MAX_INTERACTIVE_BODY,
    MORE_MENUS,
    TEMPLATE_CALL_OFFER,
    TEMPLATE_ORDER_CONFIRMED,
    WhatsAppSendError,
    cards_message,
    choices_message,
    location_text,
    send_payload,
    send_text,
    tapped_text,
    template_message,
    template_name,
)
from .config import WhatsAppConfigurationError, whatsapp_config

logger = logging.getLogger(__name__)

SEEN_MESSAGES = 1000  # Meta can deliver one message more than once
NOT_TEXT = "Sorry, I can only read text messages for now. Please type your message."
TURN_FAILED = "Sorry, something went wrong on our side. Please try again in a moment."
NEW_CONVERSATION = "I couldn't continue our earlier conversation, so let's start a new one."
# fix: a conversation past its 24 hours starts again; an unfinished order in it is kept
ORDER_KEPT = ("It's been a while, so let's start a new conversation. Your unfinished order is saved: tap My orders "
              "to carry on with it.")
FLOW_PROMPT = "Tap below to fill in the form in one go, or just type your answer."
CHOICES_PROMPT = "Tap an option below, or just type your answer."
FLOW_EMPTY = "I didn't get any details from the form. Please type your answer, or open the form again."
NOT_TEXT_FOR_CSO = "(The customer sent something that isn't text.)"  # what the CSO sees of a photo, sticker…


def signature_valid(body: bytes, header: str | None, app_secret: str) -> bool:
    """``X-Hub-Signature-256`` is ``sha256=<HMAC of the raw body with the app secret>``."""
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def place_call(to: str, rules: CallbackRules) -> str:
    """Twilio rings ``to`` (E.164) from TWILIO_PHONE_NUMBER; the call's SID. Imported on first use, so the
    WhatsApp channel needs no Twilio settings until callbacks are switched on."""
    from voice_agent.transports.twilio.config import load_twilio_settings  # Voice Agent package
    from voice_agent.transports.twilio.outbound import place_callback

    return place_callback(load_twilio_settings(), to, rules.max_minutes * 60, rules.detect_voicemail)


def in_background(work: Any) -> None:
    threading.Thread(target=work, daemon=True).start()


def incoming_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Customer messages in a webhook payload; delivery statuses (sent, read) are left out."""
    return [message
            for entry in payload.get("entry") or []
            for change in entry.get("changes") or []
            for message in (change.get("value") or {}).get("messages") or []]


def just_confirmed(result: dict[str, Any]) -> bool:
    """This turn confirmed and saved the order (checks the same)."""
    state = result.get("order_state") or {}
    return result.get("order_persistence") == "saved" and state.get("order_status") == "CONFIRMED"


class WhatsAppSessions:
    """Customer number → (session id, capability), one lock per number, and recent message ids."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[str, str | None]] = {}
        self._number_locks: dict[str, threading.Lock] = {}
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._stages: dict[str, str] = {}  # number -> the step the last reply asked (for Flow answers)

    def first_delivery(self, message_id: str) -> bool:
        with self._lock:
            if message_id in self._seen:
                return False
            self._seen[message_id] = None
            while len(self._seen) > SEEN_MESSAGES:
                self._seen.popitem(last=False)
            return True

    def lock_for(self, number: str) -> threading.Lock:
        with self._lock:
            return self._number_locks.setdefault(number, threading.Lock())

    def known(self, number: str) -> str | None:
        """This process's session for a number, if it has one."""
        with self._lock:
            entry = self._sessions.get(number)
            return entry[0] if entry else None

    def get(self, number: str) -> tuple[str, str | None]:
        """A stable session id per number (hashed: the raw number is never a session id)."""
        with self._lock:
            default = "whatsapp-" + hashlib.sha256(number.encode("utf-8")).hexdigest()[:32]
            return self._sessions.get(number, (default, None))

    def set(self, number: str, session_id: str, capability: str) -> None:
        with self._lock:
            self._sessions[number] = (session_id, capability)

    def remember_stage(self, number: str, stage: str | None) -> None:
        with self._lock:
            if stage:
                self._stages[number] = stage
            else:
                self._stages.pop(number, None)

    def stage(self, number: str) -> str | None:
        with self._lock:
            return self._stages.get(number)

    def restart(self, number: str) -> str:
        session_id = "whatsapp-" + secrets.token_hex(16)
        with self._lock:
            self._sessions[number] = (session_id, None)
        return session_id


class WhatsAppConversation:
    """One customer number's WhatsApp conversation: run a turn, send its reply. Shared by the webhook and the
    phone calls linked to a chat, so both work on the same order, one turn at a time per number."""

    def __init__(self, chat_service: ChatService, calls: LiveCalls | None = None) -> None:
        self.chat_service = chat_service
        self.sessions = WhatsAppSessions()
        self.calls = calls or LiveCalls()
        self._call_offered: set[str] = set()  # sessions that were shown the call number
        self._last_question: dict[str, str] = {}  # number -> the last question asked (said when a call links)
        self._held: dict[str, dict[str, Any]] = {}  # number -> the reply whose question waits for call or chat
        self._carried: dict[str, dict[str, Any]] = {}  # new session id -> the customer ID it starts with
        self._last_result: dict[str, dict[str, Any]] = {}  # number -> the step the chat shows now (hand-back)
        self.callbacks = Callbacks()                   # calls we placed to WhatsApp numbers
        self.place_call = place_call                   # tests swap these two
        self.run_later = in_background                 # the hand-back is sent off the call's event loop
        self.cso = cso.CsoDesk(self)                   # chats waiting for or with a CSO (MENU_AGENT_CSO_HANDOFF)
        self._cso_offered: set[str] = set()            # numbers just offered a CSO after refused answers

    def saved_conversations(self) -> tuple[Any, str | None]:
        """The customer store and the identity key, or (None, None) when either is missing."""
        store, key = getattr(self.chat_service, "customer_store", None), identity_key()
        return (store, key) if store is not None and key else (None, None)

    def open_fresh(self, number: str, carried: dict[str, Any], store: Any, key: str | None) -> None:
        """After "start a new order" (read by the model, decided in customer_request): the number moves to a
        fresh conversation that keeps the same customer ID. The earlier order was set aside there."""
        actor = ActorContext.anonymous_customer()
        session_id = self.sessions.restart(number)
        capability = whatsapp_capability(session_id, key) if store is not None else None
        issued = self.chat_service.prepare_session(session_id, actor, capability, new_capability=capability)
        self.chat_service._session(session_id).update(carried)
        self.sessions.set(number, session_id, issued)

    def run_turn(self, number: str, text: str, message_id: str | None = None, *,
                 cso_allowed: bool = True, cso_edit: dict[str, Any] | None = None,
                 cso_turn: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """The turn's result (its reply includes any note), or None for a message that was already answered.
        ``cso_allowed``: the turn may call a CSO in (not a linked call's turn). ``cso_turn``,
        a turn of the order while a CSO is in the chat ({"cso_actor_id", "cso_confirm"}); ``cso_edit``, the CSO's
        edit of one order detail."""
        actor = ActorContext.anonymous_customer()
        store, key = self.saved_conversations()
        channel: dict[str, Any] = {"channel": "WHATSAPP"}
        if cso_allowed and cso.enabled() and cso_turn is None:
            channel["cso"] = True  # read by conversation/escalation.py and nodes/dietary.py
        if cso_turn is not None:
            channel.update(cso_active=True, **cso_turn)  # read by escalation.cso_marks
        if store is not None:
            number_hash = channel_user_hash(number, key)
            channel["channel_user_hash"] = number_hash
            found = store.active_session_for_channel_user("WHATSAPP", number_hash)
            known = self.sessions.known(number)
            row = store.load_session(known) if known and not found else None
            if found:
                session_id = found["session_id"]
            elif known and (row is None or row.get("session_status") == "ACTIVE"):
                session_id = known
            else:  # no conversation, or the last one is finished (handed off): a new one
                session_id = "whatsapp-" + secrets.token_hex(16)
            self._carry_customer(session_id, store, number_hash)  # the number's customer, every turn
            if found and message_id and not store.first_delivery(session_id, message_id):
                return None
            capability = whatsapp_capability(session_id, key)
        else:
            session_id, capability = self.sessions.get(number)
        notes: list[str] = []
        for attempt in (1, 2):
            try:
                issued = self.chat_service.prepare_session(session_id, actor, capability,
                                                      new_capability=capability if store is not None else None)
                if session_id in self._carried:  # a conversation without a customer gets the number's
                    carried, draft = self._carried.pop(session_id), self.chat_service._session(session_id)
                    if not draft.get("customer_id"):
                        draft.update(carried)
                result = run_conversation_turn(self.chat_service, session_id, text, actor=actor,
                                               session_capability=issued, channel=channel, cso_edit=cso_edit)
                self.sessions.set(number, session_id, issued)
                if store is not None and message_id and not found:
                    store.first_delivery(session_id, message_id)  # a new conversation's first message (:
                    # a found conversation recorded it before the turn; recording it again cost a Fabric read)
                if result.get("new_conversation") is not None:
                    self.open_fresh(number, result["new_conversation"], store, key)
                    self.sessions.remember_stage(number, None)
                else:
                    self.sessions.remember_stage(number, (result.get("order_state") or {}).get("stage"))
                reply = "\n\n".join([*(note for note in notes if note), str(result.get("reply") or "")])
                return {**result, "reply": reply.strip()}
            except SessionAccessError:
                if attempt == 2:
                    raise
                old = session_id
                session_id = self.sessions.restart(number)
                capability = whatsapp_capability(session_id, key) if store is not None else None
                if store is not None:  # the new conversation keeps the number's customer
                    self._carry_customer(session_id, store, channel.get("channel_user_hash"))
                notes.append(self._restart_note(store, old))
        raise AssertionError("unreachable")

    @staticmethod
    def _restart_note(store: Any, session_id: str) -> str:
        """The note when a conversation can't be continued (past its 24 hours): with the number as the customer, an
        unfinished order in it is waiting in "My orders"; otherwise nothing to say beyond the new start."""
        if store is None:
            return NEW_CONVERSATION
        try:
            row = store.load_session(session_id)
        except sqlite3.Error:
            row = None
        unfinished = row and row.get("session_status") in OPEN_STATUSES and not row.get("handoff_status") \
            and has_details(row.get("state_json") or {})
        return ORDER_KEPT if unfinished else ""

    def safe_turn(self, number: str, text: str, message_id: str | None, *, cso_allowed: bool = True,
                  cso_edit: dict[str, Any] | None = None, cso_turn: dict[str, Any] | None = None
                  ) -> dict[str, Any] | None:
        try:
            return self.run_turn(number, text, message_id, cso_allowed=cso_allowed, cso_edit=cso_edit,
                                 cso_turn=cso_turn)
        except Exception as error:  # noqa: BLE001 - the customer still gets an answer
            logger.error("whatsapp_turn_failed category=%s", type(error).__name__)
            return {"reply": TURN_FAILED}

    def send_choices(self, number: str, reply: str, options: list[str]) -> None:
        """the reply with its quick replies as WhatsApp buttons or a list, or as plain text when
        there are none or they don't fit. A reply too long for the message goes first as text, then the options
        under a short prompt. If Meta refuses the options, the customer still gets the reply as text."""
        message = choices_message(number, reply, options) if options else None
        text_sent = False
        if message is None and options and len(reply) > MAX_INTERACTIVE_BODY:
            send_text(number, reply)
            text_sent = True
            message = choices_message(number, CHOICES_PROMPT, options)
        if message is None:
            if not text_sent:
                send_text(number, reply)
            return
        try:
            send_payload(message)
            logger.info("whatsapp_choices_sent kind=%s count=%s", message["interactive"]["type"], len(options))
        except WhatsAppSendError:
            logger.warning("whatsapp_choices_not_sent count=%s", len(options))
            if not text_sent:
                send_text(number, reply)

    def send_cards(self, number: str, reply: str, ui: dict[str, Any]) -> None:
        """the suggested menu groups or menus as a list (as ``send_choices``: a reply too long for the
        message goes first as text; if Meta refuses the list, the reply still goes as text). the orders
        list too."""
        more = len(ui.get("cards") or []) > MAX_CARD_ROWS and ui.get("level") == "menu"
        body = f"{reply}\n\n{MORE_MENUS}" if more else reply
        if ui.get("body"):  # "My orders" has its own short text above the list; the reply is the fallback
            body = str(ui["body"])
        message = cards_message(number, body, ui)
        text_sent = False
        if message is None and len(body) > MAX_INTERACTIVE_BODY:
            send_text(number, reply)
            text_sent = True
            message = cards_message(number, MORE_MENUS if more else CHOICES_PROMPT, ui)
        if message is None:
            if not text_sent:
                send_text(number, reply)
            return
        try:
            send_payload(message)
            logger.info("whatsapp_cards_sent level=%s count=%s", ui.get("level"), len(ui.get("cards") or []))
        except WhatsAppSendError:
            logger.warning("whatsapp_cards_not_sent level=%s", ui.get("level"))
            if not text_sent:
                send_text(number, reply)

    def send_reply(self, number: str, result: dict[str, Any]) -> None:
        """The reply text; when its question opens one of the intake forms, with that form as a WhatsApp Flow,
        otherwise with its quick replies as buttons or a list."""
        reply = str(result.get("reply") or "") or TURN_FAILED
        self._last_result[number] = result  # what a call that stops hands back to
        if self._confirmed_template(number, result):
            return
        if just_confirmed(result):  # the summary, the changes note, then the buttons
            try:
                send_text(number, str(result.get("reply") or ""))
                self.send_choices(number, CHANGES_BY_EMAIL, [str(o) for o in result.get("quick_replies") or []])
            except (WhatsAppSendError, WhatsAppConfigurationError) as error:
                logger.error("whatsapp_reply_not_sent category=%s", type(error).__name__)
            return
        form = flows.form_for(result.get("ui"))
        state = result.get("order_state") or {}
        try:
            message = flows.flow_message(number, form, reply, state) if form else None
            if message is not None and len(reply) > flows.MAX_BODY:  # too long for the Flow message body
                send_text(number, reply)
                message = flows.flow_message(number, form, FLOW_PROMPT, state)
            if message is None:
                ui = result.get("ui") or {}
                if ui.get("type") == "choice_cards" and ui.get("level") in CARD_SECTIONS:
                    self.send_cards(number, reply, ui)
                else:
                    self.send_choices(number, reply, [str(o) for o in result.get("quick_replies") or []])
                return
            try:
                send_payload(message)
                logger.info("whatsapp_flow_sent form=%s mode=%s", form, flows.flow_mode())
            except WhatsAppSendError:  # e.g. a wrong Flow ID: the customer still gets the question
                logger.warning("whatsapp_flow_not_sent form=%s", form)
                if len(reply) <= flows.MAX_BODY:
                    send_text(number, reply)
        except (WhatsAppSendError, WhatsAppConfigurationError) as error:
            logger.error("whatsapp_reply_not_sent category=%s", type(error).__name__)

    def handle_message(self, number: str, text: str | None, message_id: str | None = None, *,
                       tapped: bool = False) -> None:
        """``tapped``: a button or list tap, or a shared location (not typed): with a CSO in the chat it goes to the
        order instead of to the CSO."""
        with self.sessions.lock_for(number):  # one turn at a time per customer, in arrival order
            if cso.enabled() and self.cso_turn(number, text, message_id, tapped=tapped):  # with a CSO
                return
            if cso.enabled() and self.cso_offer_answer(number, text):  # Talk to our team / Try again
                return
            if text == LINK_BUTTON and self.calls.confirm(number) is not None:  # link the waiting call
                self._held.pop(number, None)  # the call asks the waiting question
                self.send_text_safely(number, LINK_DONE)
                self.calls.announce(number, f"{SAY_LINKED} {self._last_question.get(number, OPENING_QUESTION)}",
                                    self.sessions.stage(number))
                return
            if text == CALL_NO and self._ask_held(number):  # chat chosen, so the waiting question now
                return
            if text is not None and self.person_request(number, text):  # before any call request
                return
            if text is not None and call_number() and self.call_request(number, text):
                return
            if text is None:
                result: dict[str, Any] | None = {"reply": NOT_TEXT}
            else:
                self._held.pop(number, None)  # answered in the chat instead: this turn's reply is the step now
                result = self.safe_turn(number, text, message_id)
                if result is None:
                    return  # already answered before a restart
                if self.cso_invited(number, result):  # this turn calls a CSO in
                    return
                if self.offer_call(number, result):
                    return
            self.send_reply(number, result)
            if text is not None:
                self.after_turn(number, result)

    # ------------------------------------------------------------------------------- a live call
    def after_turn(self, number: str, result: dict[str, Any]) -> None:
        """A linked call says what this chat turn did (a tap on a menu, a typed answer)."""
        spoken = self._remember(number, result)
        self.calls.announce(number, spoken, (result.get("order_state") or {}).get("stage"),
                            ending=result.get("order_persistence") == "saved")  # confirmed in the chat

    def offer_call(self, number: str, result: dict[str, Any]) -> bool:
        """Once the customer is known (new or existing answered), call or chat is asked first: the reply goes
        without its closing question, with "Call our AI agent" / "Chat here" (callbacks on, "Get a call"
        first); the question waits (held) until "Chat here", or is asked on the call once linked. False when there is nothing to offer (then the reply goes)."""
        session_id = self.sessions.known(number)
        # "known" is an order started; nothing is asked about who they are
        draft = self.chat_service._session(session_id) if session_id else {}
        known = draft.get("order_type")
        if not call_number() or not known or session_id in self._call_offered or self.calls.linked(number):
            return False
        self._call_offered.add(session_id)
        before, question = split_question(str(result.get("reply") or ""))
        if not question:
            return False
        # the approved template, else the free buttons. the template's Call button dials our number,
        # which Meta doesn't tell us about, so callbacks always use the free buttons.
        template_sent = False
        if callback_rules().enabled:  # get a call, call us, or chat
            message = choices_message(number, f"{before}\n\n{CALL_CHOICE_BOTH}".strip(), [GET_CALL, CALL_YES, CALL_NO])
        else:
            template_sent = self._call_template(number, session_id, before)
            message = None if template_sent else choices_message(number, f"{before}\n\n{CALL_CHOICE}".strip(),
                                                                  [CALL_YES, CALL_NO])
        if not template_sent:
            if message is None:
                return False
            try:
                send_payload(message)
            except (WhatsAppSendError, WhatsAppConfigurationError):
                logger.warning("call_choice_not_sent")
                return False
        self._held[number] = result
        self._last_result[number] = result
        self._remember(number, result)  # a linked call asks the waiting question
        return True

    def _call_template(self, number: str, session_id: str, before: str) -> bool:
        """the approved call template (a real Call button that dials, and "Chat here"), after the reply's
        own text (welcome, customer ID). False when it is off, the customer ID isn't known, or Meta refuses it."""
        name = template_name(TEMPLATE_CALL_OFFER)
        code = str(self.chat_service._session(session_id).get("customer_code") or "") if name else ""
        if not name or not code or is_phone_code(code):  # the template shows the ID; a number has none to show
            return False
        try:
            if before:
                send_text(number, before)
            send_payload(template_message(number, name, [code]))
            logger.info("whatsapp_template_sent template=call_offer")
            return True
        except (WhatsAppSendError, WhatsAppConfigurationError):
            logger.warning("whatsapp_template_not_sent template=call_offer")
            return False

    def _confirmed_template(self, number: str, result: dict[str, Any]) -> bool:
        """when this turn confirmed the order, its summary goes as text and the approved order template
        follows with "Start a new order" / "My orders". False when it is off or Meta refuses it."""
        state = result.get("order_state") or {}
        name = template_name(TEMPLATE_ORDER_CONFIRMED)
        if not name or result.get("order_persistence") != "saved" or state.get("order_status") != "CONFIRMED":
            return False
        session_id = self.sessions.known(number)
        draft = self.chat_service._session(session_id) if session_id else {}
        code = draft.get("customer_code")
        reference = (state.get("fabric_order_id") or draft.get("booking_reference")
                     or (None if is_phone_code(code) else code))  # an internal code is never shown
        try:
            day = date.fromisoformat(str(state.get("event_date")))
            when = f"{day.day} {day.strftime('%B %Y')}"
        except ValueError:
            return False
        if not reference or not state.get("packs_count"):
            return False
        try:
            send_text(number, str(result.get("reply") or ""))
            send_text(number, CHANGES_BY_EMAIL)  # before the message with Start a new order / My orders
            send_payload(template_message(number, name, [str(reference), str(state["packs_count"]), when]))
            logger.info("whatsapp_template_sent template=order_confirmed")
            return True
        except (WhatsAppSendError, WhatsAppConfigurationError):
            logger.warning("whatsapp_template_not_sent template=order_confirmed")
            return False

    def _carry_customer(self, session_id: str, store: Any, number_hash: str | None) -> None:
        """(was): the number is the customer. A conversation from a number that has
        a customer starts with it (applied only while the conversation has none), so "My orders" and continuing
        work without any ID. A number without one gets it with its first order (persist_turn)."""
        find = getattr(store, "customer_for_phone", None)
        found = find(number_hash) if find and number_hash else None
        if found:
            self._carried[session_id] = {"customer_id": found["customer_id"], "customer_code": found["customer_code"]}

    # -------------------------------------------------------------------------------/3: callbacks
    def call_request(self, number: str, text: str) -> bool:
        """A call button or a typed call request (the caller holds the number's lock); False when it is neither.

        "Get a call" / "Call me again" → we call them (callbacks on); "Call our AI
        agent" → our number to call (inbound; the call links to this chat with "Yes, it's me"); a typed request
        ("can I call you?") → both ways to choose from. Callbacks off: the number, as before."""
        callbacks = callback_rules().enabled
        if text in (GET_CALL, CALL_AGAIN):
            if callbacks:
                self.request_callback(number)
            else:
                self.send_text_safely(number, call_us(call_number() or ""))
            return True
        if text == CALL_YES:
            self.send_text_safely(number, call_us(call_number() or ""))
            if callbacks:
                self._send_choices_safely(number, CALL_US_PAID, [GET_CALL])
            return True
        if not wants_call(text):
            return False
        if callbacks and self._send_choices_safely(number, CALL_WAYS, [GET_CALL, CALL_YES, CALL_NO]):
            if number not in self._held and number in self._last_result:
                self._held[number] = self._last_result[number]  # "Chat here" asks the step again
        else:
            self.send_text_safely(number, call_us(call_number() or ""))
        return True

    def person_request(self, number: str, text: str) -> bool:
        """"I want to talk to a person" is not taken as a call. There is no WhatsApp number
        to pass the customer to yet, so they get our team's email, and the step they were on is asked again (with
        its buttons). False when the message doesn't ask for a person.

        with ``MENU_AGENT_CSO_HANDOFF`` on, the chat waits for a CSO instead (the booking system's Live
        Chat queue), at any step."""
        if not wants_person(text):
            return False
        if cso.enabled():
            _handoff, _new = self.cso.invite(self.chat_session(number), number, "customer_request")
            self.send_text_safely(number, CSO_ASKED)
            return True
        self.send_text_safely(number, TALK_TO_TEAM)
        last = self._last_result.get(number)
        state = (last or {}).get("order_state") or {}
        if last and state.get("order_status") != "CONFIRMED":
            reply = str(last.get("reply") or "")
            self.send_reply(number, {**last, "reply": split_question(reply)[1] or reply})
        logger.info("whatsapp_person_requested")
        return True

    # ------------------------------------------------------------------------------- a CSO in the chat
    def cso_turn(self, number: str, text: str | None, message_id: str | None = None, *, tapped: bool = False) -> bool:
        """A message of a chat that waits for or is with a CSO (the caller holds the number's lock): it goes to the
        CSO, and the agent doesn't answer. While waiting the customer is told so, and "Continue without" carries on
        without the CSO. with the CSO in the chat, a tap (a menu card the CSO sent, a dish, an add-on…) goes
        to the order instead, and the CSO is told. False when the chat isn't waiting for or with a CSO."""
        handoff = self.cso.handoff_for(number)
        if handoff is None:
            return False
        retry = handoff.reason == "validation_failures"  # "Try again" instead of "Continue without"
        if handoff.status == "invited" and text == (CSO_RETRY if retry else CONTINUE):
            self.cso.cancel(number)
            if handoff.reason in ("allergy", "halal"):
                return False  # the dietary step reads "Continue without" and carries on without the need
            if not retry:
                self.send_text_safely(number, CSO_CARRY_ON)
            self._show_current(number)
            return True
        if handoff.status == "active" and tapped and text is not None:
            result = self.cso_order_turn(number, text, message_id, handoff.actor_id)
            if result is not None:
                self.send_reply(number, result)
                self.cso.order_changed(number, text, result)
            return True
        self.cso.from_customer(number, text if text is not None else NOT_TEXT_FOR_CSO)
        if text is None:
            self.send_text_safely(number, NOT_TEXT)
        elif handoff.status == "invited":
            waiting, button = (CSO_STILL_WAITING_RETRY, CSO_RETRY) if retry else (CSO_STILL_WAITING, CONTINUE)
            if not self._send_choices_safely(number, waiting, [button]):
                self.send_text_safely(number, waiting)
        return True

    def cso_offer_answer(self, number: str, text: str | None) -> bool:
        """the answer to "would you like one of our team to help?" (after refused answers).
        Talk to our team: the chat waits for a CSO; when none is free right now the customer is told the team is
        busy, and can still try again. Try again: the question they were on, again. Anything else: the offer lapses
        and the message is read as usual (False)."""
        if number not in self._cso_offered:
            return False
        self._cso_offered.discard(number)
        if text == CSO_RETRY:
            self._show_current(number)
            return True
        if text != CSO_HELP:
            return False
        free = self.cso.available_now()
        self.cso.invite(self.sessions.known(number) or self.chat_session(number), number, "validation_failures")
        if free:
            self.send_text_safely(number, CSO_ASKED)
        elif not self._send_choices_safely(number, CSO_BUSY, [CSO_RETRY]):
            self.send_text_safely(number, CSO_BUSY)
        return True

    def cso_invited(self, number: str, result: dict[str, Any]) -> bool:
        """A turn that calls a CSO in (``cso_invite``: allergy, halal, stuck_step, validation_failures): the chat
        waits for a CSO and the customer is told; the turn's own step stays for when the chat is handed back."""
        reason = result.get("cso_invite")
        if not reason or not cso.enabled():
            return False
        self._last_result[number] = result
        if reason == "validation_failures":  # offered, not called in (Talk to our team / Try again)
            self._cso_offered.add(number)
            if not self._send_choices_safely(number, CSO_OFFER, [CSO_HELP, CSO_RETRY]):
                self.send_text_safely(number, CSO_OFFER)
            return True
        self.cso.invite(self.sessions.known(number) or self.chat_session(number), number, str(reason))
        self.send_text_safely(number, CSO_ANNOUNCE)
        return True

    def after_cso(self, number: str) -> None:
        """The chat after a CSO hands it back (the caller holds the number's lock): an order paused for halal or
        allergy needs carries on (the CSO dealt with them); otherwise the step the order is on, again."""
        last = self._last_result.get(number) or {}
        if (last.get("order_state") or {}).get("order_status") == "CONFIRMED":
            return  # confirmed in the CSO chat: the confirmation is already the last thing shown
        session_id = self.sessions.known(number)
        draft = self.chat_service.sessions.get(session_id) or {} if session_id else {}
        if draft.get(dietary.HELD):
            result = self.safe_turn(number, CONTINUE, None, cso_allowed=False)
            if result is not None:
                self.send_reply(number, result)
                return
        self._show_current(number)

    def chat_session(self, number: str) -> str:
        """The conversation this number is in now, as ``run_turn`` finds it; one is opened when there is none yet
        (its first turn of the agent saves its first row)."""
        store, key = self.saved_conversations()
        if store is not None:
            found = store.active_session_for_channel_user("WHATSAPP", channel_user_hash(number, key))
            if found:
                return str(found["session_id"])
        known = self.sessions.known(number)
        if known:
            return known
        if store is not None:
            session_id = "whatsapp-" + secrets.token_hex(16)
            capability = whatsapp_capability(session_id, key)
        else:
            session_id, capability = self.sessions.get(number)
        issued = self.chat_service.prepare_session(session_id, ActorContext.anonymous_customer(), capability,
                                                   new_capability=capability if store is not None else None)
        self.sessions.set(number, session_id, issued)
        return session_id

    def send_cso_text(self, number: str, text: str) -> None:
        """A CSO's message (``cso.CsoDesk``): raises when WhatsApp refuses it, so the CSO is told."""
        send_text(number, text)

    def cso_order_turn(self, number: str, text: str, message_id: str | None, cso_actor_id: str | None, *,
                       confirm: bool = False, edit: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """a turn of the order while a CSO is in the chat (the caller holds the number's lock): the
        customer's tap, or the CSO's edit or confirmation. It calls no CSO in and offers no call; a halal/allergy
        pause ends (the CSO deals with the needs); the order records the CSO. The step it leaves is what a hand-back
        shows. None for a delivery already answered."""
        result = self.safe_turn(number, text, message_id, cso_allowed=False, cso_edit=edit,
                                cso_turn={"cso_actor_id": cso_actor_id, "cso_confirm": confirm})
        if result is not None and result.get("reply") != TURN_FAILED:
            self._last_result[number] = result
        return result

    def _ask_held(self, number: str) -> bool:
        """The question that waited while call or chat was chosen, asked now in the chat (False: none waited)."""
        held = self._held.pop(number, None)
        if held is None:
            return False
        reply = str(held.get("reply") or "")
        self.send_reply(number, {**held, "reply": split_question(reply)[1] or reply})
        return True

    def request_callback(self, number: str) -> None:
        """Twilio calls the customer's own WhatsApp number (the caller holds the number's lock). The step the chat
        is on waits (held) until the call is answered, so the call asks it, or fails, so the chat asks it."""
        rules = callback_rules()
        reason = self.callbacks.refusal(number, rules)
        if reason == "busy":
            self.send_text_safely(number, ALREADY_CALLING.format(number=call_number()))
            return
        if reason is not None:
            logger.info("whatsapp_callback_refused reason=%s", reason)
            self.send_text_safely(number, CALL_REFUSED[reason])
            self._ask_held(number)
            return
        try:
            sid = self.place_call(e164(number), rules)
        except Exception as error:  # noqa: BLE001 - logged by type; the chat goes on
            logger.warning("whatsapp_callback_not_placed category=%s", type(error).__name__)
            self.send_text_safely(number, CALL_FAILED)
            self._ask_held(number)
            return
        self.callbacks.placed(number, sid)
        if number not in self._held and number in self._last_result:
            self._held[number] = self._last_result[number]  # asked mid-chat: the current step waits too
        logger.info("whatsapp_callback_placed")
        self.send_text_safely(number, CALLING_YOU.format(number=call_number()))

    def callback_answered(self, number: str) -> str | None:
        """The callback to this number was answered: the question the call opens with (None: not a callback)."""
        with self.sessions.lock_for(number):
            if self.callbacks.answer(number) is None:
                return None
            held = self._held.pop(number, None)
            question = split_question(str(held.get("reply") or ""))[1] if held else ""
            self.send_text_safely(number, CONNECTED)
            return question or self._last_question.get(number) or OPENING_QUESTION

    def callback_finished(self, number: str | None = None, sid: str | None = None, reported: str = "ended") -> bool:
        """A callback ended (the call's stream stopped, Twilio's status report, or voicemail): the chat carries on,
        once per call. False when it isn't a callback we know or it was already handed back."""
        callback = self.callbacks.finish(number=number, sid=sid)
        if callback is None:
            return False
        outcome = self.callbacks.outcome(callback, reported, callback_rules())
        logger.info("whatsapp_callback_finished outcome=%s", outcome)
        self.run_later(lambda: self.hand_back(callback.number, outcome))
        return True

    def hand_back(self, number: str, outcome: str) -> None:
        """The chat after a callback: "ended"/"time" show the step the order is on (no model call, nothing
        changes); "no_answer"/"voicemail" offer another try while the step waits."""
        with self.sessions.lock_for(number):
            again = self.callbacks.refusal(number, callback_rules()) is None
            if outcome in ("no_answer", "voicemail"):
                if number not in self._held and number in self._last_result:
                    self._held[number] = self._last_result[number]  # "Chat here" asks it
                if again and self._send_choices_safely(number, VOICEMAIL if outcome == "voicemail" else NO_ANSWER,
                                                       [CALL_AGAIN, CALL_NO]):
                    return  # the step waits: "Chat here" asks it, "Call me again" calls
                self.send_text_safely(number, NO_ANSWER_CHAT)
                if not self._ask_held(number):
                    self._show_current(number)
                return
            last = self._last_result.get(number)
            if last is not None and (last.get("order_state") or {}).get("order_status") == "CONFIRMED":
                return  # confirmed on the call: the confirmation is already in the chat
            header = CALL_TIME_UP if outcome == "time" else CALL_ENDED
            if not (again and self._send_choices_safely(number, header, [CALL_AGAIN])):
                self.send_text_safely(number, header)
            self._show_current(number)

    def _show_current(self, number: str) -> None:
        """The step the chat is on, again (its question with its buttons, list or form), so it is the last thing in
        the chat. Taken from the last reply sent: every change to the order sends one."""
        last = self._last_result.get(number)
        if last is None:
            self.send_text_safely(number, CARRY_ON)
            return
        reply = str(last.get("reply") or "")
        self.send_reply(number, {**last, "reply": split_question(reply)[1] or reply})

    def _send_choices_safely(self, number: str, body: str, options: list[str]) -> bool:
        message = choices_message(number, body, options)
        if message is None:
            return False
        try:
            send_payload(message)
            return True
        except (WhatsAppSendError, WhatsAppConfigurationError) as error:
            logger.warning("whatsapp_choices_not_sent category=%s", type(error).__name__)
            return False

    def has_chat(self, number: str) -> bool:
        """This number has a WhatsApp conversation with us (so a call from it can be linked)."""
        store, key = self.saved_conversations()
        if store is not None and store.active_session_for_channel_user("WHATSAPP", channel_user_hash(number, key)):
            return True
        return self.sessions.known(number) is not None

    def ask_to_link(self, number: str) -> bool:
        """The "link this call?" message with its button; False when WhatsApp refused it (e.g. no open window)."""
        message = choices_message(number, LINK_ASK, [LINK_BUTTON])
        try:
            send_payload(message or {})
            return message is not None
        except (WhatsAppSendError, WhatsAppConfigurationError) as error:
            logger.warning("call_link_not_sent category=%s", type(error).__name__)
            return False

    def call_turn(self, number: str, heard: str) -> dict[str, Any]:
        """What the customer said on their linked call, as a turn of this chat: the chat shows what was heard and
        the reply, with its lists and buttons to tap; the call speaks the reply."""
        with self.sessions.lock_for(number):
            result = self.safe_turn(number, heard, None, cso_allowed=False) or {"reply": TURN_FAILED}
            shown = f"🎙️ “{heard}”\n\n{result.get('reply') or ''}".strip()
            self.send_reply(number, {**result, "reply": shown})
            self._last_result[number] = result  # the hand-back shows the reply, not what was heard
            self._remember(number, result)
            self._call_offered.add(self.sessions.known(number) or "")
            return result

    def _remember(self, number: str, result: dict[str, Any]) -> str:
        """What a linked call would say for this result; its last question is kept for when a call links."""
        spoken = on_whatsapp_words(str(result.get("voice_reply") or result.get("reply") or ""))
        questions = re.findall(r"[^.?!\n]*\?", spoken)
        if questions:
            self._last_question[number] = questions[-1].strip()
        return spoken

    def handle_flow(self, number: str, form: str, answers: dict[str, str], sent_at: str | None,
                    message_id: str | None = None) -> None:
        """A submitted Flow: each answer is given as the plain answer to the question being asked,
        one after another (like the web chat's form), until a reply asks about something else, keeps asking
        the same thing (a rejected value) or needs a yes/no. Only the last reply is sent."""
        with self.sessions.lock_for(number):
            handoff = self.cso.handoff_for(number) if cso.enabled() else None
            if handoff is not None and handoff.status != "active":  # waiting for a CSO: the CSO reads them
                self.cso_turn(number, flows.summary(form, answers) if answers else "(The customer sent an empty form.)")
                return
            # with a CSO in the chat the form still fills the order, as a turn of the CSO chat

            def turn(text: str, mid: str | None) -> dict[str, Any] | None:
                return self.safe_turn(number, text, mid) if handoff is None else \
                    self.cso_order_turn(number, text, mid, handoff.actor_id)

            self._held.pop(number, None)  # the form answers the step: its reply is the step now
            stage = self.sessions.stage(number) or sent_at
            names = flows.fields(form)
            asked: set[str] = set()
            result: dict[str, Any] | None = None
            first = True
            while stage in names and stage not in asked:
                asked.add(stage)
                result = turn(answers.get(stage) or "Skip", message_id if first else None)
                if result is None:
                    return  # already answered before a restart
                first = False
                stage = (result.get("order_state") or {}).get("stage")
            if result is None:  # the conversation is past this form: give the agent everything at once
                if not answers:
                    self.send_text_safely(number, FLOW_EMPTY)
                    return
                result = turn(flows.summary(form, answers), message_id)
                if result is None:
                    return
            if handoff is None and self.cso_invited(number, result):  # e.g. the answers keep being refused
                return
            self.send_reply(number, result)
            if handoff is not None:
                self.cso.order_changed(number, flows.summary(form, answers) if answers else "", result)

    def send_text_safely(self, number: str, text: str) -> None:
        try:
            send_text(number, text)
        except (WhatsAppSendError, WhatsAppConfigurationError) as error:
            logger.error("whatsapp_reply_not_sent category=%s", type(error).__name__)

def _check_path(request: Request) -> None:
    """only the address with the configured key (or, without a key, the plain one) is the webhook."""
    expected = whatsapp_config().webhook_key
    given = str(request.path_params.get("key") or "")
    if not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status_code=404, detail="Not Found")


def create_router(chat_service: ChatService, conversation: WhatsAppConversation | None = None) -> APIRouter:
    router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])
    conversation = conversation or WhatsAppConversation(chat_service)
    sessions = conversation.sessions
    handle_flow, handle_message = conversation.handle_flow, conversation.handle_message

    @router.get("/webhook")
    @router.get("/webhook/{key}")
    def verify(request: Request) -> PlainTextResponse:
        _check_path(request)
        params = request.query_params
        expected = whatsapp_config().verify_token
        token = params.get("hub.verify_token") or ""
        if params.get("hub.mode") == "subscribe" and expected and hmac.compare_digest(token, expected):
            return PlainTextResponse(params.get("hub.challenge") or "")
        raise HTTPException(status_code=403, detail="Verification failed.")

    @router.post("/webhook")
    @router.post("/webhook/{key}")
    async def receive(request: Request, background: BackgroundTasks) -> dict[str, str]:
        _check_path(request)
        body = await request.body()
        app_secret = whatsapp_config().app_secret
        if app_secret and not signature_valid(body, request.headers.get("X-Hub-Signature-256"), app_secret):
            raise HTTPException(status_code=403, detail="Invalid signature.")
        if not app_secret:
            logger.warning("whatsapp_signature_not_checked reason=WHATSAPP_APP_SECRET_empty")
        try:
            payload = json.loads(body)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid JSON.") from error
        for message in incoming_messages(payload if isinstance(payload, dict) else {}):
            number, message_id = message.get("from"), message.get("id")
            if not number or not message_id or not sessions.first_delivery(message_id):
                continue
            submitted = flows.read_reply(message)
            if submitted is not None:  # a WhatsApp Flow form was sent back
                background.add_task(handle_flow, number, *submitted, message_id)
                continue
            text = tapped_text(message) or location_text(message)  # a tap; a shared location
            tapped = text is not None  # not typed (with a CSO in the chat it goes to the order)
            if text is None:
                text = (message.get("text") or {}).get("body") if message.get("type") == "text" else None
            background.add_task(handle_message, number, text.strip() if text and text.strip() else None, message_id,
                                tapped=tapped)
        return {"status": "received"}

    return router
