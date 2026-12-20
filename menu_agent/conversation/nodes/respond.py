"""Compose the customer-safe response in the legacy `/chat` shape (deterministic)."""

from __future__ import annotations

from ...domain import addons, guest_minimum
from ...domain.field_specs import LOCATION_QUESTIONS, input_control
from ...domain.validation.billing_information import NO_UNIT
from ...presentation import replies, ui_blocks
from ...presentation.replies import quick_replies
from ...presentation.response_builder import build_response
from ...presentation.voice_reply import voice_reply
from ...services.customer_session import (
    MY_ORDERS_BUTTON,
    ORDERS_SHOWN,
    PENDING_RESUME,
    by_number,
    on_whatsapp,
)
from ..state import GraphDeps, GraphState, actor_from_state
from .addons import ADDON_PENDING, whatsapp_list
from .addons import load as load_addons
from .catalogue import BUDGET_MENUS, EXPLORED_BUDGET, KEEP_MENU
from .explore import EXPLORE_BUTTON
from .identify_customer import ADDRESS_LOOKUP


def _choices(state: GraphState, deps: GraphDeps, draft: dict) -> list[str]:
    """Group/menu labels for the chips, read from the catalogue (empty if it is unavailable)."""
    try:
        actor = actor_from_state(state)
        if draft.get("stage") == "menu_group":  # the 3 groups shown, no "show more"
            groups = deps.catalogue.menu_groups(actor)
            menus = {g["reference_code"]: deps.catalogue.menus(g["reference_code"], actor) for g in groups}
            records = [card["value"] for card in ui_blocks.group_cards(draft, groups, menus)["cards"]]
            return [str(r) for r in records]
        elif draft.get("stage") == "menu" and draft.get("menu_group"):  # the menus shown, no "show more"
            records = deps.catalogue.menus(draft["menu_group"], actor)
            return [str(card["value"]) for card in ui_blocks.menu_cards(draft, records)["cards"]]
        else:
            return []
    except Exception:  # noqa: BLE001 - chips are optional; the reply already lists the choices
        return []


def _chips(state: GraphState, deps: GraphDeps, draft: dict) -> list[str]:
    if state.get("explore_view") is not None:  # the explore node's buttons
        return list(state["explore_view"].get("quick_replies") or [])
    if state.get("buttons"):  # a question with its own buttons
        return list(state["buttons"])
    looked_up = draft.get(ADDRESS_LOOKUP)
    if looked_up and draft.get("stage") == looked_up.get("field"):  # "Is the address …?", then the unit
        return ["Yes", "No"] if looked_up.get("step") == "confirm" else [NO_UNIT]
    if draft.get(EXPLORED_BUDGET):  # the explored menu is above the budget
        return [KEEP_MENU, BUDGET_MENUS]
    if draft.get(guest_minimum.PENDING) and guest_minimum.shortfall(draft):
        return guest_minimum.choices(draft)
    if (by_number(state.get("channel")) and deps is not None and deps.customers is not None
            and draft.get("stage") == "order_type"
            and not draft.get("pending_confirmation") and draft.get("order_status") != "CONFIRMED"):
        # the opening's buttons; My orders when the number has a customer
        return [replies.START_NEW_CHIP, EXPLORE_BUTTON, *([MY_ORDERS_BUTTON] if draft.get("customer_code") else [])]
    if (on_whatsapp(state.get("channel")) and draft.get("stage") == "order_type"
            and not draft.get("pending_confirmation") and draft.get("order_status") != "CONFIRMED"):
        # a known customer's opening ("Shall we start…?") offers it too
        return [*quick_replies(draft, []), EXPLORE_BUTTON]
    if draft.get(PENDING_RESUME) and draft.get(ORDERS_SHOWN):  # "continue or new?" as buttons
        return replies.resume_chips(draft[ORDERS_SHOWN])
    if draft.get("stage") == "addon" and draft.get(ADDON_PENDING):  # "how many?" is
        return []                                                     # typed; no number buttons
    if draft.get("stage") == "addon":  # No add-ons / Done, and the categories to open
        return _addon_chips(state, deps, draft)
    return quick_replies(draft, _choices(state, deps, draft))


def _addon_chips(state: GraphState, deps: GraphDeps, draft: dict) -> list[str]:
    try:
        _, found = load_addons(deps, draft, actor_from_state(state))
    except Exception:  # noqa: BLE001 - chips are optional; the reply already lists the choices
        found = []
    finish = replies.ADDONS_DONE if addons.chosen(draft) else replies.NO_ADDONS_CHIP
    shown = next((c for c in found if c.code == draft.get("addon_category")), found[0] if len(found) == 1 else None)
    more = [addons.MORE] if shown is not None and addons.page(shown, int(draft.get(addons.ADDON_PAGE) or 0))[2] else []
    return [finish, *more, *(c.name for c in found if len(found) > 1)][:10]  # "More" while items remain


