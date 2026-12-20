"""Catalogue access for the graph: approved records from ``MenuService`` + the catalogue step.

All records come from ``MenuService`` (Fabric or local SQLite; public, active and parent
checks). Nothing here invents or caches catalogue facts.
"""

from __future__ import annotations

from typing import Any

from menu_agent.domain.access import ActorContext
from menu_agent.services.menu_service import MenuService

from ..services.catalogue_step import CatalogueStep


class CatalogueAdapter:
    def __init__(self, menu_service: MenuService) -> None:
        self.menu_service = menu_service
        self.step = CatalogueStep(menu_service)

    def handle_stage(
        self, state: dict[str, Any], message: str, actor: ActorContext, context: dict[str, Any],
    ) -> str:
        """Apply the message to the current catalogue stage (authoritative selection logic)."""
        return self.step.handle(state, message, actor, context)

    def prompt_for_stage(
        self, state: dict[str, Any], actor: ActorContext, context: dict[str, Any] | None = None
    ) -> str:
        return self.step.prompt_for_stage(state, actor, context)

    def menu_groups(self, actor: ActorContext) -> list[dict[str, Any]]:
        return self.menu_service.list_active_menu_groups(actor)

    def menus(self, group_code: str, actor: ActorContext) -> list[dict[str, Any]]:
        return self.menu_service.list_menus(group_code, actor)

    def dishes(
        self, menu_code: str, group_code: str, actor: ActorContext,
        validated_menu: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        return self.menu_service.list_dishes(menu_code, group_code, actor, validated_menu=validated_menu)

    def addons(self, menu_group_code: str | None, actor: ActorContext) -> list[dict[str, Any]]:
        """The active add-ons offered with this menu group for this actor (public add-ons for
        customers, private ones for Sales Managers; see ``MenuService.list_addons``)."""
        return self.menu_service.list_addons(menu_group_code, actor)

    def addon_category_names(self, codes: list[str], actor: ActorContext | None = None) -> dict[str, str]:
        """The add-on menus' names ("CNY_ADD_ON" -> its menu label); the code when the menu is not found.

        the original label for everyone. The catalogue's customer names for these category
        records are dish names ("Peach Muscat (Beverage)" for the Christmas add-ons), which customers saw once every
        public add-on was offered. The add-on step makes the label readable ("Christmas Add On")."""
        del actor  # the same name for customers and Sales Managers
        repository = self.menu_service.catalogue_repository
        names: dict[str, str] = {}
        for code in codes:
            record = None
            try:
                record = repository.get_record("MENU", code, "ADD_ON")
            except Exception:  # noqa: BLE001 - a name is cosmetic; the code still identifies the category
                record = None
            record = record or {}
            names[code] = str(record.get("source_label") or record.get("reference_label") or code)
        return names

    @staticmethod
    def labels(records: list[dict[str, Any]], limit: int = 20) -> list[str]:
        return MenuService.option_labels(records, limit=limit)

    @staticmethod
    def normalize(value: Any) -> str:
        return MenuService.normalize(value)
