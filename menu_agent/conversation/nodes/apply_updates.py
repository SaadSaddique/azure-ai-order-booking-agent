"""Apply validated values (deterministic).

Rules:
* a validated candidate fills an open intake field;
* a validated candidate for an already-filled field is only a *correction*
  (deferred to ``edit_order``) when the message is a correction or the model
  marked it ``correct``; it never overwrites silently;
* the raw message answers the field that was asked, and that answer is applied
  even if the field was filled earlier (fixes K2), unless the turn is a
  question/smalltalk/out-of-scope/unclear turn, the field needs an echo
  clarification, or the customer negated it;
* an invalid answer is rejected only if nothing else in the message was usable;
* at the catalogue and review stages only corrections are collected (no silent fills).
"""

from __future__ import annotations

import re

from ...domain.catalogue import (
    CHANGE_BILLING_ADDRESS,
    CHANGE_DELIVERY_ADDRESS,
    WHICH_ADDRESS,
    WHICH_ADDRESS_QUESTION,
    declines_order_type,
    field_to_change,
    update_field_parts,
)
from ...domain.dependencies import unskip
from ...domain.field_specs import (
    CATALOGUE_STAGES,
    COPY_FROM,
    FIELD_BY_NAME,
    LOOKUP_DIFFERENT_ADDRESS,
    REVIEW_STAGE,
    TYPING_ADDRESS,
    address_lookup_on,
    copy_answer,
    different_address,
    label_for,
    parse_answer,
    question_for,
    same_as_billing,
    skip_allowed,
)
from ...domain.policies import (
    field_is_open,
    is_intake_stage,
    ruled_out,
    validate_candidate,
)
from ...domain.state import OrderDraft
from ...domain.validation.billing_information import ADDRESS_FORMAT, postal_only
from ...domain.validation.customer_information import email_suggestion
from ...domain.validators import policy, value_problem
from ...integrations.onemap import Unavailable
from ...presentation import replies
from ...presentation.ui_blocks import form_answers
from ...services.customer_session import on_whatsapp
from ..state import GraphDeps, GraphState

_NO_RAW_ANSWER = {"greeting", "question", "confirm", "smalltalk", "out_of_scope", "unclear"}
PENDING = "pending_confirmation"   # {"field", "value", "attempts"}: asked, not applied until "yes"
ATTEMPTS = "clarify_attempts"      # field -> failed attempts (a format example appears from the 2nd)
# Fallback only (no model proposal this turn): plain yes/no answers. With the model on,
# the typed action ("affirm"/"deny") decides (LLM-first).
_YES = {"yes", "y", "yeah", "yep", "yes please", "correct", "right", "that's right", "thats right", "sure", "ok", "okay"}
_NO = {"no", "n", "nope", "no thanks", "wrong", "not right", "incorrect"}


def _yes_no(state: GraphState) -> str | None:
    """The answer to a value asked back: a plain yes or no is read here first,
    so it never depends on the model; "no" was once read as "decline" (not "deny") and asked for the email again,
    while "No" kept the typed one. Otherwise the model's action decides; "decline" is a no as well."""
    text = " ".join(state["message"].lower().replace("!", " ").replace(".", " ").replace(",", " ").split())
    if text in _YES or text in _NO:
        return "yes" if text in _YES else "no"
    if state.get("proposal") is not None:
        action = state["interpretation"].get("action")
        return "yes" if action == "affirm" else "no" if action in ("deny", "decline") else None
    return None


def _large_count(field: str, value: object) -> bool:
    limit = policy().confirm_packs_above
    return field == "packs_count" and bool(limit) and str(value).isdigit() and int(value) > limit


def _to_check(field: str, value: object) -> dict | None:
    """A value asked back before it is applied: a very large guest count, or an email whose
    domain looks like a slip ("ana@gmial.com": "Did you mean ana@gmail.com?"; No keeps what was typed)."""
    if _large_count(field, value):
        return {"field": field, "value": value, "attempts": 1}
    suggested = email_suggestion(str(value)) if field == "customer_email" else None
    return {"field": field, "value": suggested, "attempts": 1, "typed": value} if suggested else None


