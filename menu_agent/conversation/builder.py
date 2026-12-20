"""Build the per-turn conversation graph.

There is no LangGraph checkpointer: the existing draft store remains the only
state authority, and every turn runs the graph once over the loaded draft.
"""

from __future__ import annotations

from functools import partial
from itertools import pairwise

from langgraph.graph import END, START, StateGraph

from .nodes.addons import update_addons
from .nodes.answer_question import answer_question
from .nodes.apply_updates import apply_updates
from .nodes.build_context import build_context
from .nodes.catalogue import (
    answer_catalogue_question,
    catalogue_legacy_step,
    catalogue_router,
    change_catalogue_selection,
    clarify_catalogue,
    edit_previous_information,
    preview_order,
    recommend_catalogue,
    resolve_catalogue_request,
    revalidate_catalogue,
    select_menu,
    select_menu_group,
    update_dishes,
)
from .nodes.catalogue_selection import catalogue_selection
from .nodes.collect_missing import collect_missing
from .nodes.confirmation import confirmation_guard
from .nodes.customer_request import customer_request
from .nodes.edit_order import edit_order
from .nodes.explore import explore
from .nodes.guest_minimum import guest_minimum_answer
from .nodes.identify_customer import customer_router, identify_customer
from .nodes.invalidate_dependents import invalidate_dependents
from .nodes.load_session import load_session
from .nodes.persistence import persist_turn
from .nodes.price_breakdown import price_breakdown
from .nodes.respond import respond
from .nodes.review_order import review_order
from .nodes.understand_message import understand_message
from .nodes.validate_candidates import validate_candidates
from .nodes.validate_proposal import validate_proposal
from .routes import policy_router
from .state import GraphDeps, GraphState

PIPELINE = (
    ("load_session", load_session),
    ("build_context_projection", build_context),
    ("understand_message", understand_message),
    ("validate_proposal_schema", validate_proposal),
    ("validate_candidates", validate_candidates),
    ("apply_validated_updates", apply_updates),
    ("invalidate_dependents", invalidate_dependents),
)
ACTION_NODES = {
    "collect_missing": collect_missing,
    "answer_question": answer_question,
    "catalogue_selection": catalogue_selection,
    "resolve_catalogue_request": resolve_catalogue_request,
    "edit_order": edit_order,
    "review_order": review_order,
    "confirmation_guard": confirmation_guard,
    "customer_request": customer_request,  # orders requests the model read
    "update_addons": update_addons,  # the add-on step, and add-on changes from the review
    "price_breakdown": price_breakdown,  # "how much?" at any step
    "guest_minimum": guest_minimum_answer,  # keep the minimum, or menus for the guests
}
# catalogue sub-flow, entered from ``resolve_catalogue_request``.
CATALOGUE_NODES = {
    "select_menu_group": select_menu_group,
    "select_menu": select_menu,
    "update_dishes": update_dishes,
    "change_catalogue_selection": change_catalogue_selection,
    "edit_previous_information": edit_previous_information,
    "answer_catalogue_question": answer_catalogue_question,
    "clarify_catalogue": clarify_catalogue,
    "catalogue_legacy_step": catalogue_legacy_step,
    "recommend_catalogue": recommend_catalogue,
    "preview_order": preview_order,
}
# Nodes whose result may reach the review stage: the selection is revalidated
# and the review rebuilt from current state before the reply.
REVALIDATED = ("collect_missing", "edit_order", "select_menu_group", "select_menu",
               "update_dishes", "change_catalogue_selection", "customer_request", "update_addons", "guest_minimum")
TAIL = (("revalidate_catalogue", revalidate_catalogue), ("persist_turn", persist_turn), ("respond", respond))


def build_graph(deps: GraphDeps):
    graph = StateGraph(GraphState)
    for name, node in (*PIPELINE, *ACTION_NODES.items(), *CATALOGUE_NODES.items(), *TAIL):
        graph.add_node(name, partial(node, deps=deps))
    graph.add_node("identify_customer", partial(identify_customer, deps=deps))
    graph.add_node("explore", partial(explore, deps=deps))  # WhatsApp "Explore menus"

    graph.add_edge(START, PIPELINE[0][0])
    graph.add_edge(PIPELINE[0][0], "identify_customer")
    graph.add_conditional_edges("identify_customer", customer_router,
                                {"build_context_projection": PIPELINE[1][0], "persist_turn": "persist_turn",
                                 "explore": "explore"})
    graph.add_edge("explore", "persist_turn")
    for (current, _), (following, _) in pairwise(PIPELINE[1:]):
        graph.add_edge(current, following)
    routing = {name: name for name in ACTION_NODES}
    routing["respond"] = "persist_turn"  # validation rejection: no action node
    graph.add_conditional_edges(PIPELINE[-1][0], policy_router, routing)
    catalogue_routing = {name: name for name in CATALOGUE_NODES}
    catalogue_routing.update(review_order="review_order", persist_turn="persist_turn")
    graph.add_conditional_edges("resolve_catalogue_request", catalogue_router, catalogue_routing)
    for name in (*ACTION_NODES, *CATALOGUE_NODES):
        if name == "resolve_catalogue_request":
            continue
        graph.add_edge(name, "revalidate_catalogue" if name in REVALIDATED else "persist_turn")
    graph.add_edge("revalidate_catalogue", "persist_turn")
    graph.add_edge("persist_turn", "respond")
    graph.add_edge("respond", END)
    return graph.compile()
