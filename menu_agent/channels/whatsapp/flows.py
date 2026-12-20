"""WhatsApp Flows: the web chat's intake forms as static WhatsApp Flows.

Static Flows only: fixed forms, no data endpoint, no encryption. Required fields match the web chat; the
delivery fields appear only when "Delivery" is chosen, and the delivery address only for "A different address"
. The same four forms as the web chat cards (``presentation.ui_blocks.FORMS``): "Your
details", "Tell us about the event", "Billing details" and "Delivery details".

* ``flow_json(form)`` is the Flow JSON to paste into WhatsApp Manager → Flows (or export all four with
  ``python -m menu_agent.channels.whatsapp.flows export <folder>``).
* When a reply's question is the first open field of one of these forms (the web chat would show the card), the
  webhook also sends the Flow (``flow_message``), if its Flow ID is in ``.env``. Typing an answer still works.
* The submitted form comes back as an ``nfm_reply`` message (``read_reply``). Its answers are given to the agent
  one by one, each as the plain answer to the question being asked (as the web chat's form does), so every
  value is validated exactly as if the customer had typed it.

``.env``: WHATSAPP_FLOW_CUSTOMER_ID, WHATSAPP_FLOW_EVENT_ID, WHATSAPP_FLOW_BILLING_ID, WHATSAPP_FLOW_DELIVERY_ID
(empty: no Flow, text only)
and WHATSAPP_FLOW_MODE (``draft`` while testing, the default; ``published`` once the Flows are published).
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ...domain.field_specs import SAME_AS_BILLING
from ...domain.validation.billing_information import AddressParts
from ...domain.validators import earliest_date, policy
from ...presentation.ui_blocks import (
    ADDRESS_CHOICE,
    DIFFERENT_ADDRESS,
    FORMS,
    OCCASION_IDEAS,
)

FLOW_JSON_VERSION = "7.0"
SINGAPORE = ZoneInfo("Asia/Singapore")
TOKEN_PREFIX = "menu-agent"
MAX_BODY = 1024  # WhatsApp limit for an interactive message body
ENV_IDS = {"customer": "WHATSAPP_FLOW_CUSTOMER_ID", "event": "WHATSAPP_FLOW_EVENT_ID",
           "billing": "WHATSAPP_FLOW_BILLING_ID", "delivery": "WHATSAPP_FLOW_DELIVERY_ID"}
SCREENS = {"customer": "CUSTOMER", "event": "EVENT", "billing": "BILLING", "delivery": "DELIVERY"}
BUTTONS = {"customer": "Fill in your details", "event": "Fill in event details", "billing": "Fill in billing",
           "delivery": "Fill in delivery"}
# every Flow has a heading, a short intro and a closing note, and ends with "Confirm"
SUBMIT = "Confirm"
# headings without icons
HEADINGS = {"customer": "Welcome", "event": "Let's plan your event",
            "billing": "Who should we bill?",
            "delivery": "How should your food reach you?"}
CAPTIONS = {"customer": "We only use these details for your catering order.",
            "event": "Only the date and number of guests are needed now. You can add the rest later in the chat.",
            "billing": "The phone number is optional. We only use these details for your invoice.",
            "delivery": "Times go up to the kitchen's closing time and can't be later than your eating time."}
INTRO = {"customer": ("I'm your menu assistant. Tell me who the order is for, and I'll help you find "
                      "the right menu for your event. Your order confirmation goes to this email."),
         "event": "Tell me a little about your event, and I'll suggest menus that suit your occasion, guests and "
                  "budget.",
         "billing": "Almost there! Tell me who the invoice is for and where it goes.",
         "delivery": "Choose delivery or self-collect. For delivery, I'll ask for the address on the next screen."}
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")


def _times() -> list[dict[str, str]]:
    """07:00 to the latest time the agent accepts (MENU_AGENT_LATEST_TIME, default 19:30: the kitchen closes), every 30 minutes. The agent still checks each time against its rules."""
    hour, minute = (int(part) for part in policy().latest_time.split(":")[:2])
    options = []
    for minutes in range(7 * 60, hour * 60 + minute + 1, 30):
        hour, minute = divmod(minutes, 60)
        shown = f"{hour % 12 or 12}:{minute:02d} {'am' if hour < 12 else 'pm'}"
        options.append({"id": f"{hour:02d}:{minute:02d}", "title": shown})
    return options


YES_NO = [{"id": "Yes", "title": "Yes"}, {"id": "No", "title": "No"}]
# contact_type -> (label, helper text) of the name box; None: not answered yet
NAME_LABELS = {"COMPANY": ("Company name", "The company the order is for"),
               "PERSON": ("Your name", "As it should appear on your order"),
               None: ("Name or company", "As it should appear on your order")}
OTHER = "Other"
OCCASION_OTHER = "occasion_other"  # not a field: its text is read back as the occasion

# field -> the Flow component (name = the agent's field name, so the reply maps back without a table).
# Labels: at most 20 characters (Meta truncates longer ones on small screens). Yes/no and delivery-or-collect
# are radio buttons; the times are drop-downs; the dates can't be in the past (``min_date``, sent with the Flow).
MAX_LABEL = 20
COMPONENTS: dict[str, dict[str, Any]] = {
    # each box follows the agent's own rule for that field (domain/validation/*.py);
    # max-chars is set everywhere because Meta's default is 80 characters
    # the name box follows the Individual / Company answer, as on the web chat's form;
    # its label and helper come with the Flow message (NAME_LABELS, ``_initial``)
    "customer_name": {"type": "TextInput", "label": "${data.name_label}", "input-type": "text", "max-chars": 100,
                      "helper-text": "${data.name_helper}"},
    "customer_email": {"type": "TextInput", "label": "Email", "input-type": "email", "max-chars": 320,
                       "helper-text": "e.g. name@company.com"},
    # the occasion is picked from a list; "Other" opens a text box (OCCASION_OTHER)
    "occasion": {"type": "Dropdown", "label": "Occasion",
                 "data-source": [{"id": idea, "title": idea} for idea in [*OCCASION_IDEAS, OTHER]]},
    OCCASION_OTHER: {"type": "TextInput", "label": "Tell us the occasion", "input-type": "text", "max-chars": 100,
                     "helper-text": "e.g. product launch, farewell lunch"},
    "event_date": {"type": "DatePicker", "label": "Event date", "min-date": "${data.min_date}"},
    "packs_count": {"type": "TextInput", "label": "Number of guests", "input-type": "number"},
    "eating_time": {"type": "Dropdown", "label": "Eating time", "data-source": _times()},
    "budget_per_pax": {"type": "TextInput", "label": "Budget per guest", "input-type": "text",
                       "helper-text": "SGD, e.g. 20 or 20-25"},
    "billing_attention": {"type": "TextInput", "label": "Billing attention", "input-type": "text", "max-chars": 100,
                          "helper-text": "The person the bill is addressed to"},
    "billing_phone": {"type": "TextInput", "label": "Billing phone", "input-type": "phone", "max-chars": 50,
                      "helper-text": "Singapore number, e.g. 9123 4567"},
    "billing_address": {"type": "TextArea", "label": "Billing address", "max-length": 300,
                        "helper-text": "Block, street, unit number and building"},
    "billing_postal_code": {"type": "TextInput", "label": "Billing postal code", "input-type": "number",
                            "min-chars": 6, "max-chars": 6, "helper-text": "6 digits, e.g. 018956"},
    "delivery_type": {"type": "RadioButtonsGroup", "label": "Delivery or collect",
                      "data-source": [{"id": "Delivery", "title": "Delivery"},
                                      {"id": "Self-collect", "title": "Self-collect"}]},
    "delivery_date": {"type": "DatePicker", "label": "Delivery/pickup date", "min-date": "${data.min_date}",
                      "max-date": "${data.max_date}", "helper-text": "On or before the event date"},
    "delivery_time_from": {"type": "Dropdown", "label": "Delivery/pickup time", "data-source": _times()},
    ADDRESS_CHOICE: {"type": "RadioButtonsGroup", "label": "Delivery address",
                     "data-source": [{"id": SAME_AS_BILLING, "title": SAME_AS_BILLING},
                                     {"id": DIFFERENT_ADDRESS, "title": DIFFERENT_ADDRESS}]},
    "delivery_address": {"type": "TextArea", "label": "Delivery address", "max-length": 300,
                         "helper-text": "Block, street, unit number and building"},
    "delivery_postal_code": {"type": "TextInput", "label": "Postal code", "input-type": "number",
                             "min-chars": 6, "max-chars": 6, "helper-text": "6 digits, e.g. 018956"},
    "delivery_attention": {"type": "TextInput", "label": "Contact name", "input-type": "text", "max-chars": 200,
                           "helper-text": "Who receives the food"},
    "delivery_phone": {"type": "TextInput", "label": "Contact phone", "input-type": "phone", "max-chars": 50,
                       "helper-text": "Singapore number, e.g. 9123 4567"},
    "lift_available": {"type": "RadioButtonsGroup", "label": "Lift available", "data-source": YES_NO},
    "special_instruction": {"type": "TextArea", "label": "Special instructions", "max-length": 2000,
                            "helper-text": "Access, timing or other notes"},
}
# (27): the billing and the delivery address in the booking's parts, one box each;
# read back as one address line (domain.validation.billing_information.AddressParts) and checked like a typed address
PART_BOXES: dict[str, dict[str, Any]] = {
    "block_no": {"type": "TextInput", "label": "Block / house no.", "input-type": "text", "max-chars": 10,
                 "helper-text": "e.g. 12 or 123A"},
    "street": {"type": "TextInput", "label": "Street", "input-type": "text", "max-chars": 100,
               "helper-text": "e.g. Marina View"},
    "building_name": {"type": "TextInput", "label": "Building", "input-type": "text", "max-chars": 100,
                      "helper-text": "e.g. Asia Square Tower 1"},
    "floor_no": {"type": "TextInput", "label": "Floor", "input-type": "text", "max-chars": 3, "helper-text": "e.g. 08"},
    "unit_no": {"type": "TextInput", "label": "Unit", "input-type": "text", "max-chars": 10, "helper-text": "e.g. 33"},
}
REQUIRED_PARTS = ("block_no", "street")


def address_parts(kind: str) -> tuple[str, ...]:
    """"billing" -> ("billing_block_no", "billing_street", …): the address boxes of one address."""
    return tuple(f"{kind}_{part}" for part in PART_BOXES)


COMPONENTS.update({f"{kind}_{part}": box for kind in ("billing", "delivery") for part, box in PART_BOXES.items()})
# required exactly as in the web chat (field_specs.skip_allowed); delivery-only fields
# appear, and are required, only when "Delivery" is chosen. Billing: the phone is optional.
REQUIRED = {"customer_name", "customer_email", "event_date", "packs_count", "eating_time",
            "billing_attention", "billing_block_no",
            "billing_street", "billing_postal_code", "delivery_type"}
ADDRESS_PARTS = address_parts("billing")
DELIVERY_ONLY = ("delivery_address", "delivery_postal_code", "delivery_attention", "delivery_phone",
                 "lift_available", "special_instruction")  # no parking or setup
# optional unless MENU_AGENT_REQUIRE_DELIVERY_CONTACT is on (field_specs: required_when), as in the chat
CONTACT_FIELDS = {"billing_phone", "delivery_attention", "delivery_phone"}
PHONE_FIELDS = {"billing_phone", "delivery_phone"}  # mandatory unless MENU_AGENT_REQUIRE_PHONES is off
# A Flow can't use one name twice, not even in the two branches of an "If": the self-collect
# branch's time is "pickup_time" and is read back as the delivery/pickup time.
PICKUP_TIME = "pickup_time"
DATA = {"customer": {"name_label": {"type": "string", "__example__": "Your name"},
                     "name_helper": {"type": "string", "__example__": "As it should appear on your order"}},
        "billing": {},
        "event": {"min_date": {"type": "string", "__example__": "2026-11-11"}},
        "delivery": {"min_date": {"type": "string", "__example__": "2026-11-11"},
                     "max_date": {"type": "string", "__example__": "2026-12-11"}}}
# delivery is two screens. The first asks delivery or self-collect, the date and the time;
# "Continue" opens the second, which asks the address and venue details for a delivery only.
DETAILS_SCREEN = "DELIVERY_DETAILS"
FIRST_SCREEN = ("delivery_type", "delivery_date", "delivery_time_from", PICKUP_TIME)
CONTINUE = "Continue"


def fields(form: str) -> tuple[str, ...]:
    return FORMS[form][3]


def _input(name: str, required: bool) -> dict[str, Any]:
    if name in CONTACT_FIELDS and policy().require_delivery_contact:  # MENU_AGENT_REQUIRE_DELIVERY_CONTACT
        required = True
    if name in PHONE_FIELDS and policy().require_phones:
        required = True
    return {"name": name, "required": required, **COMPONENTS[name]}


def _heading(text: str) -> dict[str, Any]:
    return {"type": "TextSubheading", "text": text}


def _children(form: str) -> list[dict[str, Any]]:
    if form == "event":
        other = {"type": "If", "condition": f"${{form.occasion}} == '{OTHER}'", "then": [_input(OCCASION_OTHER, False)]}
        return [_input("occasion", False), other, *(_input(name, name in REQUIRED) for name in fields(form)[1:])]
    if form == "billing":  # the address box is its parts
        names = [part for name in fields(form) for part in (ADDRESS_PARTS if name == "billing_address" else (name,))]
        return [_input(name, name in REQUIRED) for name in names]
    if form == "customer":
        return [_input(name, name in REQUIRED) for name in fields(form)]
    rules = policy()
    pickup = {**_input("delivery_time_from", rules.require_collection_time), "name": PICKUP_TIME,
              "label": "Pickup time"}
    when = {"type": "If", "condition": "${form.delivery_type} == 'Delivery'",
            "then": [_input("delivery_time_from", True)]}
    if rules.require_collection_time:  # no pickup time unless it is required
        when["else"] = [pickup]
    return [_input("delivery_type", True), _input("delivery_date", rules.require_fulfilment_date), when]


def _details() -> list[dict[str, Any]]:
    """The second delivery screen: the address and venue for a delivery, a short note for self-collect."""
    address = [*(_input(name, name.endswith(REQUIRED_PARTS)) for name in address_parts("delivery")),
               _input("delivery_postal_code", True)]
    delivery = [{"type": "TextHeading", "text": "Where should we deliver?"},
                _heading("Address and contact"), _input(ADDRESS_CHOICE, True),
                {"type": "If", "condition": f"${{form.{ADDRESS_CHOICE}}} == '{DIFFERENT_ADDRESS}'", "then": address},
                *(_input(name, False) for name in DELIVERY_ONLY[2:4]),
                _heading("At the venue"),
                *(_input(name, name == "lift_available") for name in DELIVERY_ONLY[4:])]  # lift required
    collect = [{"type": "TextHeading", "text": "All set for self-collect"},
               {"type": "TextBody", "text": "Tap Confirm and I'll note your collection details."}]
    return [{"type": "If", "condition": "${data.delivery_type} == 'Delivery'", "then": delivery, "else": collect}]


def flow_json(form: str) -> dict[str, Any]:
    """The static Flow for one form, with the same required fields as the web chat's form. One screen, except
    delivery (two: see DETAILS_SCREEN)."""
    title, _, _, names = FORMS[form]
    payload = {name: f"${{form.{name}}}" for name in names}
    if form == "event":
        payload[OCCASION_OTHER] = f"${{form.{OCCASION_OTHER}}}"
    if form == "billing":  # the address parts, not one address box
        payload.pop("billing_address")
        payload.update({part: f"${{form.{part}}}" for part in ADDRESS_PARTS})
    if form == "delivery":
        return _delivery_flow(title, names)
    footer = {"type": "Footer", "label": SUBMIT, "on-click-action": {"name": "complete", "payload": payload}}
    return {"version": FLOW_JSON_VERSION, "screens": [{
        "id": SCREENS[form], "title": title, "terminal": True, "success": True, "data": DATA[form],
        "layout": {"type": "SingleColumnLayout", "children": [
            {"type": "Form", "name": "form", "children": [
                {"type": "TextHeading", "text": HEADINGS[form]}, {"type": "TextBody", "text": INTRO[form]},
                *_children(form), {"type": "TextCaption", "text": CAPTIONS[form]}, footer]}]}}]}


def _first_screen() -> tuple[str, ...]:
    """The first delivery screen's fields; the pickup time only when a collection time is required."""
    return FIRST_SCREEN if policy().require_collection_time else tuple(n for n in FIRST_SCREEN if n != PICKUP_TIME)