def _ask_back(draft: dict, check: dict) -> str:
    draft[PENDING] = check
    return replies.confirm_value(check["field"], check["value"], kept=check.get("typed"))


def _resolve_pending(state: GraphState, draft: dict, pending: dict) -> dict | list[str] | None:
    """Apply, drop or keep a value that waits for the customer's yes/no.

    Returns the reply for a "no" (the question is asked again), the confirmed field for a "yes" (the rest of
    the message is still read), or None when the message did not answer it."""
    field = pending.get("field")
    answer = _yes_no(state)
    draft[PENDING] = None
    if answer == "yes":
        ok, value = validate_candidate(field, pending.get("value"))
        problem = value_problem(field, value, draft) if ok else "invalid"
        if ok and not problem:
            draft[field] = value
            unskip(draft, field)
            draft.setdefault(ATTEMPTS, {}).pop(field, None)
            return [field]
        return []
    if answer == "no" and pending.get("typed"):  # "No" to a suggested email keeps the one typed
        ok, value = validate_candidate(field, pending["typed"])
        if ok:
            draft[field] = value
            unskip(draft, field)
            return [field]
    if answer == "no":
        return {"order": OrderDraft.from_legacy(draft), "applied_fields": [], "corrections": [],
                "validation_rejected": True, "reply_parts": [replies.asked_again(question_for(field, draft))],
                "trace": [{"node": "apply_updates", "applied": [], "confirmed": False}]}
    return None  # the customer answered something else: process it normally


def note_occasion(draft: dict, before: dict, interpretation: dict) -> None:
    """keep the model's main occasion with the occasion it read (a changed occasion without
    one drops the old kind, so the words decide), and a meal named in the message."""
    if draft.get("occasion") != before.get("occasion"):
        kind = interpretation.get("occasion_kind")
        if kind and kind != "not_an_occasion" and draft.get("occasion"):
            draft["occasion_kind"] = kind
        else:
            draft.pop("occasion_kind", None)
    if interpretation.get("meal"):
        draft["meal"] = interpretation["meal"]


def _copy_billing_address(draft: dict) -> list[str]:
    """"Same as billing address" fills the delivery address and postal code."""
    copied = []
    for field, source in (("delivery_address", "billing_address"), ("delivery_postal_code", "billing_postal_code")):
        if draft.get(source) not in (None, "") and (field == "delivery_address" or field_is_open(draft, field)):
            draft[field] = draft[source]
            unskip(draft, field)
            copied.append(field)
    return copied


def _form_lines(message: str, draft: dict, applied: list[str], corrections: list[str],
                taken: set[str] | None = None) -> tuple[list[str], list[str]]:
    """a combined web form answer, one "Label: value" line per field. Each line is read
    in the form's order through the same checks as the answer typed alone (format, then the business rules). A
    labelled line is the surest reading of its field, so a line that passes wins over what the model or the
    keyword reader took from the whole message (which can read the label "Delivery or self-collect" as
    self-collect); in the run the model left out "Same as billing address" and "Skip". A line that fails is left to
    the usual question, with the rule's reason; a field filled before this turn is not changed here. Returns the
    fields filled here and the reasons for lines a business rule refused ("at least 1 hour before eating")."""
    filled: list[str] = []
    reasons: list[str] = []
    for field, value in form_answers(message, draft).items():
        if field in filled or field in corrections or (field not in applied and not field_is_open(draft, field)):
            continue
        if field in (taken or set()):
            continue  # a postal code alone, looked up
        if field == "delivery_address" and same_as_billing(value):
            filled += [f for f in _copy_billing_address(draft) if f not in applied and f not in filled]
            continue
        result = parse_answer(field, value, draft)
        if not result.valid:
            if result.message and not replies.is_generic_problem(result.message):
                reasons.append(result.message)  # e.g. "at least 1 hour before eating (3 pm) …"
            continue
        if result.skipped:
            if skip_allowed(field, draft):
                draft[field] = None
                draft["skipped_fields"] = list(dict.fromkeys([*(draft.get("skipped_fields") or []), field]))
                filled.append(field)
            continue
        problem = value_problem(field, result.value, draft)
        if problem or _to_check(field, result.value):  # the usual question follows ("did you mean …?" too)
            reasons += [problem] if problem else []
            continue
        draft[field] = result.value
        unskip(draft, field)
        if field not in applied:
            filled.append(field)
    return filled, reasons


