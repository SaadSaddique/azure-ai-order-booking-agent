"""A phone call working on the caller's WhatsApp order, live.

One order, two windows: the customer talks on the call while their WhatsApp chat shows the same order filling in,
with the menus, dishes and add-ons to tap. A tap in WhatsApp moves the order on and the call says so.

* The WhatsApp chat offers our number once the customer is known (``CALL_US``), and again when they ask to call.
* A call from a number with a WhatsApp chat is linked only after the customer taps "Yes, it's me" in that chat:
  caller ID can be faked, the WhatsApp chat cannot. Until then nothing from the order is said on the call.
* A caller without a WhatsApp chat (or who doesn't link) orders by phone only, as a customer.
* Callback: with ``MENU_AGENT_CALLBACK=on``, "Call our AI agent" makes Twilio call the
  customer's WhatsApp number instead (free for them). We dialled that number ourselves, so the answered call is
  linked at once (no "Yes, it's me"). When it stops (hang-up, dropped line, time limit) or isn't answered, the
  chat carries on from the current step: the order lives only in the chat's session, the call never keeps its own.

Everything runs in the Menu Agent's one process: ``LiveCalls`` is the meeting point between the WhatsApp webhook
(worker threads) and the calls (the event loop). Raw numbers are kept in memory only, never stored or logged.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from menu_agent.domain.access import ActorContext

from ..api.facade import run_conversation_turn
from ..presentation.voice_reply import spoken_address
from ..services.customer_session import channel_user_hash

CALL_NUMBER_SETTING = "MENU_AGENT_CALL_NUMBER"  # the number shown to customers (default: TWILIO_PHONE_NUMBER)
LINK_BUTTON = "Yes, it's me"
CALL_YES, CALL_NO = "Call our AI agent", "Chat here"  # the call-or-chat buttons after new or existing
CALL_AGAIN = "Call me again"  # after a call that ended or wasn't answered
GET_CALL = "Get a call from our AI agent"  # we call the customer (button title "Get a call (free)")
LINK_WAIT_SECONDS = 90  # after this, a call that wasn't linked goes on by phone only

_WANTS_CALL = re.compile(
    r"\b(?:call|phone|ring|speak|talk)\b.{0,30}\b(?:you|us|someone|somebody|person|human|agent|team|staff|me)\b"
    r"|\b(?:can|could|may)\s+i\s+(?:call|phone|ring)\b|\bcall\s+(?:me|back)\b|\b(?:number|phone)\s+to\s+call\b"
    r"|^\s*(?:call|phone call)\s*[?.!]*\s*$"
    # "I want to order on call", "by phone", "over a call"
    r"|\b(?:on|over|by|via|through)\s+(?:a\s+|the\s+)?(?:call|phone(?:\s+call)?)\b", re.IGNORECASE)


def call_number() -> str | None:
    """The number customers can call, or None when calls are not offered."""
    return (os.getenv(CALL_NUMBER_SETTING) or os.getenv("TWILIO_PHONE_NUMBER") or "").strip() or None


def call_us(number: str) -> str:
    return (f"Prefer to talk? Call us on {number} from this phone, and I'll fill in your order here in the chat "
            "while we talk.")


CALL_CHOICE = ("Would you like to talk to our AI agent on a call? I'll fill in your order here in the chat while "
               "we talk. Or we can carry on in the chat.")
# with callbacks on, both ways to call, and the chat
CALL_CHOICE_BOTH = ("Would you like to talk to our AI agent on a call? Tap Get a call and we'll call you (free for "
                    "you), or Call our AI agent to call us yourself. I'll fill in your order here in the chat while "
                    "we talk. Or we can carry on in the chat.")
CALL_WAYS = "Happy to talk! Shall we call you (free for you), or would you like to call us?"
CALL_US_PAID = ("Our number is a US number, so your phone company may charge for an international call. Tap Get a "
                "call and we'll call you instead, free for you.")


def split_question(reply: str) -> tuple[str, str]:
    """(what comes before, the closing question) of a reply: the question waits while call or chat is chosen."""
    paragraphs = [p for p in (reply or "").split("\n\n") if p.strip()]
    if not paragraphs or not paragraphs[-1].rstrip().endswith("?"):
        return "\n\n".join(paragraphs), ""
    last = re.match(r"(?s)^(.*[.!])\s+([^.!?]+\?)\s*$", paragraphs[-1].strip())  # "Welcome! … Is it for …?"
    if last:
        return "\n\n".join([*paragraphs[:-1], last.group(1)]), last.group(2)
    return "\n\n".join(paragraphs[:-1]), paragraphs[-1]


# asking for a person is not a call request; the customer is given our team's email
_WANTS_PERSON = re.compile(
    r"\b(?:talk|speak|chat|connect|transfer|put\s+me\s+through)\b.{0,30}\b(?:a\s+)?(?:person|human|someone|somebody|"
    r"staff|(?:your\s+|the\s+|a\s+)?team|representative|customer\s+service|cso|manager|sales\s*(?:team|person)?|"
    r"(?:real|live|human)\s+(?:person|agent))\b"
    r"|^\s*(?:a\s+)?(?:real\s+person|human|human\s+agent|live\s+agent|customer\s+service|cso)\s*(?:please)?[\s.!?]*$"
    r"|\b(?:can|could|may)\s+(?:someone|somebody|a\s+person|your\s+team|a\s+human)\s+(?:contact|help)\b",
    re.IGNORECASE)
# a message that mentions a call is a call request, even with a person in it
_MENTIONS_CALL = re.compile(r"\b(?:call(?:s|ing|ed)?|phone|ring)\b", re.IGNORECASE)


def wants_person(text: str | None) -> bool:
    """a short message asking for a person ("I want to talk to a person", "customer service"), with no call
    in it ("can someone call me?" is a call request)."""
    return (bool(text) and len(text.split()) <= 12 and not _MENTIONS_CALL.search(text or "")
            and bool(_WANTS_PERSON.search(text or "")))


def wants_call(text: str | None) -> bool:
    """A short message asking to call or talk to someone ("can I call you?", "I'd like to speak to someone")."""
    return bool(text) and len(text.split()) <= 12 and bool(_WANTS_CALL.search(text or ""))


# --------------------------------------------------------------------------------------------- callbacks
CALLBACK_SETTING = "MENU_AGENT_CALLBACK"
TRUE = {"1", "true", "yes", "on"}
UNANSWERED_IN_A_ROW = 2   # after this many unanswered callbacks in a row, the cooldown applies
STALE_RINGING = 180       # seconds: a callback Twilio never reported on stops blocking the number
TIME_LIMIT_SLACK = 15     # seconds: a call ending this close to the time limit ended because of it


@dataclass(frozen=True)
class CallbackRules:
    """``MENU_AGENT_CALLBACK*`` settings, read at the moment they are needed."""

    enabled: bool = False
    countries: tuple[str, ...] = ("65", "92")   # country codes that may be called (Singapore, Pakistan)
    cooldown: int = 300                          # seconds to wait after unanswered callbacks before another
    daily_max: int = 50                          # callbacks a day, all numbers together
    max_minutes: int = 20                        # Twilio hangs up after this
    detect_voicemail: bool = False               # Twilio answering-machine detection (costs a little, ~3 s slower)


def callback_rules() -> CallbackRules:
    def number(name: str, default: int) -> int:
        try:
            return max(0, int(os.getenv(name, "").strip() or default))
        except ValueError:
            return default

    countries = tuple(c.strip().lstrip("+") for c in os.getenv("MENU_AGENT_CALLBACK_COUNTRIES", "65,92").split(",")
                      if c.strip())
    return CallbackRules(
        enabled=os.getenv(CALLBACK_SETTING, "").strip().lower() in TRUE, countries=countries,
        cooldown=number("MENU_AGENT_CALLBACK_COOLDOWN", 300), daily_max=number("MENU_AGENT_CALLBACK_DAILY_MAX", 50),
        max_minutes=max(1, number("MENU_AGENT_CALLBACK_MAX_MINUTES", 20)),
        detect_voicemail=os.getenv("MENU_AGENT_CALLBACK_VOICEMAIL", "").strip().lower() == "detect")


def e164(number: str) -> str:
    """A WhatsApp number (digits with the country code) as Twilio dials it."""
    return "+" + "".join(ch for ch in number if ch.isdigit())


CALLING_YOU = ("📞 Calling you now from {number}. Please answer: the call is free for you, and your order will fill "
               "in here while we talk.")
CONNECTED = "📞 You're on the call. Everything we agree will show here, and you can tap your choices too."
ALREADY_CALLING = "I'm already calling you. Please answer the call from {number}."
CALL_REFUSED = {
    "country": "Sorry, I can't call this number. Let's carry on here in the chat.",
    "recent": ("I couldn't reach you a moment ago, so I'll wait a few minutes before calling again. Let's carry on "
               "here in the chat meanwhile."),
    "daily": "Sorry, I can't place a call right now. Let's carry on here in the chat.",
}
CALL_FAILED = "Sorry, I couldn't place the call just now. Let's carry on here in the chat."
CALL_ENDED = "📞 Call ended. Your order is saved, so let's carry on here."
CALL_TIME_UP = "📞 We ran out of call time. Your order is saved, so let's carry on here."
NO_ANSWER = "📞 I couldn't reach you. Shall I try again, or shall we carry on here in the chat?"
VOICEMAIL = "📞 Your voicemail answered, so I hung up. Shall I try again, or shall we carry on here in the chat?"
NO_ANSWER_CHAT = "📞 I couldn't reach you, so let's carry on here in the chat."
CARRY_ON = "Reply here to carry on with your order."


@dataclass
class Callback:
    """One call we placed to a WhatsApp number."""

    sid: str
    number: str
    placed_at: float
    answered_at: float | None = None


class Callbacks:
    """Callbacks placed for WhatsApp chats: at most one per number, the guards, and each call's end once.

    Raw numbers are kept in memory only (as the rest of)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, today: Callable[[], date] = date.today) -> None:
        self.clock, self.today = clock, today
        self._lock = threading.Lock()
        self._by_number: dict[str, Callback] = {}
        self._unanswered: dict[str, tuple[int, float]] = {}  # number -> (unanswered in a row, when the last ended)
        self._day: date | None = None
        self._placed_today = 0

    def refusal(self, number: str, rules: CallbackRules) -> str | None:
        """Why this number can't be called now ("busy", "country", "recent", "daily"), or None."""
        with self._lock:
            now = self.clock()
            current = self._by_number.get(number)
            if current is not None and current.answered_at is None and now - current.placed_at > STALE_RINGING:
                del self._by_number[number]  # Twilio never said how it ended: it no longer blocks the number
                current = None
            if current is not None:
                return "busy"
            if not any(number.startswith(code) for code in rules.countries):
                return "country"
            missed, last = self._unanswered.get(number, (0, 0.0))
            if missed >= UNANSWERED_IN_A_ROW and now - last < rules.cooldown:
                return "recent"
            if self._day == self.today() and self._placed_today >= rules.daily_max:
                return "daily"
            return None

    def placed(self, number: str, sid: str) -> None:
        with self._lock:
            if self._day != self.today():
                self._day, self._placed_today = self.today(), 0
            self._placed_today += 1
            self._by_number[number] = Callback(sid, number, self.clock())

    def answer(self, number: str) -> Callback | None:
        """The ringing callback to this number was answered (None when we placed none)."""
        with self._lock:
            callback = self._by_number.get(number)
            if callback is None or callback.answered_at is not None:
                return None
            callback.answered_at = self.clock()
            self._unanswered.pop(number, None)
            return callback

    def finish(self, number: str | None = None, sid: str | None = None) -> Callback | None:
        """The callback (by number or Twilio call SID) has ended: returned the first time only."""
        with self._lock:
            callback = self._by_number.get(number or "")
            if callback is None and sid:
                callback = next((c for c in self._by_number.values() if c.sid == sid), None)
            if callback is None:
                return None
            del self._by_number[callback.number]
            if callback.answered_at is None:
                missed, _last = self._unanswered.get(callback.number, (0, 0.0))
                self._unanswered[callback.number] = (missed + 1, self.clock())
            return callback

    def outcome(self, callback: Callback, reported: str, rules: CallbackRules) -> str:
        """How the callback ended, for the chat: "ended", "time", "no_answer" or "voicemail"."""
        if reported == "voicemail":
            return reported
        if callback.answered_at is None:
            return "no_answer"
        if reported == "ended" and self.clock() - callback.answered_at >= rules.max_minutes * 60 - TIME_LIMIT_SLACK:
            return "time"
        return reported


