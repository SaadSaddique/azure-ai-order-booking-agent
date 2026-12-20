"""Catalogue selection through the existing authority (deterministic).

``services.catalogue_step`` validates every selection against ``MenuService``/Fabric.
Questions never reach this node (router sends them to ``answer_question``).
"""

from __future__ import annotations

from menu_agent.integrations.fabric.connection import (
    FabricConnectionError,
    safe_error_category,
)
from menu_agent.services.submission import order_revision

from ...domain.state import OrderDraft
from ..state import GraphDeps, GraphState, actor_from_state

CATALOGUE_UNAVAILABLE = (
    "I couldn't access the current approved menu catalogue right now. "
    "Your draft is unchanged. Please try again."
)


def catalogue_failure(state: GraphState, deps: GraphDeps, error: FabricConnectionError) -> dict:
    category = safe_error_category(error)
    return {
        "order": state["order_before"].model_copy(deep=True),
        "reply_parts": [CATALOGUE_UNAVAILABLE],
        "catalogue_error": category,
        "confirmation_diagnostic": {
            "operation": "catalogue_interaction",
            "phase": "catalogue_query",
            "result": "failed",
            "error_category": category,
        },
        "trace": [{"node": "catalogue_failure", "error_category": category}],
    }


_STAGE_KIND = {"menu_group": "menu_group", "menu": "menu", "dish": "dish", "addon": "dish"}


def _approved_records(deps: GraphDeps, draft: dict, actor) -> list[dict]:
    stage = draft.get("stage")
    if stage == "menu_group":
        return deps.catalogue.menu_groups(actor)
    if stage == "menu":
        return deps.catalogue.menus(draft.get("menu_group"), actor)
    return deps.catalogue.dishes(draft.get("menu"), draft.get("menu_group"), actor,
                                 validated_menu=draft.get("menu_record"))


def resolve_references(state: GraphState, deps: GraphDeps, draft: dict, actor) -> str | None:
    """Turn model catalogue references into a canonical selection command.

    Every referenced label must match an approved record for the current stage
    exactly (label or code). Otherwise ``None``: the raw customer message goes
    to the authoritative handler, which rejects anything unknown.
    """
    kind = _STAGE_KIND.get(draft.get("stage"))
    references = [
        r for r in (state["interpretation"].get("references") or [])
        if r["kind"] == kind and r["action"] in {"select", "remove"}
    ]
    if not references:
        return None
    records = _approved_records(deps, draft, actor)
    normalize = deps.catalogue.normalize
    labels = []
    for reference in references:
        wanted = normalize(reference["label"])
        match = [r for r in records
                 if wanted in {normalize(r.get("reference_label") or ""), normalize(r.get("reference_code") or "")}]
        if len(match) != 1:
            return None
        labels.append(str(match[0].get("reference_label") or match[0].get("reference_code")))
    actions = {r["action"] for r in references}
    if len(actions) != 1:
        return None
    joined = ", ".join(labels)
    return f"Remove {joined}" if actions == {"remove"} else joined


def catalogue_selection(state: GraphState, deps: GraphDeps) -> dict:
    actor = actor_from_state(state)
    draft = state["order"].to_legacy()
    context: dict = {}
    try:
        command = resolve_references(state, deps, draft, actor) or state["message"]
        text = deps.catalogue.handle_stage(draft, command, actor, context)
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    update = {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": [text],
        "trace": [{"node": "catalogue_selection", "stage": draft.get("stage")}],
    }
    if draft.get("stage") == "complete":
        update["review_version"] = order_revision(draft)
    return update