def _delivery_flow(title: str, names: tuple[str, ...]) -> dict[str, Any]:
    on_first = _first_screen()
    carried = {name: f"${{form.{name}}}" for name in on_first}
    onward = {"type": "Footer", "label": CONTINUE,
              "on-click-action": {"name": "navigate", "next": {"type": "screen", "name": DETAILS_SCREEN},
                                  "payload": carried}}
    payload = {name: f"${{data.{name}}}" if name in FIRST_SCREEN else f"${{form.{name}}}" for name in names}
    if PICKUP_TIME in on_first:
        payload[PICKUP_TIME] = f"${{data.{PICKUP_TIME}}}"
    payload[ADDRESS_CHOICE] = f"${{form.{ADDRESS_CHOICE}}}"
    payload.pop("delivery_address")  # the address parts, not one address box
    payload.update({part: f"${{form.{part}}}" for part in address_parts("delivery")})
    finish = {"type": "Footer", "label": SUBMIT, "on-click-action": {"name": "complete", "payload": payload}}
    first = {"id": SCREENS["delivery"], "title": title, "data": DATA["delivery"],
             "layout": {"type": "SingleColumnLayout", "children": [{"type": "Form", "name": "form", "children": [
                 {"type": "TextHeading", "text": HEADINGS["delivery"]},
                 {"type": "TextBody", "text": INTRO["delivery"]},
                 *_children("delivery"), {"type": "TextCaption", "text": CAPTIONS["delivery"]}, onward]}]}}
    second = {"id": DETAILS_SCREEN, "title": title, "terminal": True, "success": True,
              "data": {name: {"type": "string", "__example__": "Delivery" if name == "delivery_type" else ""}
                       for name in on_first},
              "layout": {"type": "SingleColumnLayout", "children": [{"type": "Form", "name": "form", "children": [
                  *_details(), finish]}]}}
    return {"version": FLOW_JSON_VERSION, "screens": [first, second]}