# --------------------------------------------------------------------------------------------- what is said
LINK_ASK = ("You're on a call with our catering team. Shall I link it to this chat, so your order fills in here while "
            "we talk?")
LINK_DONE = "Linked ✓ Everything we agree on the call will show here, and you can tap your choices too."
SAY_HELLO = "Hello, this is the catering ordering line."
SAY_LINK_SENT = ("I've sent a message to your WhatsApp. Tap \"Yes, it's me\" there, and your order will fill in "
                 "on WhatsApp while we talk.")
SAY_WAITING = ("I'm waiting for you to tap \"Yes, it's me\" in WhatsApp. Or say \"phone only\" and we'll carry on "
               "by phone.")
SAY_LINKED = "Thanks, we're linked. You'll see everything on WhatsApp as we go."
SAY_PHONE_ONLY = "No problem, let's do it by phone."
OPENING_QUESTION = "What would you like to order?"
SAY_OPENING = f"{SAY_HELLO} I can help you order a menu for your event. What's the occasion?"
_PHONE_ONLY = re.compile(r"\b(?:phone only|by phone|no whatsapp|don'?t have whatsapp|skip|not now|no)\b",
                         re.IGNORECASE)


def wants_phone_only(text: str) -> bool:
    return bool(_PHONE_ONLY.search(text or ""))


