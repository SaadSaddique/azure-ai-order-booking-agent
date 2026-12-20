"""Run every candidate through the existing Python validators (deterministic)."""

from __future__ import annotations

from ...domain.policies import field_is_open, validate_candidate
from ...domain.validators import value_problem
from ..state import GraphDeps, GraphState

_DATE_TIME = {"event_date", "eating_time", "delivery_date", "delivery_time_from"}


def validate_candidates(state: GraphState, deps: GraphDeps) -> dict:
    interpretation = state["interpretation"]
    blocked = (
        {state["order"].stage} & _DATE_TIME if interpretation["needs_clarification"] else set()
    )
    outcomes: list[dict] = []
    seen: set[str] = set()
    for source, candidates in (
        ("deterministic", interpretation["candidates"]),
        ("model", interpretation["model_candidates"]),
    ):
        for field, raw in candidates.items():
            if field in seen or field in blocked:
                continue
            accepted, value = validate_candidate(field, raw)
            if accepted:
                seen.add(field)
            outcomes.append({"field": field, "source": source, "accepted": accepted, "value": value})
    # calendar and cross-field rules, judged with the values that will really
    # apply: stored values, plus new values for open fields or explicit corrections.
    # (fix: an extractor guess for an already-filled field, e.g. "22:00" read as
    # eating time, must not hide a conflict with the stored eating time.)
    stored = state["order"].to_legacy()
    corrections = set(interpretation.get("correction_fields") or []) | (
        {o["field"] for o in outcomes} if interpretation.get("intent") == "correction" else set())
    combined = {**stored, **{o["field"]: o["value"] for o in outcomes if o["accepted"]
                             and (field_is_open(stored, o["field"]) or o["field"] in corrections)}}
    for outcome in outcomes:
        if outcome["accepted"]:
            problem = value_problem(outcome["field"], outcome["value"], combined)
            if problem:
                outcome.update(accepted=False, message=problem)
    return {
        "outcomes": outcomes,
        "trace": [{"node": "validate_candidates",
                   "accepted": [o["field"] for o in outcomes if o["accepted"]],
                   "rejected": [o["field"] for o in outcomes if not o["accepted"]]}],
    }
