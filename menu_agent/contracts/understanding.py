"""Answer contract of the understanding call: the schema and its rule checks (moved here).

``UnderstandingProposal`` is sent to the API as a strict JSON schema; ``check`` and ``repair`` enforce the
rules of ``prompts/understanding.py`` that a schema cannot express. ``domain/understanding.py`` re-exports the
models and still runs ``screen_proposal`` (evidence and value screening) on the repaired answer.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from pydantic import Field

from .base import Fix, Problem, StrictModel

ProposalField = Literal[
    "order_type", "contact_type", "customer_name", "customer_email",
    "billing_attention", "billing_phone", "billing_address", "billing_postal_code",
    "occasion", "event_date", "packs_count", "eating_time", "budget_per_pax",
    "delivery_date", "delivery_time_from", "delivery_type",
    "delivery_address", "delivery_postal_code", "delivery_attention",
    "delivery_phone", "lift_available", "special_instruction",
]  # parking and food setup are not asked
Intent = Literal[
    "provide_information", "ask_question", "select_catalogue", "correct_order",
    "confirm_order", "smalltalk", "out_of_scope", "unclear",
]
# what the customer wants about their orders (the model reads it; Python decides what happens, in
# conversation/nodes/customer_request.py). no customer IDs or chat sign-in any more.
CustomerRequest = Literal["start_new_order", "continue_unfinished", "list_my_orders", "order_details"]
# what the message gives as the order's name. Only "person" and "company" are saved as
# customer_name; Python still checks the name's form (domain/validation/customer_information.CustomerName).
NameKind = Literal["person", "company", "role", "greeting", "question", "other"]
NAME_KINDS_SAVED = frozenset({"person", "company"})
NAME_FIELDS = ("customer_name", "billing_attention")  # the bill's attention is a name too
# the ONE main occasion of the order ("other": an occasion with no kind of ours, or only a
# meal; "not_an_occasion": the words are not one, so occasion is not saved), and a meal named in the message.
# five kinds; high tea is a meal
OccasionKindName = Literal["celebration", "wedding", "corporate", "festive", "memorial", "other", "not_an_occasion"]
Meal = Literal["breakfast", "lunch", "tea", "dinner"]
MAX_CANDIDATES = 12
MAX_REFERENCES = 8
MAX_EVIDENCE = 200


class FieldCandidate(StrictModel):
    field: ProposalField
    value: str = Field(max_length=300)
    evidence: str = Field(max_length=MAX_EVIDENCE)
    source: Literal["message", "context"]
    context_field: ProposalField | None
    operation: Literal["set", "correct"]
    negated: bool


# (contract v2, LLM-first): the model names the conversational action
# for every message; Python validates it against state and approved records.
Action = Literal[
    "none",                # nothing beyond the field values / intent
    "answer",              # answering the pending question
    "decline",             # customer declines what was offered ("no need", "not now")
    "affirm",              # yes to a pending confirmation or offer ("yes", "sure", "that's right")
    "deny",                # no to a pending confirmation ("no, I meant ...")
    "ask_question",
    "select",              # add/select catalogue items
    "remove",
    "replace",             # swap one selected item for another (references: remove + replace_with)
    "reject_suggestion",
    "more_suggestions",
    "accept_suggestions",
    "preview",
    "finish",              # done choosing dishes
    "add_all",             # explicitly add every dish
    "change_group",
    "change_menu",
    "edit_dishes",
    "edit_field",          # change an earlier detail (edit_field names it)
    "status",              # frustration / "where are we?"
    "out_of_scope",
    "confirm_order",       # never confirms: only the exact phrase does
]


class CatalogueReference(StrictModel):
    kind: Literal["menu_group", "menu", "dish", "addon"]  # "addon": an item from <addon_options>
    label: str = Field(max_length=300)
    action: Literal["select", "remove", "ask", "replace_with"]
    evidence: str = Field(max_length=MAX_EVIDENCE)
    quantity: int | None = None  # add-ons only: how many items the customer stated; null when none


class CustomerQuestion(StrictModel):
    topic: Literal["menu", "dish", "dietary", "pricing", "logistics", "order_status", "other"]
    evidence: str = Field(max_length=MAX_EVIDENCE)


class UnderstandingProposal(StrictModel):
    """Untrusted, schema-validated interpretation of one customer message."""

    intent: Intent
    fields: list[FieldCandidate]
    question: CustomerQuestion | None
    catalogue_references: list[CatalogueReference]
    needs_clarification: bool
    clarification_reason: Literal[
        "ambiguous_value", "multiple_values", "missing_year", "relative_date",
        "unclear_reference", "contradiction", "other",
    ] | None
    uncertainty: Literal["low", "medium", "high"]
    action: Action
    edit_field: ProposalField | None
    unavailable_items: list[str] = Field(max_length=5)  # items asked for that are NOT in the options
    customer_request: CustomerRequest | None
    order_number: int | None  # which order in customer.orders_shown (1 = first)
    name_kind: NameKind | None  # set when the name is asked or customer_name is proposed; else null
    occasion_kind: OccasionKindName | None  # set when the occasion is asked or proposed; else null
    meal: Meal | None  # a meal named anywhere in the message; else null


# --------------------------------------------------------------------------
# Rule checks (prompts/understanding.py, "Non-negotiable rules" and the tables)
# --------------------------------------------------------------------------
# Only rules that Python cannot already handle well are checked here. Left to Python on purpose:
# "select" with no reference (the catalogue code matches the customer's words itself), a Sales Manager saying
# so again (the request handler answers "already set up"), and evidence screening of fields other than the
# pending one (``screen_proposal`` drops them).

class UnderstandingContext(TypedDict):
    message: str                 # the customer's message
    context: Mapping[str, Any]   # ContextProjection.model_dump: what the model was shown


_ORDER_REQUESTS = {"order_details", "continue_unfinished"}


def _checked_reference(reference: CatalogueReference, context: Mapping[str, Any]) -> bool:
    """Only dishes being added at the dish step, and add-ons being added anywhere, are checked against the
    lists: there the lists are complete. Groups and menus named at other steps are resolved by the catalogue
    code, which knows more than the lists."""
    if reference.kind == "addon":
        return reference.action == "select" and bool(context.get("addon_options"))
    return context.get("stage") == "dish" and reference.kind == "dish" and reference.action in {"select", "replace_with"}


def _listed(context: Mapping[str, Any], kind: str = "dish") -> dict[str, str]:
    if kind == "addon":
        labels = [*context.get("addon_options", []),
                  *(str(item.get("label")) for item in context.get("selected_addons", []) if isinstance(item, Mapping))]
    else:
        labels = [*context.get("catalogue_options", []), *context.get("selected_dishes", []),
                  *context.get("suggested_dishes", [])]
    return {str(label).strip().lower(): str(label) for label in labels}


def _bad_quantity(reference: CatalogueReference) -> bool:
    """A quantity on anything but an add-on being added, or outside 1-999 (Python then uses the minimum)."""
    if reference.quantity is None:
        return False
    return reference.kind != "addon" or reference.action != "select" or not 1 <= reference.quantity <= 999


def check(answer: UnderstandingProposal, call: UnderstandingContext) -> list[Problem]:
    from ..domain.understanding import (
        _evidence_ok,  # the same evidence rule screen_proposal uses
    )

    context, message = call["context"], call["message"]
    known = context.get("validated_fields") or {}
    customer = context.get("customer") or {}
    problems: list[Problem] = []
    for index, item in enumerate(answer.fields):
        where = f"fields[{index}]"
        if (item.source == "message" and item.field == context.get("pending_field")
                and not _evidence_ok(item.evidence, message)):
            problems.append(Problem(f"{where}.evidence", "evidence_not_in_message",
                                    f'"{item.evidence}" is not in <customer_message_json>. Copy the exact words from '
                                    "the message, or leave this field out.", Fix.RETRY))
        if item.operation == "correct" and item.field not in known:
            problems.append(Problem(f"{where}.operation", "correct_unknown_field",
                                    f'"correct" is only for a field already in <validated_fields>; '
                                    f'{item.field} is not.', Fix.REPAIR))
    if answer.action == "edit_field" and answer.edit_field is None:
        problems.append(Problem("edit_field", "missing_edit_field",
                                'action is "edit_field", but edit_field is null. Name the field being changed.',
                                Fix.RETRY))
    if answer.edit_field is not None and answer.action != "edit_field":
        problems.append(Problem("edit_field", "edit_field_without_action",
                                'edit_field is set, but action is not "edit_field".', Fix.REPAIR))
    if answer.clarification_reason is not None and not answer.needs_clarification:
        problems.append(Problem("clarification_reason", "reason_without_clarification",
                                "clarification_reason is set, but needs_clarification is false.", Fix.REPAIR))
    if answer.action == "replace" and answer.catalogue_references:
        kinds = {reference.action for reference in answer.catalogue_references}
        # the new item may be unavailable: then it is in unavailable_items, not a reference (that is correct)
        if "remove" not in kinds or ("replace_with" not in kinds and not answer.unavailable_items):
            problems.append(Problem("catalogue_references", "replace_incomplete",
                                    'action "replace" needs one reference "remove" (the old item) and one '
                                    '"replace_with" (the new item).', Fix.RETRY))
    for index, reference in enumerate(answer.catalogue_references):
        listed = _listed(context, reference.kind)
        if listed and _checked_reference(reference, context) and reference.label.strip().lower() not in listed:
            problems.append(Problem(f"catalogue_references[{index}].label", "not_listed",
                                    f'"{reference.label}" is not listed; it belongs in unavailable_items.', Fix.REPAIR))
        if _bad_quantity(reference):
            problems.append(Problem(f"catalogue_references[{index}].quantity", "quantity_not_usable",
                                    "quantity is only for an add-on being added (kind \"addon\", action \"select\"), "
                                    "a whole number from 1 to 999.", Fix.REPAIR))
    names = [item for item in answer.fields if item.field in NAME_FIELDS and not item.negated]
    if names and answer.name_kind not in NAME_KINDS_SAVED:
        problems.append(Problem("name_kind", "name_without_name_kind",
                                f'{names[0].field} is proposed, but name_kind is not "person" or "company". Leave '
                                "it out when the words are not a name.", Fix.REPAIR))
    if answer.occasion_kind == "not_an_occasion" and any(
            item.field == "occasion" and not item.negated for item in answer.fields):
        problems.append(Problem("occasion_kind", "occasion_not_an_occasion",
                                'occasion is proposed, but occasion_kind is "not_an_occasion". Leave occasion out '
                                "when the words are not an occasion.", Fix.REPAIR))
    shown = len(customer.get("orders_shown") or [])
    if answer.order_number is not None and (answer.customer_request not in _ORDER_REQUESTS
                                            or not 1 <= answer.order_number <= shown):
        problems.append(Problem("order_number", "order_number_not_usable",
                                "order_number is only for order_details or continue_unfinished, within orders_shown.",
                                Fix.REPAIR))
    return problems


def repair(answer: UnderstandingProposal, problems: list[Problem], call: UnderstandingContext) -> UnderstandingProposal:
    codes = {problem.code for problem in problems}
    known = call["context"].get("validated_fields") or {}
    update: dict[str, Any] = {}
    if "correct_unknown_field" in codes:
        update["fields"] = [item.model_copy(update={"operation": "set"})
                            if item.operation == "correct" and item.field not in known else item
                            for item in answer.fields]
    if "edit_field_without_action" in codes:
        update["edit_field"] = None
    if "reason_without_clarification" in codes:
        update["clarification_reason"] = None
    references = answer.catalogue_references
    if "quantity_not_usable" in codes:
        references = [ref.model_copy(update={"quantity": None}) if _bad_quantity(ref) else ref for ref in references]
        update["catalogue_references"] = references
    if "not_listed" in codes:
        wrong = [ref for ref in references if _checked_reference(ref, call["context"])
                 and ref.label.strip().lower() not in _listed(call["context"], ref.kind)]
        keep = [ref for ref in references if ref not in wrong]
        moved = [ref.label for ref in wrong]
        update["catalogue_references"] = keep
        update["unavailable_items"] = list(dict.fromkeys([*answer.unavailable_items, *moved]))[:5]
    if "name_without_name_kind" in codes:  # not judged a name: the name is not proposed
        update["fields"] = [item for item in update.get("fields", answer.fields) if item.field not in NAME_FIELDS]
    if "occasion_not_an_occasion" in codes:
        update["fields"] = [item for item in update.get("fields", answer.fields) if item.field != "occasion"]
    if "order_number_not_usable" in codes:
        update["order_number"] = None
    return answer.model_copy(update=update) if update else answer
