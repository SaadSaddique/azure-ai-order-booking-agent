"""Classify the message and collect candidates (model-assisted, proposal only).

Deterministic (always): confirmation phrase, question/correction/greeting
signals, regex candidates screened for negation / date-as-count /
self-description. These are the fallback when the model is unavailable.

Model-assisted (at most one logical call per eligible turn): a structured
``UnderstandingProposal`` from the configured ``UnderstandingModel``. Without a
configured model only the deterministic fallback above runs.
"""

from __future__ import annotations

import re

from menu_agent.domain.context_extractor import extract_context

from ...domain.catalogue import declines_order_type
from ...domain.context import ContextProjection
from ...domain.corrections import review_correction_candidates
from ...domain.field_specs import CATALOGUE_STAGES, REVIEW_STAGE
from ...domain.policies import (
    is_confirmation,
    is_correction,
    is_greeting,
    is_intake_stage,
    is_question,
    screen_candidates,
)
from ..state import GraphDeps, GraphState

_AFFIRMATIVE = re.compile(r"^\s*(?:yes|yeah|yep|ok(?:ay)?|sure|go\s+ahead|continue|proceed|let'?s\s+(?:go|continue))"
                         r"(?:\s+please)?[\s.!]*$", re.IGNORECASE)


def _deterministic_intent(stage: str, message: str, has_values: bool) -> str:
    if is_confirmation(message):
        return "confirm"
    if is_intake_stage(stage) and stage == "order_type" and not has_values:
        return "question" if is_question(message) else "greeting"
    if is_correction(message) and (is_intake_stage(stage) or has_values):
        return "correction"
    if is_question(message) and not has_values:
        return "question"
    if is_greeting(message) and not has_values:
        return "greeting"
    return "provide_info"


def _cso_edit(edit: dict) -> dict:
    """a CSO's edit is the turn's one candidate, as a correction; no model is called."""
    field, value = str(edit["field"]), edit["value"]
    return {
        "proposal": None, "proposal_status": "not_called", "model_attempts": 0, "model_latency_ms": 0.0,
        "model_tokens": {}, "prompt_version": None, "model_contract": {"corrections": 0, "problems": []},
        "model_calls": 0,
        "interpretation": {
            "intent": "correction", "deterministic_intent": "correction", "candidates": {field: value},
            "model_candidates": {}, "dropped_candidates": [], "needs_clarification": False, "opening_intent": None,
            "correction_fields": [field], "negated": {}, "clarifications": {}, "references": [], "action": "none",
            "edit_field": None, "unavailable_items": [],
        },
        "trace": [{"node": "understand_message", "intent": "correction", "fields": [field], "dropped": [],
                   "model_status": "not_called", "cso_edit": True}],
    }


def understand_message(state: GraphState, deps: GraphDeps) -> dict:
    if state.get("cso_edit"):
        return _cso_edit(state["cso_edit"])
    message = state["message"]
    order = state["order"]
    stage = order.stage
    candidates: dict[str, str] = {}
    dropped: list[str] = []
    model_candidates: dict[str, object] = {}
    needs_clarification = False
    opening_intent = None
    if is_intake_stage(stage) and not is_confirmation(message):
        candidates, dropped = screen_candidates(extract_context(message), message)
        if is_correction(message):
            for field, value in review_correction_candidates(message).items():
                candidates.setdefault(field, value)
    elif (stage in CATALOGUE_STAGES or stage == REVIEW_STAGE) and is_correction(message):
        # earlier details can be corrected from the catalogue and review steps.
        raw = review_correction_candidates(message)
        extracted = extract_context(message)
        # The legacy review parser covers 5 fields; also lets customers correct
        # these high-precision extractor fields (negation is screened below). Other
        # fields are re-asked by name ("change the delivery address").
        for field in ("delivery_type", "customer_email", "contact_type"):
            if extracted.get(field):
                raw.setdefault(field, extracted[field])
        candidates, dropped = screen_candidates(raw, message)

    update: dict = {"proposal": None, "proposal_status": "not_called", "model_attempts": 0,
                    "model_latency_ms": 0.0, "model_tokens": {}, "prompt_version": None,
                    "model_contract": {"corrections": 0, "problems": []}}
    if state.get("model_eligible"):
        result = deps.understanding.understand(message, ContextProjection(**state["context"]))
        update.update(
            proposal=result.proposal.model_dump() if result.proposal else None,
            proposal_status=result.status,
            model_attempts=result.attempts,
            model_latency_ms=round(result.latency_ms, 2),
            model_tokens={"input": result.input_tokens, "output": result.output_tokens,
                          "reasoning": result.reasoning_tokens},
            prompt_version=result.prompt_version,
            # the answer contract: correction messages sent, and rule problems found
            model_contract={"corrections": result.corrections, "problems": list(result.problems)},
        )
        model_calls = 1 + result.corrections
    else:
        model_calls = 0

    if stage == "order_type" and (is_question(message) or declines_order_type(message)):
        # "you forced me to use menu catering?" / "I don't need menu catering" (latest-run #2-#3)
        candidates.pop("order_type", None)
        model_candidates.pop("order_type", None)
    elif stage == "order_type" and (candidates or model_candidates or _AFFIRMATIVE.match(message)):
        # Menu catering is the only order type: continuing with other details (or "yes")
        # without declining means a menu catering order (provisional).
        candidates.setdefault("order_type", "MENU")
    intent = _deterministic_intent(stage, message, bool(candidates or model_candidates))
    if stage == "order_type" and declines_order_type(message) and not candidates:
        intent = "question"
    update.update(
        interpretation={
            "intent": intent,
            "deterministic_intent": intent,
            "candidates": candidates,
            "model_candidates": model_candidates,
            "dropped_candidates": dropped,
            "needs_clarification": needs_clarification,
            "opening_intent": opening_intent,
            "correction_fields": [],
            "negated": {},
            "clarifications": {},
            "references": [],
            "action": "none",          # set by the model (validate_proposal) when available
            "edit_field": None,
            "unavailable_items": [],
        },
        model_calls=model_calls,
        trace=[{"node": "understand_message", "intent": intent,
                "fields": sorted({*candidates, *model_candidates}), "dropped": dropped,
                "model_status": update["proposal_status"]}],
    )
    return update