_POSTAL_IN_TEXT = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def _form_address(state: GraphState, deps: GraphDeps, draft: dict) -> tuple[set[str], list[str], list[str]]:
    """the web form's one address field. A postal code alone is looked up in OneMap
    ("Is the address …?" is the next question, then the unit, as in the chat); a full address fills its postal code
    from the 6 digits in it, or else from OneMap's search for the address. Returns (address fields taken here, so the
    form's line is not read again; postal code fields filled; reasons to show)."""
    from .identify_customer import (  # local: identify_customer imports this module's neighbours
        ADDRESS_FIELDS,
        LOOKUP_DOWN,
        POSTAL_NOT_FOUND,
        _lookup_reply,
    )

    answers = form_answers(state["message"], draft)
    lookup = getattr(deps, "addresses", None)
    taken: set[str] = set()
    filled: list[str] = []
    reasons: list[str] = []
    for field, (postal_field, _kind) in ADDRESS_FIELDS.items():
        value = answers.get(field)
        if (not value or not field_is_open(draft, field) or same_as_billing(value)
                or not FIELD_BY_NAME[field].applies(draft)):
            continue
        code = postal_only(value)
        if code is not None:
            taken.add(field)
            try:
                found = lookup.postal(code) if lookup is not None else None
            except Unavailable:
                reasons.append(LOOKUP_DOWN)
                continue
            if lookup is None:
                reasons.append(LOOKUP_DOWN)
                continue
            missing = _lookup_reply(draft, field, found, POSTAL_NOT_FOUND.format(code=code))
            if found is None:
                reasons += missing
            continue
        if not field_is_open(draft, postal_field) or answers.get(postal_field):
            continue
        typed = _POSTAL_IN_TEXT.search(value)
        postal = typed.group(1) if typed else None
        if postal is None and lookup is not None:
            try:
                found = lookup.search(value)
            except Unavailable:
                found = None
            postal = found.postal if found is not None else None
        if postal is not None:
            draft[postal_field] = postal
            unskip(draft, postal_field)
            filled.append(postal_field)
    return taken, filled, reasons


def _form_corrections(message: str, draft: dict, taken: set[str]) -> list[dict]:
    """a form sent again for fields already answered (an older form still on screen,
    edited and sent): each line whose valid value differs from the saved one is a correction, shown as "Updated …"
    like any other (it was ignored without a word). A "Skip" line is the form's blank field, so it never clears a
    saved value; a line that fails the checks is left out. Returns accepted outcomes for ``edit_order``."""
    found: list[dict] = []
    for field, value in form_answers(message, draft).items():
        if field in taken or field_is_open(draft, field) or not FIELD_BY_NAME[field].applies(draft):
            continue
        if field == "delivery_address" and same_as_billing(value):
            for name, source in (("delivery_address", "billing_address"),
                                 ("delivery_postal_code", "billing_postal_code")):
                if draft.get(source) not in (None, "") and draft.get(name) != draft.get(source) and name not in taken:
                    found.append({"field": name, "source": "form", "accepted": True, "value": draft[source]})
            continue
        result = parse_answer(field, value, draft)
        if not result.valid or result.skipped or result.value in (None, ""):
            continue
        same = result.value == draft.get(field) or str(result.value) == str(draft.get(field))
        if same or value_problem(field, result.value, draft):
            continue
        found.append({"field": field, "source": "form", "accepted": True, "value": result.value})
    return found


