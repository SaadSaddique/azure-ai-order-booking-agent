"""Customer-safe output guard and shared customer wording.

Old catalogue/confirmation strings were once written as instructions *to a model*
("Ask the customer to …") and reached customers verbatim (K8). Every reply still passes
``customer_safe``, which strips any such instruction text that might slip through.
"""

from __future__ import annotations

import os
import re

_LEFTOVER = re.compile(r"\bAsk (?:the customer to|which|for the)\b[^.]*\.?\s*", re.IGNORECASE)

INTERNAL_MARKERS = (
    "ask the customer",
    "ask which approved",
    "ask for the",
    "keep the draft unchanged",
    "explain that it needs review",
    "application instruction",
)

# Recommendation when no menu meets the customer's needs, the Sales team takes over.
SALES_EMAIL = os.getenv("MENU_AGENT_SALES_EMAIL", "").strip() or "sales@example.com"
SALES_HELP = f"If none of these suit you, our sales team will gladly help: please email {SALES_EMAIL}."
# no WhatsApp number to pass a customer to yet, so a person is reached by email
TALK_TO_TEAM = (f"Our team will be glad to help you personally: please email them at {SALES_EMAIL}. "
                "I can also carry on with your order here.")
CHANGES_BY_EMAIL = (f"Please note that your order can't be changed in this chat. If you'd like to change anything, "
                    f"please email our team at {SALES_EMAIL} and they'll help you.")
# a CSO joins the customer's WhatsApp chat (channels/whatsapp/cso.py, MENU_AGENT_CSO_HANDOFF)
CSO_ASKED = "Sure, I've asked a colleague from our team to join this chat. Please stay here, they'll be with you shortly."
CSO_ANNOUNCE = ("Let me bring in a colleague from our team to help with this. Please stay here, they'll be with you "
                "shortly.")
CSO_STILL_WAITING = ("A colleague from our team will be with you shortly. If you'd rather carry on without them, tap "
                     "Continue without.")
CSO_JOINED = "{name} from our team has joined the chat."  # name: the CSO's first name, else "A colleague"
CSO_STEPPED_AWAY = "Our colleague had to step away. Another colleague will be with you shortly."
CSO_TAKING_OVER = "{name} from our team is taking over this chat."
CSO_HANDED_BACK = "You're back with our assistant."  # then the order's step (or "Sure, let's carry on…")
CSO_CARRY_ON = "No problem, let's carry on."
CSO_MENUS = "Here are some menus for you. Tap one to choose it."  # the CSO's menu cards
# after answers refused 5 times in a row a CSO is offered, not called in
CSO_HELP, CSO_RETRY = "Talk to our team", "Try again"  # the offer's buttons
CSO_OFFER = ("Sorry, that still isn't working. Would you like one of our team to help you here in the chat? Or tap "
             "Try again to carry on yourself.")
CSO_BUSY = ("Our team is busy right now. I've asked them to join as soon as they can, so please stay here. Or tap Try "
            "again to carry on yourself.")
CSO_STILL_WAITING_RETRY = ("A colleague from our team will be with you shortly. If you'd rather carry on yourself, "
                           "tap Try again.")

DIETARY_DISCLAIMER = (
    "I can't confirm dietary, allergen, ingredient or suitability details from the approved "
    "catalogue; our team can confirm those for you."
)
DIETARY_WORDS = re.compile(
    r"\b(?:vegetarian|vegan|halal|kosher|gluten|nut|nuts|dairy|lactose|allerg\w*|"
    r"spicy|pork|beef|seafood|egg|eggs|ingredient\w*|calorie\w*|healthy|contain\w*|made\s+(?:of|with|from)|"
    r"what'?s\s+in|suitab\w*|kids?|child(?:ren)?|toddlers?|pregnan\w*|safe\s+for)\b",
    re.IGNORECASE,
)


# sensitive numbers are refused, data requests go to the team, long messages are not read.
SENSITIVE_REFUSED = ("For your safety, please don't share NRIC, card, passport or bank numbers here. We don't need "
                     "them for your catering order, so I haven't saved that message.")
DATA_REQUEST = (f"To see, correct or delete the personal data we hold, or to withdraw your consent, please email our "
                f"team at {SALES_EMAIL}. They'll help you.")