def _initial(form: str, state: dict[str, Any]) -> dict[str, Any]:
    """The values the Flow opens with: the earliest date the agent accepts (MENU_AGENT_MIN_LEAD_DAYS working days
    after today, default 3:)."""
    if not DATA[form]:
        return {}
    if form == "customer":  # "Company name" or "Your name", from the Individual / Company answer
        label, helper = NAME_LABELS.get(state.get("contact_type"), NAME_LABELS[None])
        return {"name_label": label, "name_helper": helper}
    earliest = earliest_date(datetime.now(SINGAPORE).date())
    if form != "delivery":
        return {"min_date": earliest.isoformat()}
    try:  # the delivery or collection date can't be after the event date (validators.py)
        latest = date.fromisoformat(str(state.get("event_date") or ""))
    except ValueError:
        latest = earliest + timedelta(days=365)
    return {"min_date": earliest.isoformat(), "max_date": max(latest, earliest).isoformat()}


# ------------------------------------------------------------------------------------------------- sending
def flow_id(form: str) -> str:
    return os.getenv(ENV_IDS[form], "").strip()


def flow_mode() -> str:
    return "published" if os.getenv("WHATSAPP_FLOW_MODE", "").strip().lower() == "published" else "draft"


def form_for(ui: Any) -> str | None:
    """The form a reply's web card is (a multi-field intake form), or None."""
    if not isinstance(ui, dict) or ui.get("type") != "form" or len(ui.get("fields") or []) < 2:
        return None
    return next((key for key, (title, *_rest) in FORMS.items() if title == ui.get("title")), None)