def _change_request(state: GraphState, draft: dict, asked: str | None) -> dict | None:
    """"I want to change my billing address" (no new value) at an intake step asks
    that field again ("Sure, let's update … It's currently …"); once answered, the conversation goes back to the
    step it was at. "The address" with both addresses given asks which one, with a button for each."""
    interpretation = state["interpretation"]
    named = interpretation.get("edit_field") if interpretation.get("action") == "edit_field" else None
    target = field_to_change(state["message"], draft, named)
    if target is None or target == asked:
        return None
    if target == WHICH_ADDRESS:
        return {"order": OrderDraft.from_legacy(draft), "applied_fields": [], "corrections": [],
                "validation_rejected": True, "reply_parts": [WHICH_ADDRESS_QUESTION],
                "buttons": [CHANGE_BILLING_ADDRESS, CHANGE_DELIVERY_ADDRESS],
                "trace": [{"node": "apply_updates", "change_field": WHICH_ADDRESS}]}
    spec = FIELD_BY_NAME.get(target)
    answered = draft.get(target) not in (None, "") or target in (draft.get("skipped_fields") or [])
    if spec is None or not answered or not spec.applies(draft):
        return None  # not given yet: it is asked in its turn
    draft["stage"] = target
    draft.pop(TYPING_ADDRESS, None)  # both delivery address buttons again
    return {"order": OrderDraft.from_legacy(draft), "applied_fields": [], "corrections": [],
            "validation_rejected": True, "reply_parts": update_field_parts(target, draft),
            "trace": [{"node": "apply_updates", "change_field": target}]}