def on_whatsapp_words(spoken: str) -> str:
    """The browser call's "on your screen" is the customer's WhatsApp on a linked call."""
    return spoken.replace("on your screen", "on your WhatsApp").replace("your screen", "your WhatsApp")


# --------------------------------------------------------------------------------------------- the registry
@dataclass
class CallLink:
    """One call that offered or holds a link to a WhatsApp chat."""

    loop: asyncio.AbstractEventLoop
    say: Callable[..., Awaitable[None]]   # speak on the call (text, the stage it leaves the call at[, ending=True])
    linked: threading.Event = field(default_factory=threading.Event)


class LiveCalls:
    """Caller number → the call offered to or linked with that WhatsApp chat (one call per number)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: dict[str, CallLink] = {}

    def offer(self, number: str, link: CallLink) -> None:
        with self._lock:
            self._calls[number] = link

    def confirm(self, number: str) -> CallLink | None:
        """The customer tapped "Yes, it's me": the waiting call for this number is linked (None if there is none)."""
        with self._lock:
            link = self._calls.get(number)
        if link is not None and not link.linked.is_set():
            link.linked.set()
            return link
        return None

    def linked(self, number: str) -> CallLink | None:
        with self._lock:
            link = self._calls.get(number)
        return link if link is not None and link.linked.is_set() else None

    def end(self, number: str, link: CallLink) -> None:
        with self._lock:
            if self._calls.get(number) is link:
                del self._calls[number]

    def announce(self, number: str, text: str, stage: str | None, ending: bool = False) -> bool:
        """Say ``text`` on the number's linked call (from a WhatsApp worker thread). False when there is none.
        ``ending``: the chat turn confirmed the order, so the call ends after saying it."""
        link = self.linked(number)
        if link is None or not text:
            return False
        said = link.say(text, stage, ending=True) if ending else link.say(text, stage)
        asyncio.run_coroutine_threadsafe(said, link.loop)
        return True


# ---------------------------------------------------------------------------------------------- the call side
@dataclass
class AgentReply:
    """What ``VoiceLiveCall`` reads from the agent (the same fields as the HTTP /chat reply). Defined here so
    the app starts without importing the voice code; it is loaded on the first call."""

    text: str
    stage: str | None
    status: str | None
    raw: dict[str, Any] = field(repr=False)


class PhoneTurns:
    """A caller ordering by phone only: their own session, as a customer (``channel`` PHONE)."""

    def __init__(self, chat_service: Any) -> None:
        self.chat_service = chat_service
        self._issued: dict[str, str] = {}

    def turn(self, session_id: str, text: str, number_hash: str | None) -> dict[str, Any]:
        actor = ActorContext.anonymous_customer()
        issued = self.chat_service.prepare_session(session_id, actor, self._issued.get(session_id))
        self._issued[session_id] = issued
        return run_conversation_turn(self.chat_service, session_id, text, actor=actor, session_capability=issued,
                                     channel={"channel": "PHONE", "channel_user_hash": number_hash})


class CallAgent:
    """The Menu Agent for one phone call, as ``VoiceLiveCall`` uses it (``send`` → ``AgentReply``).

    ``waiting``: the link message is in the caller's WhatsApp; ``linked``: every turn is a turn of that chat;
    ``phone``: the caller's own phone-only order."""

    def __init__(self, whatsapp: Any, phone: PhoneTurns, number: str, session_id: str,
                 number_hash: str | None, clock: Callable[[], float] = time.monotonic) -> None:
        self.whatsapp, self.phone, self.number = whatsapp, phone, number
        self.session_id, self.number_hash, self.clock = session_id, number_hash, clock
        self.mode = "phone"
        self.link: CallLink | None = None
        self.callback = False  # a call we placed for this number's WhatsApp chat
        self._offered_at = 0.0

    def start(self, loop: asyncio.AbstractEventLoop, say: Callable[[str, str | None], Awaitable[None]]) -> str:
        """The opening line. A callback is linked at once (we dialled the WhatsApp number ourselves); a number with
        a WhatsApp chat is offered the link first."""
        question = self.whatsapp.callback_answered(self.number) if self.whatsapp is not None and self.number else None
        if question is not None:
            link = CallLink(loop, say)
            link.linked.set()
            self.whatsapp.calls.offer(self.number, link)
            self.mode, self.link, self.callback = "linked", link, True
            return f"{SAY_HELLO} {on_whatsapp_words(question)}"
        if self.whatsapp is not None and self.number and self.whatsapp.has_chat(self.number):
            link = CallLink(loop, say)
            self.whatsapp.calls.offer(self.number, link)
            if self.whatsapp.ask_to_link(self.number):
                self.mode, self.link, self._offered_at = "waiting", link, self.clock()
                return f"{SAY_HELLO} {SAY_LINK_SENT}"
            self.whatsapp.calls.end(self.number, link)
        return SAY_OPENING

    def send(self, message: str) -> AgentReply:
        if self.mode == "waiting":
            if self.link is not None and self.link.linked.is_set():
                self.mode = "linked"
            elif wants_phone_only(message) or self.clock() - self._offered_at > LINK_WAIT_SECONDS:
                self.close()
                self.mode = "phone"
                return AgentReply(f"{SAY_PHONE_ONLY} What's the occasion?", None, None, {})
            else:
                return AgentReply(SAY_WAITING, None, None, {})
        if self.mode == "linked":
            result = self.whatsapp.call_turn(self.number, message)
            spoken = on_whatsapp_words(str(result.get("voice_reply") or result.get("reply") or ""))
        else:
            result = self.phone.turn(self.session_id, message, self.number_hash)
            confirmed = result.get("order_persistence") == "saved" and result.get("voice_reply")
            spoken = str(result.get("voice_reply") if confirmed else spoken_address(str(result.get("reply") or "")))
            # the goodbye; the address example only after a wrong address
        return AgentReply(spoken, (result.get("order_state") or {}).get("stage"), result.get("status"), result)

    def close(self) -> None:
        if self.link is not None and self.whatsapp is not None:
            self.whatsapp.calls.end(self.number, self.link)
        self.link = None
        if self.callback and self.whatsapp is not None:  # the chat carries on from where the call stopped
            self.callback = False
            self.whatsapp.callback_finished(number=self.number, reported="ended")