def flow_message(to: str, form: str, body: str, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The interactive Flow message for ``form`` (``state``: the order as the reply left it), or None when its
    Flow ID is not set."""
    identifier = flow_id(form)
    if not identifier:
        return None
    state = state or {}
    parameters = {"flow_message_version": "3",
                  "flow_token": f"{TOKEN_PREFIX}:{form}:{state.get('stage') or ''}",
                  "flow_id": identifier, "flow_cta": BUTTONS[form], "flow_action": "navigate",
                  "flow_action_payload": {"screen": SCREENS[form]}}
    initial = _initial(form, state)
    if initial:  # Meta refuses an empty "data" object (#131009): only the forms with dates send it
        parameters["flow_action_payload"]["data"] = initial
    if flow_mode() == "draft":
        parameters["mode"] = "draft"  # Meta allows sending a draft Flow for testing only
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "interactive",
            "interactive": {"type": "flow", "body": {"text": body[:MAX_BODY]},
                            "action": {"name": "flow", "parameters": parameters}}}


# ------------------------------------------------------------------------------------------------- receiving
def _date_text(value: str) -> str:
    """"2026-12-10" (or a millisecond timestamp from older Flow versions) -> "10 December 2026"."""
    try:
        day = (datetime.fromtimestamp(int(value) / 1000, UTC).date() if value.isdigit()
               else date.fromisoformat(value))
    except (ValueError, OverflowError):
        return value
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def read_reply(message: dict[str, Any]) -> tuple[str, dict[str, str], str | None] | None:
    """A submitted Flow: (form, answers by field, stage when it was sent), or None for anything else."""
    interactive = message.get("interactive") or {}
    if message.get("type") != "interactive" or interactive.get("type") != "nfm_reply":
        return None
    try:
        data = json.loads((interactive.get("nfm_reply") or {}).get("response_json") or "{}")
    except ValueError:
        return None
    token = str(data.get("flow_token") or "").split(":")
    if len(token) != 3 or token[0] != TOKEN_PREFIX or token[1] not in FORMS:
        return None
    form = token[1]
    if data.get(PICKUP_TIME) not in (None, "") and data.get("delivery_time_from") in (None, ""):
        data["delivery_time_from"] = data[PICKUP_TIME]  # self-collect: the pickup time
    if data.get("occasion") == OTHER:  # "Other": the typed occasion, or none (the chat asks)
        data["occasion"] = data.get(OCCASION_OTHER) or ""
    for kind in ("billing", "delivery"):  # the address parts as one line
        block, street, building, floor, unit = (data.get(part) or None for part in address_parts(kind))
        if any((block, street, building, floor, unit)):
            data[f"{kind}_address"] = AddressParts(block_no=block, street=street, building=building, floor=floor,
                                                   unit=unit).line
    if data.get(ADDRESS_CHOICE) == SAME_AS_BILLING:  # answered as the delivery address
        data["delivery_address"] = SAME_AS_BILLING
    answers = {}
    for name in fields(form):
        value = data.get(name)
        text = " ".join(str(value).split()) if value not in (None, "") else ""
        if text and name in {"event_date", "delivery_date"}:
            text = _date_text(text)
        if text:
            answers[name] = text
    return form, answers, token[2] or None


def summary(form: str, answers: dict[str, str]) -> str:
    """What the customer sent, one ``Label: value`` per line (for the conversation history)."""
    labels = {name: COMPONENTS[name]["label"] for name in fields(form)}
    labels["customer_name"] = "Name"  # its Flow label comes with the message
    return "\n".join(f"{labels[name]}: {value}" for name, value in answers.items())


# ------------------------------------------------------------------------------------------------- export
def export(folder: str | Path) -> list[Path]:
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for form in FORMS:
        path = target / f"menu_agent_{form}_flow.json"
        path.write_text(json.dumps(flow_json(form), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written.append(path)
    return written


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "export":
        for written_path in export(sys.argv[2]):
            print(written_path)
    else:
        print("usage: python -m menu_agent.channels.whatsapp.flows export <folder>")
