"""Screen the model proposal (the rule-based fallback fills in only when the model proposed no field).

Schema validity is enforced by structured parsing in the adapter; this node
applies evidence, consistency, negation and context-reference checks
(``domain.understanding.screen_proposal``) and maps the model intent onto the
internal intents. Confirmation is never taken from the model.
"""

from __future__ import annotations

from ...contracts.understanding import NAME_FIELDS, NAME_KINDS_SAVED
from ...domain.catalogue import declines_order_type
from ...domain.policies import is_confirmation, is_question
from ...domain.understanding import TEXT_FIELDS, UnderstandingProposal, screen_proposal
from ..state import GraphDeps, GraphState

_INTENT_MAP = {
    "provide_information": "provide_info",
    "ask_question": "question",
    "select_catalogue": "provide_info",
    "correct_order": "correction",
    "confirm_order": "provide_info",  # only the exact phrase confirms
    "smalltalk": "smalltalk",
    "out_of_scope": "out_of_scope",
    "unclear": "unclear",
}


def validate_proposal(state: GraphState, deps: GraphDeps) -> dict:
    raw = state.get("proposal")
    if raw is None:
        return {"proposal_validation": {"used": False, "status": state.get("proposal_status")},
                "trace": [{"node": "validate_proposal_schema", "used": False,
                           "status": state.get("proposal_status")}]}
    message = state["message"]
    interpretation = dict(state["interpretation"])
    proposal = UnderstandingProposal.model_validate(raw)
    screened = screen_proposal(proposal, message, state["order"].to_legacy())

    if state["order"].stage == "order_type":
        if proposal.action == "decline" or is_question(message) or declines_order_type(message):
            screened.candidates.pop("order_type", None)  # a question or refusal never selects the order type
        elif proposal.action in {"affirm", "answer"}:
            screened.candidates.setdefault("order_type", "MENU")  # "yes" to the only order type
    not_a_name = proposal.name_kind is not None and proposal.name_kind not in NAME_KINDS_SAVED
    if not_a_name:  # the model judged the words given as the name not a name
        for name in NAME_FIELDS:  # the customer name or the bill's attention
            if screened.candidates.pop(name, None) is not None or state["order"].stage == name:
                screened.rejected.append((name, f"name_kind_{proposal.name_kind}"))
    no_occasion = proposal.occasion_kind == "not_an_occasion"
    if no_occasion:  # the words given as the occasion are not one
        screened.candidates.pop("occasion", None)
        screened.rejected.append(("occasion", "not_an_occasion"))
    mentioned = (set(screened.candidates) | set(screened.negated) | set(screened.clarifications)
                 | {name for name, _ in screened.rejected})
    merged = dict(screened.candidates)
    if not mentioned:
        # The model addressed no field at all: the rule-based fallback may fill in. When it did
        # extract fields, it is trusted for the others too (the extractor read
        # "26 december" as 26 guests while the model had only proposed the date).
        merged.update(interpretation["candidates"])
    if not_a_name:  # nor the rule-based reader's "my name is sales manager"
        for name in NAME_FIELDS:
            merged.pop(name, None)
    if no_occasion:
        merged.pop("occasion", None)

    intent = _INTENT_MAP[proposal.intent]
    if is_confirmation(message):
        intent = "confirm"
    elif state["order"].stage == "order_type" and proposal.action == "decline" and not merged:
        intent = "question"  # answered politely by answer_question; nothing is selected
    elif is_question(message) and not merged and intent not in {"smalltalk", "out_of_scope"}:
        intent = "question"
    elif intent == "question" and merged:
        intent = "provide_info"  # values were stated; any question is answered after intake resumes
    # A deterministic correction ("change the number of guests to 30") stays a
    # correction for the fields the model did not address (found in
    # closure: a neutral model intent used to turn it into a plain answer).
    deterministic_corrections = (
        {name for name in merged if name not in screened.candidates}
        if interpretation.get("deterministic_intent") == "correction" else set()
    )
    if screened.corrections or deterministic_corrections:
        intent = "correction"
    interpretation.update(
        intent=intent,
        candidates=merged,
        model_candidates={},
        correction_fields=sorted(screened.corrections | deterministic_corrections),
        negated=dict(screened.negated),
        clarifications=dict(screened.clarifications),
        # text fields the model read but that could not be verified (the raw message is not their answer)
        rejected_fields=sorted({name for name, _ in screened.rejected if name in TEXT_FIELDS}),
        references=[r.model_dump() for r in screened.references],
        needs_clarification=screened.needs_clarification and not merged,
        question_topic=screened.question_topic,
        action=screened.action,
        edit_field=screened.edit_field,
        unavailable_items=list(screened.unavailable_items),
        customer_request=proposal.customer_request,  #; acted on in customer_request.py
        order_number=proposal.order_number,
        name_kind=proposal.name_kind,
        occasion_kind=proposal.occasion_kind,
        meal=proposal.meal,
    )
    summary = {
        "used": True,
        "status": "ok",
        "model_intent": proposal.intent,
        "action": proposal.action,
        "intent": intent,
        "accepted": sorted(screened.candidates),
        "rejected": [f"{name}:{reason}" for name, reason in screened.rejected],
        "negated": sorted(screened.negated),
        "clarifications": sorted(screened.clarifications),
        "references": len(screened.references),
        "customer_request": proposal.customer_request,
        "name_kind": proposal.name_kind,
        "occasion_kind": proposal.occasion_kind,
        "meal": proposal.meal,
    }
    return {
        "interpretation": interpretation,
        "proposal_validation": summary,
        "trace": [{"node": "validate_proposal_schema", **{k: v for k, v in summary.items() if k != "status"}}],
    }