class CallAgents:
    """Makes the Menu Agent for each phone call (``app.py`` wires it to the WhatsApp conversation)."""

    def __init__(self, whatsapp: Any, chat_service: Any) -> None:
        self.whatsapp, self.phone = whatsapp, PhoneTurns(chat_service)

    def for_call(self, session_id: str, caller: str) -> CallAgent:
        return CallAgent(self.whatsapp, self.phone, caller, session_id,
                         channel_user_hash(caller) if caller else None)

    def callback_status(self, sid: str, status: str) -> None:
        """Twilio's final report on a call we placed (``/voice/twilio/status``). A call that was answered
        has usually been handed back already, when its audio stream stopped; this covers the rest."""
        if self.whatsapp is None or not sid:
            return
        if status in UNANSWERED_STATUSES:
            self.whatsapp.callback_finished(sid=sid, reported="no_answer")
        elif status == "completed":
            self.whatsapp.callback_finished(sid=sid, reported="ended")

    def callback_voicemail(self, number: str) -> bool:
        """voicemail answered a callback to ``number``: True when it was one (then the call is hung up)."""
        return self.whatsapp is not None and bool(number) and \
            self.whatsapp.callback_finished(number=number, reported="voicemail")


UNANSWERED_STATUSES = {"busy", "no-answer", "failed", "canceled"}
