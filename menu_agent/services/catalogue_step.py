"""Authoritative catalogue step: menu group → menu → dishes.

Every selection is checked against ``MenuService`` (public, active, correct parent) before it
is stored in the order state. Used by the graph for the add-on request at the dish stage and the
default question of each catalogue stage. (The old Chroma recommendations were removed on.)
Channel independent: it returns plain text and mutates only the given state.
(Moved from ``ChatService`` on.)
"""

from __future__ import annotations

from typing import Any

from menu_agent.domain.access import ActorContext
from menu_agent.domain.validation.menu_order_items import validate_catalogue_record
from menu_agent.services.menu_service import MenuService

from ..domain import catalogue_matching as match
from ..domain.catalogue import identity
from ..domain.dependencies import clear_group_selection, clear_menu_selection
from ..domain.field_specs import FIELD_BY_NAME
from ..domain.readiness import missing_for_confirmation
from ..presentation import replies

ADDONS_UNAVAILABLE = (
    "Menu-specific add-on eligibility is not configured yet. I cannot confirm add-ons from the catalogue, "
    "so none will be added to the order. You may note an add-on request for human review."
)
ADDON_NOTED = (
    "Menu-specific add-on eligibility is not configured yet. I noted your request for human review, but it "
    "is unverified and will not be added to the order. You may continue selecting dishes or say Finish dishes."
)
_SHOW_SELECTED = frozenset({"show selected dishes", "show my dishes", "current dishes", "view dishes",
                            "what dishes did i select"})


def _note_addon_request(state: dict[str, Any], message: str) -> None:
    requests = list(state.get("addon_review_requests") or [])
    if message.strip() not in requests:
        requests.append(message.strip())
    state["addon_review_requests"] = requests


def _label(record: dict[str, Any]) -> str:
    return str(record.get("reference_label") or record.get("reference_code"))