def apply_updates(state: GraphState, deps: GraphDeps) -> dict:
    order = state["order"]
    interpretation = state["interpretation"]
    intent = interpretation["intent"]
    correction_fields = set(interpretation.get("correction_fields") or [])
    accepted = [o for o in state["outcomes"] if o["accepted"]]

    if order.stage == REVIEW_STAGE or order.stage in CATALOGUE_STAGES:
        draft = order.to_legacy()
        corrections = [
            o["field"] for o in accepted
            if (intent == "correction" or o["field"] in correction_fields)
            and draft.get(o["field"]) != o["value"]
        ]
        edits = _form_corrections(state["message"], draft, set(corrections))
        corrections += [o["field"] for o in edits]
        return {"corrections": corrections, "outcomes": [*state["outcomes"], *edits],
                "trace": [{"node": "apply_updates", "review_corrections": corrections}]}
    if not is_intake_stage(order.stage):
        return {"trace": [{"node": "apply_updates", "skipped": "not_intake"}]}

    draft = order.to_legacy()
    pending = draft.get(PENDING)
    confirmed: list[str] | None = None
    if pending:
        # answered whatever the current step is. It used to be read only when its field was the
        # current step, so "yes" to "Did you mean <collection date>?" asked at another step was ignored, and
        # the stale confirmation hid the web cards for the rest of the conversation.
        resolved = _resolve_pending(state, draft, pending)
        if isinstance(resolved, dict):
            return resolved
        confirmed = resolved
    applied: list[str] = list(confirmed or [])
    corrections: list[str] = []
    confirm_parts: list[str] = []
    model_read = set((state.get("proposal_validation") or {}).get("accepted") or [])  # fields the model read
    for outcome in accepted:
        field = outcome["field"]
        check = _to_check(field, outcome["value"]) if field_is_open(draft, field) else None
        if check:
            confirm_parts.append(_ask_back(draft, check))
            continue
        # a value the model read for a field skipped earlier ("no budget", later "update the
        # budget to $25") is the customer's answer now, not a correction of an existing value.
        reopened = (field in model_read and draft.get(field) in (None, "")
                    and field in (draft.get("skipped_fields") or []))
        if field_is_open(draft, field) or reopened:
            draft[field] = outcome["value"]
            unskip(draft, field)
            applied.append(field)
        elif (intent == "correction" or field in correction_fields) and draft.get(field) != outcome["value"]:
            corrections.append(field)

    form_taken, postal_filled, address_reasons = _form_address(state, deps, draft)  # one address field
    for field in form_taken:  # the model's reading of a postal code alone as the address is not used
        if field in applied:
            applied.remove(field)
            draft[field] = None
    form_filled, form_reasons = _form_lines(state["message"], draft, applied, corrections, form_taken)
    applied += form_filled
    form_reasons = address_reasons + form_reasons
    applied += [field for field in postal_filled if field not in applied]  # from the address
    asked_taken = state.get("asked_field") in form_taken
    edits = _form_corrections(state["message"], draft, {*applied, *corrections})  # an older form, edited
    corrections += [o["field"] for o in edits]
    for field in [f for f in applied if ruled_out(f, draft)]:  # e.g. "self-collect" and an address in one message
        draft[field] = None
        applied.remove(field)

    asked = state.get("asked_field")
    rejected = False
    action = interpretation.get("action") or "none"
    if (asked == "contact_type" and asked not in applied and not confirm_parts and not draft.get("contact_type")
            and (action == "decline" or declines_order_type(state["message"]))):
        # "No, thanks" right after "Shall we start?" stops before any detail is
        # given, instead of asking the same question again
        draft["order_type"], draft["stage"] = None, "order_type"
        text = replies.ORDER_NOT_STARTED + (f" {replies.ORDER_NOT_STARTED_EXPLORE}"
                                            if on_whatsapp(state.get("channel")) else "")
        return {"order": OrderDraft.from_legacy(draft), "applied_fields": [], "corrections": corrections,
                "validation_rejected": True, "reply_parts": [text],
                "trace": [{"node": "apply_updates", "declined_start": True}]}
    if action == "decline" and asked and asked != "order_type" and asked not in applied and not confirm_parts:
        # (order type: declining the opening offer is answered politely by answer_question)
        # "no need" / "not now" to the pending question (model action)
        if skip_allowed(asked, draft):
            skipped = list(draft.get("skipped_fields") or [])
            draft["skipped_fields"] = skipped + ([asked] if asked not in skipped else [])
            applied.append(asked)
        else:
            return {"order": OrderDraft.from_legacy(draft), "applied_fields": applied, "corrections": corrections,
                    "validation_rejected": not applied,
                    "reply_parts": [f"The {label_for(asked, draft).lower()} is needed to prepare the order. "
                                    + question_for(asked, draft)],
                    "trace": [{"node": "apply_updates", "applied": applied, "declined_required": asked}]}
    change = _change_request(state, draft, asked) if not (applied or corrections or confirm_parts
                                                         or confirmed is not None) else None
    if change is not None:  # "change my billing address" at any step before review
        return change
    if (asked == "delivery_address" and asked not in applied and confirmed is None and not confirm_parts
            and different_address(state["message"])):  # "A different address": ask for it, as a small form
        draft[TYPING_ADDRESS] = True  # only "Same as billing" stays offered while they type it
        return {"order": OrderDraft.from_legacy(draft), "applied_fields": applied, "corrections": corrections,
                "validation_rejected": True,  # the postal code lookup offered first when it is on
                "reply_parts": [LOOKUP_DIFFERENT_ADDRESS if address_lookup_on()
                                else f"Sure. What's the delivery address? {ADDRESS_FORMAT}"],
                "trace": [{"node": "apply_updates", "applied": applied, "different_address": True}]}
    if (asked == "delivery_address" and asked not in applied and confirmed is None and not confirm_parts
            and same_as_billing(state["message"])):
        copied = _copy_billing_address(draft)
        if copied:
            applied += copied
        else:  # no billing address yet (billing is asked first, so only on an old draft)
            return {"order": OrderDraft.from_legacy(draft), "applied_fields": applied, "corrections": corrections,
                    "validation_rejected": not applied,
                    "reply_parts": [replies.NO_BILLING_ADDRESS + " " + question_for(asked, draft)],
                    "trace": [{"node": "apply_updates", "applied": applied, "same_as_billing": False}]}
    if (asked in COPY_FROM and asked not in applied and confirmed is None and not confirm_parts
            and copy_answer(asked, state["message"])):  # "Same as event date" / "Same as billing"
        copied = parse_answer(asked, state["message"], draft)
        if not copied.valid:
            return {"order": OrderDraft.from_legacy(draft), "applied_fields": applied, "corrections": corrections,
                    "validation_rejected": not applied,
                    "reply_parts": [f"{copied.message} {question_for(asked, draft)}".strip()],
                    "trace": [{"node": "apply_updates", "applied": applied, "copied": False}]}
        draft[asked] = copied.value
        unskip(draft, asked)
        applied.append(asked)
    # Business-rule rejections of other stated values are explained, not silently dropped.
    reply: list[str] = [o["message"] for o in state["outcomes"]
                        if not o["accepted"] and o.get("message") and o["field"] != asked
                        and o["field"] not in form_taken]
    reply += [reason for reason in form_reasons if reason not in reply]  # why a form line was refused
    evidence = set(interpretation["candidates"]) | set(interpretation["model_candidates"])
    raw_answer_allowed = (
        asked is not None
        and not asked_taken  # the form's address line was a postal code, looked up
        and confirmed is None  # the message answered the confirmation, not the step's question
        and not confirm_parts
        and action != "decline"
        and asked not in applied
        and asked not in corrections
        and intent not in _NO_RAW_ANSWER
        and not (intent == "correction" and corrections)
        and not interpretation["needs_clarification"]
        and asked not in (interpretation.get("clarifications") or {})
        and asked not in (interpretation.get("negated") or {})
        # the model read this field and it could not be verified: the whole message is not the answer
        and asked not in (interpretation.get("rejected_fields") or [])
        and not (asked == "customer_name" and len(evidence - {"customer_name"}) >= 2)
    )
    if raw_answer_allowed:
        result = parse_answer(asked, state["message"], draft)
        if result.valid:
            if result.skipped:
                draft[asked] = None
                skipped = list(draft.get("skipped_fields") or [])
                if asked not in skipped:
                    skipped.append(asked)
                draft["skipped_fields"] = skipped
                if result.unknown:  # "not sure yet" is kept distinct from a plain Skip
                    draft["unknown_fields"] = list(dict.fromkeys([*(draft.get("unknown_fields") or []), asked]))
            elif check := _to_check(asked, result.value):
                confirm_parts.append(_ask_back(draft, check))
            else:
                draft[asked] = result.value
                unskip(draft, asked)
            if not confirm_parts:  # a value waiting for "yes" is not applied yet
                applied.append(asked)
        elif not applied:
            rejected = True
            attempts = dict(draft.get(ATTEMPTS) or {})
            attempts[asked] = attempts.get(asked, 0) + 1
            draft[ATTEMPTS] = attempts
            # the model read a value for this question that a business rule rejected ("eating at 8 pm" ->
            # 20:00, after 19:30): that reason, not "didn't catch that" from reading the raw words
            rule = next((o["message"] for o in state["outcomes"]
                         if o["field"] == asked and not o["accepted"] and o.get("message")), None)
            reply.append(replies.retry(asked, rule or result.message, question_for(asked, draft), attempts[asked]))
        elif result.message and result.message not in reply:
            # Other details were saved: say which. A specific reason for this field helps;
            # a generic one does not, because its question is asked again anyway.
            reply.append(replies.acknowledge(applied, draft) if replies.is_generic_problem(result.message)
                         else result.message)
    not_an_answer = (replies.NOT_A_NAME_REASONS.get(interpretation.get("name_kind"))
                     if asked in {"customer_name", "billing_attention"}
                     else replies.NOT_AN_OCCASION if asked == "occasion"
                     and interpretation.get("occasion_kind") == "not_an_occasion" else None)
    if not_an_answer and not applied and not confirm_parts and not rejected and confirmed is None:
        # the model judged the words given as the name (a role…) or the occasion ("hi", "40
        # people") not an answer: say so, ask again
        rejected = True
        attempts = dict(draft.get(ATTEMPTS) or {})
        attempts[asked] = attempts.get(asked, 0) + 1
        draft[ATTEMPTS] = attempts
        reply.append(replies.retry(asked, not_an_answer, question_for(asked, draft), attempts[asked]))
    note_occasion(draft, state["order_before"].to_legacy(), interpretation)
    for field in applied:
        (draft.get(ATTEMPTS) or {}).pop(field, None)
    if confirm_parts and not applied:
        rejected = True  # nothing else to do this turn: show the confirmation question
    return {
        "order": OrderDraft.from_legacy(draft),
        "applied_fields": applied,
        "corrections": corrections,
        **({"outcomes": [*state["outcomes"], *edits]} if edits else {}),
        "validation_rejected": rejected,
        "reply_parts": reply + confirm_parts,
        "trace": [{"node": "apply_updates", "applied": applied,
                   "corrections": corrections, "rejected": rejected}],
    }