def _ui(state: GraphState, deps: GraphDeps, draft: dict) -> dict | None:
    """Display block for the web chat (cards, dish picker, small forms); optional like the chips."""
    if state.get("explore_view") is not None:  # the explore node's list (or none)
        return state["explore_view"].get("ui")
    if state.get("orders_view"):  # "My orders" as a list to tap
        return state["orders_view"]
    if state.get("buttons"):  # only the question's buttons
        return None
    stage, actor = draft.get("stage"), actor_from_state(state)
    if draft.get(guest_minimum.PENDING) and guest_minimum.shortfall(draft):  # only the two buttons
        return None
    if draft.get(ADDRESS_LOOKUP) and stage == draft[ADDRESS_LOOKUP].get("field"):  # the buttons, no form
        return None
    try:
        if stage == "menu_group":
            groups = deps.catalogue.menu_groups(actor)
            menus = {g["reference_code"]: deps.catalogue.menus(g["reference_code"], actor) for g in groups}
            return ui_blocks.group_cards(draft, groups, menus)
        if stage == "menu" and draft.get("menu_group"):
            return ui_blocks.menu_cards(draft, deps.catalogue.menus(draft["menu_group"], actor))
        if stage == "dish" and draft.get("menu"):
            dishes = deps.catalogue.dishes(draft["menu"], draft.get("menu_group"), actor,
                                           validated_menu=draft.get("menu_record"))
            return ui_blocks.dish_picker(draft, dishes) if dishes else None
        if stage == "addon":
            _, found = load_addons(deps, draft, actor)
            if on_whatsapp(state.get("channel")):  # the open category as a list to tap
                return whatsapp_list(draft, found) if found else None
            return ui_blocks.addon_picker(draft, found) if found else None
        if stage == "complete" and draft.get("order_status") != "CONFIRMED":
            # the browser lays out the review text as a card; dish names come as a list
            return {"type": "review", "dishes": [replies.dish_with_tag(d) for d in draft.get("dishes") or []],
                    "addons": replies.addon_labels(draft.get("addons") or [])}
        if stage == "contact_type" and not draft.get("pending_confirmation"):
            # A buttons card for the contact-type choice; the reply text already asks the question, so the
            # card carries no body text. The chips still drive WhatsApp.
            return ui_blocks.buttons_block(
                [("Individual", "Individual"), ("Company", "Company")], title="Who is this order for?",
            )
        return ui_blocks.intake_block(draft)
    except Exception:  # noqa: BLE001 - the text reply already carries everything
        return None


def _location_wording(state: GraphState, deps: GraphDeps, draft: dict) -> bool:
    """on WhatsApp, with the lookup on, the billing and delivery address
    questions say the location can be shared from WhatsApp (no "Send location" button: WhatsApp Web can't show it,
    and the delivery question keeps its "Same as billing address" button). The web (Sales Managers) can't share a
    location, so there the question keeps the postal code and the typed address only."""
    if not (on_whatsapp(state.get("channel")) and getattr(deps, "addresses", None) is not None
            and not draft.get(ADDRESS_LOOKUP) and not draft.get("pending_confirmation")):
        return False
    return draft.get("stage") == "billing_address" or (
        draft.get("stage") == "delivery_address" and draft.get("delivery_type") == "DELIVERY")


def _with_location(reply: str) -> str:
    """the address question names all three ways (location, postal code, typed)."""
    for question, located in LOCATION_QUESTIONS.items():
        reply = reply.replace(question, located)
    return reply


def _reply_parts(state: GraphState) -> list[str]:
    return [p for p in state.get("reply_parts") or [] if p]


def respond(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    response = build_response(
        session_id=state["session_id"],
        state=state["order"].to_legacy(),
        reply_parts=_reply_parts(state),
        session_recovery=deps.sessions.recovery_status(state["session_id"]),
        fabric_persistence=state.get("fabric_persistence", "disabled"),
        fabric_persistence_error=state.get("fabric_persistence_error"),
        catalogue_error=state.get("catalogue_error"),
        order_persistence=state.get("order_persistence", "not_requested"),
        confirmation_diagnostic=state.get("confirmation_diagnostic"),
        quick_replies=_chips(state, deps, draft),
        ui=_ui(state, deps, draft),
    )
    # what a web voice call says instead of the reply (presentation only)
    response["voice_reply"] = voice_reply(response["reply"], draft, response.get("ui"),
                                          state.get("order_persistence"))
    if _location_wording(state, deps, draft):  # the question says how to share a location
        response["reply"] = _with_location(response["reply"])
    if state.get("new_conversation") is not None:  # the channel opens a fresh conversation
        response["new_conversation"] = dict(state["new_conversation"])
        # the reply asks the new order's first question, so its buttons are the new order's, not the old
        # order's step (they showed "show more" / "show preview" from the menu step)
        fresh: dict = {"stage": "order_type"}  # "Shall we start a menu catering order?": Yes / No, thanks
        response.update(quick_replies=quick_replies(fresh, []), input_control=input_control("order_type", fresh),
                        ui=ui_blocks.intake_block(fresh))
    return {"response": response, "trace": [{"node": "respond"}]}