MESSAGE_TOO_LONG = "That message is too long for me to read. Please send it in shorter parts."
# "Explore menus" on WhatsApp (conversation/nodes/explore.py)
EXPLORE_WELCOME = "Sure, have a look around. Nothing is ordered until you say so."
EXPLORE_HELP = ("You can tap a menu group or a menu, or type its name. Type \"menu groups\" to see every group, "
                "or \"start an order\" when you're ready.")
EXPLORE_GONE = "Sorry, that isn't on our menu any more."
# the kind of catering first
EXPLORE_KINDS = ("What would you like to look at?\n\n"
                 "• Takeaway: mini buffets, party sets, bentos and packed meals\n"
                 "• Buffets & events: full buffets, banquets, weddings, celebrations and more")
EXPLORE_KIND_FACTS = {"takeaway": "Mini buffets, party sets, bentos, packed meals",
                      "buffet": "Full buffets, banquets, weddings and more"}
EXPLORE_START = "Sure, let's start your order."  # nothing is asked about who is ordering


def explore_order_menu(menu: str) -> str:
    """The order's first question follows."""
    return f"Great choice! Let's start your order for {menu}. I'll keep this menu for you."


# exploring from the middle of an order
EXPLORE_IN_ORDER_WELCOME = ("Sure, have a look around. Your order is saved: tap Back to my order whenever you're "
                            "ready.")
EXPLORE_BACK = "Sure, back to your order."
EXPLORE_HINT = "Type \"Explore menus\" to look through them now: your order stays saved."


def explore_switch_menu(menu: str, previous: str | None) -> str:
    """The menu chosen while exploring goes into the order; the order's next step follows."""
    if previous:
        return f"Great choice! I've replaced {previous} with {menu} in your order."
    return f"Great choice! I'll use {menu} for your order."


SMALLTALK = "Happy to help."
CLARIFY_UNCLEAR = "Sorry, I didn't quite catch that."
# a natural off-topic reply. Fixed wording (the model only labels the message):
# the first two rotate, the third and later in a row are short. The order's current question always follows.
OUT_OF_SCOPE_LINES = (
    "That's outside what I can help with. I'm a catering ordering assistant, so I can help you plan your order "
    "and choose from our menus.",
    "I'm only able to help with catering orders, so I can't answer that one. Let's carry on with your order.",
    "I can only help with your catering order.",
)
OUT_OF_SCOPE = OUT_OF_SCOPE_LINES[0]
_THANKS_WORDS = re.compile(r"\b(?:thanks?|thank\s+you|thx|ty|cheers|appreciate\w*)\b", re.IGNORECASE)
_HOW_ARE_YOU = re.compile(r"\bhow\s+(?:are|r)\s+(?:you|u)\b|\bhow'?s\s+it\s+going\b|\bhow\s+do\s+you\s+do\b",
                          re.IGNORECASE)


def off_topic_line(order: dict) -> str:
    """the off-topic line, by how many replies in a row before this one were off-topic too."""
    streak = 0
    for turn in reversed([t for t in order.get("recent_turns") or [] if t.get("role") == "assistant"]):
        if not str(turn.get("text") or "").startswith(OUT_OF_SCOPE_LINES):
            break
        streak += 1
    return OUT_OF_SCOPE_LINES[min(streak, len(OUT_OF_SCOPE_LINES) - 1)]


_HELLO = re.compile(r"^\s*(?:hi+|hello|hey+|hiya|good (?:morning|afternoon|evening))\b[\s!.]*\w{0,10}[\s!.]*$",
                    re.IGNORECASE)


def smalltalk_line(message: str) -> str:
    """thanks and "how are you" get a human reply; other smalltalk keeps the short one. A "hi" in the middle
    of an order is greeted back, and the order's question follows."""
    if _HELLO.match(message or ""):
        return "Hi again!"
    if _HOW_ARE_YOU.search(message):
        return "I'm doing well, thanks for asking!"
    if _THANKS_WORDS.search(message):
        return "You're welcome!"
    return SMALLTALK



def customer_safe(text: str) -> str:
    text = _LEFTOVER.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def contains_internal_instruction(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in INTERNAL_MARKERS)
