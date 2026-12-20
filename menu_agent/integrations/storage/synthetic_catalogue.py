"""Synthetic, read-only catalogue for local UI testing (DEV only).

Enabled only by ``MENU_AGENT_SYNTHETIC_CATALOGUE=true``; off by default. It has
the query contract of ``menu_agent.integrations.fabric.catalogue_repository.CatalogueRepository`` and
the shape of ``dbo.dev_erp_reference`` (composite identity, a dish code
reused under two menus, inactive and non-public records, one ambiguous label),
so ``MenuService`` applies the same active/public/parent rules to it.

All labels are invented. It is never a source of truth and must not be enabled
in production (the app logs a warning when it is on).
"""

from __future__ import annotations

import os
from typing import Any


def synthetic_catalogue_enabled() -> bool:
    return os.getenv("MENU_AGENT_SYNTHETIC_CATALOGUE", "").strip().lower() in {"1", "true", "yes", "on"}


def _row(domain: str, code: str, label: str, parent: str, *, active: bool = True, public: bool = True) -> dict:
    return {"reference_domain": domain, "reference_code": code, "reference_label": label, "parent_code": parent,
            "active_flag": active, "is_public": public}


GROUPS = (
    _row("MENU_GROUP", "BUF", "Buffet", ""),
    _row("MENU_GROUP", "BEN", "Bento", ""),
    _row("MENU_GROUP", "OLD", "Retired Group", "", active=False),
    _row("MENU_GROUP", "STAFF", "Staff Group", "", public=False),
)
MENUS = (
    _row("MENU", "HTB", "High Tea Buffet", "BUF"),
    _row("MENU", "INB", "International Buffet", "BUF"),
    _row("MENU", "XMB", "Seasonal Buffet", "BUF", active=False),
    _row("MENU", "BX1", "Classic Bento", "BEN"),
    _row("MENU", "BX2", "Vegetable Bento", "BEN"),
)
DISHES = (
    _row("PACKAGE_DISH", "SAN", "Sandwiches", "HTB"),
    _row("PACKAGE_DISH", "PAS", "Pastries", "HTB"),
    _row("PACKAGE_DISH", "TEA", "Tea and Coffee", "HTB"),
    _row("PACKAGE_DISH", "FRU", "Fruit Platter", "HTB"),
    _row("PACKAGE_DISH", "SCO", "Scones", "HTB", active=False),
    _row("PACKAGE_DISH", "FRU", "Fruit Platter", "INB"),
    _row("PACKAGE_DISH", "CUR", "Chicken Curry", "INB"),
    _row("PACKAGE_DISH", "RIC", "Fried Rice", "INB"),
    _row("PACKAGE_DISH", "QU1", "Mini Quiche", "INB"),
    _row("PACKAGE_DISH", "QU2", "Mini Quiche", "INB"),
    _row("PACKAGE_DISH", "SAT", "Chicken Satay", "INB"),
    _row("PACKAGE_DISH", "SPR", "Spring Rolls", "INB"),
    _row("PACKAGE_DISH", "TER", "Teriyaki Chicken", "BX1"),
    _row("PACKAGE_DISH", "MIS", "Miso Soup", "BX1"),
    _row("PACKAGE_DISH", "EDA", "Edamame", "BX1"),
    _row("PACKAGE_DISH", "SAL", "Salmon Rice", "BX1"),
    _row("PACKAGE_DISH", "GRT", "Green Tea", "BX1"),
    _row("PACKAGE_DISH", "FCP", "Fruit Cup", "BX1"),
    _row("PACKAGE_DISH", "TOF", "Tofu Steak", "BX2"),
    _row("PACKAGE_DISH", "MIS", "Miso Soup", "BX2"),
    _row("PACKAGE_DISH", "VEG", "Vegetable Tempura", "BX2"),
)


class SyntheticCatalogueRepository:
    """In-memory repository with the ``CatalogueRepository`` query contract."""

    def __init__(self) -> None:
        self.groups = [dict(r) for r in GROUPS]
        self.menus = [dict(r) for r in MENUS]
        self.dishes = [dict(r) for r in DISHES]
        self.fabric_repository = self

    def test_connection(self) -> bool:
        return True

    def list_active_menu_groups(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.groups if r["active_flag"]]

    def list_active_menus(self, menu_group_code: str) -> list[dict[str, Any]]:
        active_groups = {r["reference_code"] for r in self.groups if r["active_flag"]}
        return [dict(r) for r in self.menus
                if r["active_flag"] and r["parent_code"] == menu_group_code and menu_group_code in active_groups]

    def list_active_dishes(self, menu_code: str, menu_group_code: str | None = None) -> list[dict[str, Any]]:
        active_groups = {r["reference_code"] for r in self.groups if r["active_flag"]}
        valid_menus = {r["reference_code"] for r in self.menus
                       if r["active_flag"] and r["parent_code"] in active_groups
                       and (menu_group_code is None or r["parent_code"] == menu_group_code)}
        return [dict(r) for r in self.dishes
                if r["active_flag"] and r["parent_code"] == menu_code and menu_code in valid_menus]

    def list_active_dishes_for_group(self, menu_group_code: str) -> list[dict[str, Any]]:
        menus = {r["reference_code"] for r in self.menus if r["active_flag"] and r["parent_code"] == menu_group_code}
        return [dict(r) for r in self.dishes if r["active_flag"] and r["parent_code"] in menus]

    def list_active_addons(self) -> list[dict[str, Any]]:
        return []

    def get_record(self, reference_domain: str, reference_code: str, parent_code: str) -> dict[str, Any] | None:
        rows = {"MENU_GROUP": self.groups, "MENU": self.menus, "PACKAGE_DISH": self.dishes}.get(reference_domain, [])
        return next((dict(r) for r in rows if r["reference_code"] == reference_code
                     and r["parent_code"] == parent_code), None)