class CatalogueStep:
    def __init__(self, menu_service: MenuService) -> None:
        self.menu_service = menu_service

    # ------------------------------------------------------------------ text helpers

    def options(self, records: list[dict[str, Any]], *, limit: int = 20) -> str:
        labels = self.menu_service.option_labels(records, limit=limit)
        if not labels:
            return "No active approved options are available."
        if limit < len(records):
            labels.append(f"... and {len(records) - limit} more approved options.")
        return ", ".join(labels)

    def dish_selection_prompt(self, state: dict[str, Any], records: list[dict[str, Any]]) -> str:
        selected = state.get("dishes") or []
        return ("Choose one or more approved dishes. You can add more, remove a selected dish, say All, "
                "say Finish dishes, or choose Skip. "
                f"Currently selected: {self.options(selected) if selected else 'None yet'}. "
                f"Available dishes: {self.options(records)}")

    @staticmethod
    def review(state: dict[str, Any]) -> str:
        """The review shown when the catalogue step completes the order."""
        missing = missing_for_confirmation(state)
        state["missing_fields"] = missing
        text = replies.review(state)
        return f"Before confirming I still need: {', '.join(missing)}.\n\n{text}" if missing else text

    def prompt_for_stage(self, state: dict[str, Any], actor: ActorContext | None = None,
                         context: dict[str, Any] | None = None) -> str:
        """The default question for the current stage (catalogue stages list the approved options)."""
        stage = state["stage"]
        context = context or {}
        if stage == "menu_group":
            records = context["menu_groups"] if "menu_groups" in context else \
                self.menu_service.list_active_menu_groups(actor)
            return f"Please choose one approved menu group: {self.options(records)}"
        if stage == "menu":
            records = context["menus"] if "menus" in context else \
                self.menu_service.list_menus(state["menu_group"], actor)
            return f"Please choose one approved menu: {self.options(records)}"
        if stage == "dish":
            records = context["dishes"] if "dishes" in context else self.menu_service.list_dishes(
                state["menu"], state.get("menu_group"), actor, validated_menu=state.get("menu_record"))
            return self.dish_selection_prompt(state, records)
        if stage == "addon":
            return ADDONS_UNAVAILABLE
        spec = FIELD_BY_NAME.get(stage)
        return spec.question if spec else "Please provide the next booking detail."

    # ------------------------------------------------------------------ the step

    def handle(self, state: dict[str, Any], message: str, actor: ActorContext,
               context: dict[str, Any] | None = None) -> str:
        """Apply ``message`` to the current catalogue stage; ``context`` receives the records it listed."""
        context = context if context is not None else {}
        stage = state["stage"]
        if stage == "menu_group":
            return self._menu_group(state, message, actor, context)
        if stage == "menu":
            return self._menu(state, message, actor, context)
        if stage == "dish":
            return self._dishes(state, message, actor, context)
        if stage == "addon":
            if not match.is_skip(message, allow_no=True):
                _note_addon_request(state, message)
            state["addons"] = []
            state["stage"] = "complete"
            return self.review(state)
        return self.review(state)

    def _menu_group(self, state: dict[str, Any], message: str, actor: ActorContext, context: dict) -> str:
        records = self.menu_service.list_active_menu_groups(actor)
        context["menu_groups"] = records
        group = match.exact_option(message, records)
        if not group:
            return f"Please choose one approved menu group: {self.options(records)}"
        validation = validate_catalogue_record(group, "MENU_GROUP")
        if not validation.valid:
            return validation.message
        menus = self.menu_service.list_menus(group["reference_code"], actor)
        state.update(menu_group_record=group, menu_group=group["reference_code"],
                     catalogue_reconfirmation_required=False, menu_recommendations=[],
                     recommendation_status="group_selected", stage="menu")
        context["menus"] = menus
        return (f"The menu group {group['reference_label']} is approved. "
                f"Please choose one menu from these approved options: {self.options(menus)}")

    def _menu(self, state: dict[str, Any], message: str, actor: ActorContext, context: dict) -> str:
        records = self.menu_service.list_menus(state["menu_group"], actor)
        context["menus"] = records
        menu = match.exact_option(message, records)
        if not menu:
            return ("That menu is not available under the selected menu group. "
                    f"Please choose one approved menu: {self.options(records)}")
        validation = validate_catalogue_record(menu, "MENU")
        if not validation.valid:
            return validation.message
        dishes = self.menu_service.list_dishes(menu["reference_code"], state["menu_group"], actor,
                                               validated_menu=menu)
        state.update(menu_record=menu, menu=menu["reference_code"], catalogue_reconfirmation_required=False,
                     stage="dish")
        context["dishes"] = dishes
        return (f"The menu {menu['reference_label']} is approved. Which approved dishes would you like? "
                f"You can also say Skip. Available dishes: {self.options(dishes)}")

    def _dishes(self, state: dict[str, Any], message: str, actor: ActorContext, context: dict) -> str:
        current = self.menu_service.validate_menu_context(state.get("menu_group"), state.get("menu"), actor)
        if current["status"] == "group_unavailable":
            context["menu_groups"] = current["groups"]
            clear_group_selection(state)
            state["stage"] = "menu_group"
            return ("The selected menu group is no longer available. Please choose an approved menu group: "
                    f"{self.options(current['groups'])}")
        if current["status"] == "menu_unavailable":
            context["menus"] = current["menus"]
            clear_menu_selection(state)
            state["stage"] = "menu"
            return ("The selected menu is no longer available under the selected menu group. "
                    f"Please choose an approved menu: {self.options(current['menus'])}")
        # Keep the approved parent records current; unrelated customer fields are untouched.
        state["menu_group_record"] = current["group"]
        state["menu_record"] = current["menu"]
        records = self.menu_service.list_dishes(state["menu"], state.get("menu_group"), actor,
                                                validated_menu=current["menu"])
        context["dishes"] = records
        if not records:
            if match.is_skip(message, allow_no=True) or match.continue_without(message, "dish"):
                state["dishes"] = []
                state["stage"] = "complete"
                return self.review(state)
            return "There are no active approved dishes for this menu. Choose Yes or Skip to continue without dishes."
        if match.is_addon_request(message):
            _note_addon_request(state, message)
            return ADDON_NOTED
        if match.is_finish_dishes(message) or match.is_skip(message, allow_no=True):
            if not state.get("dishes"):  # at least one dish when the menu has some
                return "Please choose at least one dish before we continue.\n\n" + self.dish_selection_prompt(
                    state, records)
            state["stage"] = "complete"
            return self.review(state)
        if match.is_all_dishes(message):
            state["dishes"] = records
            state["stage"] = "complete"
            return self.review(state)
        removing = bool(match.REMOVE_REQUEST.match(message))
        hits, ambiguous, unresolved = match.dish_matches(match.remove_prefix(message) if removing else message,
                                                         records)
        if ambiguous:
            return (f"I found more than one approved dish matching {', '.join(ambiguous)}. "
                    "Please use the exact dish code or full dish name.")
        if match.normalized_message(message) in _SHOW_SELECTED:
            return self.dish_selection_prompt(state, records)
        if unresolved:
            return (f"I could not match the requested dish: {', '.join(unresolved)}. No new dishes were added. "
                    "Please choose only approved dishes or clarify your selection. That dish is not available "
                    f"in the selected menu. {self.dish_selection_prompt(state, records)}")
        if removing:
            return self._remove(state, hits, records)
        if hits:
            return self._add(state, hits, records)
        return f"That dish is not available in the selected menu. {self.dish_selection_prompt(state, records)}"

    def _remove(self, state: dict[str, Any], hits: list[dict[str, Any]], records: list[dict[str, Any]]) -> str:
        if not hits:
            return "I could not find that selected dish. Please name one of your current selected dishes."
        remove = {identity(record) for record in hits}
        before = len(state.get("dishes") or [])
        state["dishes"] = [r for r in (state.get("dishes") or []) if identity(r) not in remove]
        if len(state["dishes"]) == before:
            return "That dish is not currently selected. Please choose a selected dish to remove."
        return "Removed the requested dish. " + self.dish_selection_prompt(state, records)

    def _add(self, state: dict[str, Any], hits: list[dict[str, Any]], records: list[dict[str, Any]]) -> str:
        selected = list(state.get("dishes") or [])
        chosen = {identity(record) for record in selected}
        added, duplicates = [], []
        for record in hits:
            validation = validate_catalogue_record(record, "PACKAGE_DISH")
            if not validation.valid:
                return validation.message
            if identity(record) in chosen:
                duplicates.append(_label(record))
            else:
                selected.append(record)
                chosen.add(identity(record))
                added.append(_label(record))
        state["dishes"] = selected
        if not added:
            return "Those dishes are already selected. " + self.dish_selection_prompt(state, records)
        already = f" Already selected: {', '.join(duplicates)}." if duplicates else ""
        return f"Added {', '.join(added)}.{already} " + self.dish_selection_prompt(state, records)
