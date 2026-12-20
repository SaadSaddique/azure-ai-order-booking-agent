"""Business rules over the dynamic Fabric catalogue repository."""

from __future__ import annotations

import re
import time
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from ..domain.access import ActorContext
from ..domain.seminar import SeminarCatalogue
from ..integrations.fabric.catalogue_repository import CatalogueRepository

# Add-ons per menu group: an add-on is offered only with the menu groups it belongs to.
# The catalogue has no add-on -> menu link, so the mapping is ours, from the item names and from where the
# items already appear as dishes. Public add-on categories go to customers, private ones to Sales Managers
# (each sees only their own, like the menus).
ALL_MENU_GROUPS = "*"
_CI = re.IGNORECASE
ADDON_CATEGORY_GROUPS: dict[str, frozenset[str]] = {
    "CHRISTMAS_ADDON": frozenset({"FESTIVE", "FESTIVE_TKY"}),
    "CNY_ADD_ON": frozenset({"FESTIVE", "FESTIVE_TKY"}),
    "7TH_SIDE_ADD_ON": frozenset({"FESTIVE", "FESTIVE_TKY"}),
    "LIV_STATION_ALC": frozenset({"LIVE_STATION", "WEDDING", "COCKTAIL"}),
    "HAWKER_STATION": frozenset({"LIVE_STATION"}),
    "DIY_PARTY_SET": frozenset({"CELEBRATION", "MINI_TAKEAWAY"}),
}
# SIDE_ORDER mixes everything, so its items are placed by name (the first matching set wins). A new item that
# matches no set goes with the party platters.
SIDE_ORDER_CATEGORY = "SIDE_ORDER"
SIDE_ORDER_SETS: tuple[tuple[str, re.Pattern[str], frozenset[str]], ...] = (
    ("festive", re.compile(r"\(cny\)|christmas|\bxmas\b", _CI), frozenset({"FESTIVE", "FESTIVE_TKY"})),
    ("drinks", re.compile(r"mineral water|coca cola|\bcoke\b|green tea|\bcans?\b|\bbottles?\b|juice", _CI),
     frozenset({ALL_MENU_GROUPS})),
    ("event services", re.compile(r"emcee|\bdj\b|\bstage\b|kompang|bridal|photography|videography", _CI),
     frozenset({"WEDDING", "BANQUET"})),
    ("baby and birthday", re.compile(r"sticker|red egg|ang (?:gu|ku) kueh", _CI), frozenset({"CELEBRATION"})),
    ("coffee", re.compile(r"nespresso|coffee", _CI), frozenset({"HIGH_TEA", "BUFFET", "CORPORATE"})),
    ("grazing tables", re.compile(r"grazing table", _CI),
     frozenset({"BUFFET", "CELEBRATION", "COCKTAIL", "WEDDING", "PREMIUM"})),
    ("desserts", re.compile(r"dessert|eclair|cream puff|cheesecake|tartlet|pudding|sago|yam paste", _CI),
     frozenset({"CELEBRATION", "BUFFET", "HIGH_TEA", "MINI_TAKEAWAY", "CORPORATE", "PREMIUM"})),
    ("extra hot dishes", re.compile(r"^BUF-", _CI),  # by code: buffet top-up dishes
     frozenset({"BUFFET", "CELEBRATION", "FESTIVE", "HIGH_TEA", "CORPORATE"})),
    ("DIY party dishes", re.compile(r"\(diy|popiah|pie tee|laksa|mee siam|mee rebus", _CI),
     frozenset({"CELEBRATION", "MINI_TAKEAWAY", "BUFFET"})),
)
# Names per actor: a Sales Manager sees ``reference_label`` (label 1); a customer sees
# ``reference_label_2`` (label 2) and is not offered a menu, dish or add-on that has none (no fallback to label 1).
# Menu groups have no label 2 in the catalogue, so they keep their name for everyone.
NAMED_FOR_CUSTOMERS = frozenset({"MENU", "PACKAGE_DISH"})  # add-ons need no label 2
SIDE_ORDER_DEFAULT = ("party platters",
                      frozenset({"MINI_TAKEAWAY", "CELEBRATION", "BUFFET", "FESTIVE_TKY", "PREMIUM"}))


def addon_set(record: dict[str, Any]) -> tuple[str, frozenset[str]]:
    """The add-on's set name and the menu groups it is offered with (empty: none)."""
    category = str(record.get("parent_code") or "")
    if category != SIDE_ORDER_CATEGORY:
        return category, ADDON_CATEGORY_GROUPS.get(category, frozenset())
    name = str(record.get("source_label") or record.get("reference_label") or "")  # the original name
    code = str(record.get("reference_code") or "")
    for set_name, pattern, groups in SIDE_ORDER_SETS:
        if pattern.search(code if pattern.pattern.startswith("^") else name):
            return set_name, groups
    return SIDE_ORDER_DEFAULT


def addon_fits_group(record: dict[str, Any], menu_group_code: str | None) -> bool:
    groups = addon_set(record)[1]
    return ALL_MENU_GROUPS in groups or str(menu_group_code or "") in groups


class MenuService:
    """Validate menu choices against current Fabric catalogue results."""

    CATALOGUE_DOMAINS: ClassVar[set[str]] = {
        "MENU_GROUP",
        "MENU",
        "PACKAGE_DISH",
        "PACKAGE_ADDON",
    }
    MATERIAL_FIELDS: ClassVar[tuple[str, ...]] = (
        "reference_domain",
        "reference_code",
        "parent_code",
        "external_id",
        "reference_label",
        "price",
        "uom",
        "active_flag",
    )

    def __init__(self, catalogue_repository: CatalogueRepository | None = None) -> None:
        # seminar packages offered as menus, their part menus not on their own
        self.catalogue_repository = SeminarCatalogue(catalogue_repository or CatalogueRepository())
        self.addon_eligibility_configured = False
        self._menus_with_dishes: dict[tuple, tuple[float, set[str]]] = {}  # (group, scope, SM) -> (until, menu codes)

        # Former DataFrame attributes remain explicit sentinels so callers
        # cannot mistake them for a loaded or cached catalogue snapshot.
        self.reference_df = None
        self.active_reference_df = None
        self.active_menu_df = None
        self.reference_values: list[str] = []

    @staticmethod
    def is_active(value: Any) -> bool:
        return str(value).strip().lower() in {"true", "1", "yes", "active"}

    @staticmethod
    def normalize(value: Any) -> str:
        return re.sub(r"[\s_]+", " ", str(value).strip().lower()).strip()  # "HIGH_TEA" is "High Tea"

    @staticmethod
    def _is_public(record: dict[str, Any]) -> bool:
        return str(record.get("is_public", "")).strip().lower() in {"true", "1", "yes"}

    @classmethod
    def _authorized_records(
        cls, records: list[dict[str, Any]], actor: ActorContext
    ) -> list[dict[str, Any]]:
        """Menus (and groups) for the actor's scope: public for customers, private for Sales Managers."""
        if actor.catalogue_scope == "public":
            return [record for record in records if cls._is_public(record)]
        if actor.catalogue_scope == "private":
            return [record for record in records if not cls._is_public(record)]
        return []

    @staticmethod
    def _actor(actor: ActorContext | None) -> ActorContext:
        return actor or ActorContext.anonymous_customer()

    @staticmethod
    def _named(records: list[dict[str, Any]], actor: ActorContext) -> list[dict[str, Any]]:
        """The names this actor sees. A Sales Manager: the original ``reference_label`` (kept in
        ``source_label`` once label 2 replaced it). A customer: label 2 only (as the catalogue has it);
        records without a label 2 are left out. A catalogue without the label 2 column (live Fabric, the test catalogues) is
        unchanged."""
        if actor.is_verified_sales_manager:
            return [{**r, "reference_label": r["source_label"]} if r.get("source_label") else r for r in records]
        return [r for r in records
                if str(r.get("reference_domain") or "") not in NAMED_FOR_CUSTOMERS
                or "reference_label_2" not in r or str(r.get("reference_label_2") or "").strip()]

    def list_addons(self, menu_group_code: str | None, actor: ActorContext | None = None) -> list[dict[str, Any]]:
        """The active add-ons this actor may order. An add-on category is an add-on menu under ``ADD_ON``:
        customers get every public category, Sales Managers every private one.

        with any menu group (it was only the add-ons our set rules tied to the order's
        group, so most groups had none), and without the customer name (label 2) rule. ``menu_group_code`` is kept
        for the callers; an order without a menu group still gets none. The catalogue-matching API keeps its own
        group rule (``addon_fits_group``)."""
        current_actor = self._actor(actor)
        if current_actor.catalogue_scope == "none" or not menu_group_code:
            return []
        items = [dict(r) for r in self.catalogue_repository.list_active_addons()
                 if str(r.get("reference_domain") or "") == "PACKAGE_ADDON"]
        allowed: dict[str, bool] = {}
        for code in {str(i.get("parent_code") or "") for i in items}:
            category = self.catalogue_repository.get_record("MENU", code, "ADD_ON")
            active = bool(category) and self.is_active(category.get("active_flag"))
            allowed[code] = active and bool(self._authorized_records([category], current_actor))
        return self._named([i for i in items if allowed.get(str(i.get("parent_code") or ""))], current_actor)

    @staticmethod
    def _find_in_records(records: list[dict[str, Any]], value: str) -> dict[str, Any] | None:
        wanted = MenuService.normalize(value)
        if not wanted:
            return None
        matches = [
            record
            for record in records
            if any(
                MenuService.normalize(record.get(field, "")) == wanted
                for field in ("reference_code", "reference_label", "source_label")
            )
        ]
        return matches[0] if len(matches) == 1 else None

    def list_active_menu_groups(
        self, actor: ActorContext | None = None
    ) -> list[dict[str, Any]]:
        current_actor = self._actor(actor)
        groups = self.catalogue_repository.list_active_menu_groups()
        if current_actor.catalogue_scope == "private":
            # most private menus sit inside public groups, so a Sales Manager sees every
            # group that holds at least one private menu (and only those menus inside it).
            return self._named([group for group in groups if self._private_menus(group)], current_actor)
        return self._named(self._authorized_records(groups, current_actor), current_actor)

    def _private_menus(self, group: dict[str, Any]) -> list[dict[str, Any]]:
        """A group's menus a customer cannot see: the menu is private, or its whole group is (the same
        rule as the search index's ``customer_visible``)."""
        menus = self.catalogue_repository.list_active_menus(group.get("reference_code"))
        if not self._is_public(group):
            return menus
        return [menu for menu in menus if not self._is_public(menu)]

    def list_menus(
        self, menu_group_code: str, actor: ActorContext | None = None
    ) -> list[dict[str, Any]]:
        current_actor = self._actor(actor)
        if current_actor.catalogue_scope == "private":  # the group's private menus (one query, not every group's)
            group = self._find_in_records(self.catalogue_repository.list_active_menu_groups(), menu_group_code)
            menus = self._named(self._private_menus(group), current_actor) if group is not None else []
            return self._with_dishes(menus, menu_group_code, current_actor)
        authorized_group = self._find_in_records(
            self.list_active_menu_groups(current_actor), menu_group_code
        )
        if authorized_group is None:
            return []
        return self._with_dishes(self._named(self._authorized_records(
            self.catalogue_repository.list_active_menus(menu_group_code),
            current_actor,
        ), current_actor), menu_group_code, current_actor)

    MENUS_WITH_DISHES_TTL_S: ClassVar[float] = 600.0

    def _with_dishes(self, menus: list[dict[str, Any]], menu_group_code: str,
                     actor: ActorContext) -> list[dict[str, Any]]:
        """only menus with at least one dish this actor can choose are offered (58 public
        menus have only private dishes, so a customer saw "no dishes to choose from"). Same visibility as
        ``list_dishes``. One query per group, kept ``MENUS_WITH_DISHES_TTL_S``; a catalogue without the
        group query (test fakes) is unchanged."""
        finder = getattr(self.catalogue_repository, "list_active_dishes_for_group", None)
        if not menus or finder is None:
            return menus
        key = (self.normalize(menu_group_code), actor.catalogue_scope, actor.is_verified_sales_manager)
        now = time.monotonic()
        cached = self._menus_with_dishes.get(key)
        if cached is None or cached[0] < now:
            dishes = finder(menu_group_code)
            if actor.catalogue_scope != "private":
                dishes = self._authorized_records(dishes, actor)
            codes = {self.normalize(d.get("parent_code")) for d in self._named(dishes, actor)}
            cached = self._menus_with_dishes[key] = (now + self.MENUS_WITH_DISHES_TTL_S, codes)
        return [menu for menu in menus if self.normalize(menu.get("reference_code")) in cached[1]]

    def list_dishes(
        self,
        menu_code: str,
        menu_group_code: str | None = None,
        actor: ActorContext | None = None,
        *,
        validated_menu: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        # The authorized parent menu context is mandatory, and each dish row's own
        # is_public is applied too (Fabric has 1,043 private dishes inside
        # public menus; a customer must never see them).
        if not menu_group_code:
            return []
        current_actor = self._actor(actor)
        if validated_menu is None:
            authorized_menu = self._find_in_records(
                self.list_menus(menu_group_code, current_actor), menu_code
            )
            if authorized_menu is None:
                return []
        elif not (
            self.normalize(validated_menu.get("reference_code"))
            == self.normalize(menu_code)
            and self.normalize(validated_menu.get("parent_code"))
            == self.normalize(menu_group_code)
        ):
            return []
        dishes = self.catalogue_repository.list_active_dishes(menu_code, menu_group_code)
        if current_actor.catalogue_scope == "private":
            return self._named(dishes, current_actor)  # every active dish of the (private) menu the Sales Manager may open
        return self._named(self._authorized_records(dishes, current_actor), current_actor)

    def validate_menu_context(
        self,
        menu_group_code: str | None,
        menu_code: str | None,
        actor: ActorContext | None = None,
    ) -> dict[str, Any]:
        """Revalidate the current actor-authorized group/menu.

        The status distinguishes an unavailable parent group from an unavailable
        menu. The current approved options are returned with the result so the
        caller can recover without repeating the same Fabric queries. Fabric
        errors are deliberately allowed to propagate.
        """
        current_actor = self._actor(actor)
        if not menu_group_code:
            return {
                "status": "group_unavailable",
                "group": None,
                "menu": None,
                "groups": [],
                "menus": [],
            }
        groups = self.list_active_menu_groups(current_actor)
        group = next(
            (
                record
                for record in groups
                if self.normalize(record.get("reference_code"))
                == self.normalize(menu_group_code)
            ),
            None,
        )
        if group is None:
            return {
                "status": "group_unavailable",
                "group": None,
                "menu": None,
                "groups": groups,
                "menus": [],
            }

        if not menu_code:
            return {
                "status": "menu_unavailable",
                "group": group,
                "menu": None,
                "groups": groups,
                "menus": self.list_menus(menu_group_code, current_actor),
            }
        menus = self.list_menus(menu_group_code, current_actor)
        menu = next(
            (
                record
                for record in menus
                if self.normalize(record.get("reference_code"))
                == self.normalize(menu_code)
                and self.normalize(record.get("parent_code"))
                == self.normalize(menu_group_code)
            ),
            None,
        )
        if menu is None:
            return {
                "status": "menu_unavailable",
                "group": group,
                "menu": None,
                "groups": groups,
                "menus": menus,
            }
        return {
            "status": "valid",
            "group": group,
            "menu": menu,
            "groups": groups,
            "menus": menus,
        }

    def validate_state_catalogue(
        self, state: dict[str, Any], actor: ActorContext | None = None
    ) -> dict[str, Any]:
        """Validate all selected catalogue records for confirmation.

        One targeted dish query validates the complete selected dish set. The
        saved record dictionaries are never treated as authoritative.
        """
        context = self.validate_menu_context(
            state.get("menu_group"), state.get("menu"), actor
        )
        if context["status"] != "valid":
            return context

        material_changes: list[dict[str, Any]] = []
        for label, saved, current in (
            (
                "menu group",
                state.get("menu_group_record"),
                context["group"],
            ),
            ("menu", state.get("menu_record"), context["menu"]),
        ):
            changed = self._changed_material_fields(saved, current)
            if changed:
                material_changes.append({"record": label, "fields": changed})

        current_dishes = self.list_dishes(
            state["menu"], state["menu_group"], actor,
            validated_menu=context["menu"],
        )
        available_dishes = {
            (
                str(record.get("reference_domain", "")),
                str(record.get("reference_code", "")),
                str(record.get("parent_code", "")),
            )
            for record in current_dishes
        }
        selected_current_dishes: list[dict[str, Any]] = []
        for selected in state.get("dishes", []) or []:
            selected_key = (
                str(selected.get("reference_domain", "")),
                str(selected.get("reference_code", "")),
                str(selected.get("parent_code", state["menu"])),
            )
            current = next(
                (
                    record
                    for record in current_dishes
                    if (
                        str(record.get("reference_domain", "")),
                        str(record.get("reference_code", "")),
                        str(record.get("parent_code", "")),
                    )
                    == selected_key
                ),
                None,
            )
            if selected_key not in available_dishes or current is None:
                return {
                    **context,
                    "status": "dishes_unavailable",
                    "dishes": current_dishes,
                }
            selected_current_dishes.append(current)
            changed = self._changed_material_fields(selected, current)
            if changed:
                material_changes.append(
                    {
                        "record": str(selected.get("reference_code", "dish")),
                        "fields": changed,
                    }
                )

        if material_changes:
            return {
                **context,
                "status": "material_catalogue_changed",
                "dishes": current_dishes,
                "selected_dishes": selected_current_dishes,
                "material_changes": material_changes,
            }

        if state.get("addons"):
            # each add-on must still be active and offered with the chosen menu group for this actor
            active = {
                (str(r.get("reference_domain")), str(r.get("reference_code")), str(r.get("parent_code")))
                for r in self.list_addons(state.get("menu_group"), actor)
            }
            chosen = [
                (str(a.get("reference_domain")), str(a.get("reference_code")), str(a.get("parent_code")))
                for a in state.get("addons") or [] if isinstance(a, dict)
            ]
            if any(key not in active for key in chosen):
                return {
                    **context,
                    "status": "addons_unavailable",
                    "dishes": current_dishes,
                    "active_addons": sorted(active),
                }
        return {**context, "status": "valid", "dishes": current_dishes}

    @classmethod
    def _changed_material_fields(
        cls,
        saved: dict[str, Any] | None,
        current: dict[str, Any] | None,
    ) -> list[str]:
        if not saved or not current:
            return []
        return [
            field
            for field in cls.MATERIAL_FIELDS
            if cls._canonical_material_value(field, saved.get(field))
            != cls._canonical_material_value(field, current.get(field))
        ]

    @staticmethod
    def _canonical_material_value(field: str, value: Any) -> Any:
        if value is None:
            return None
        if field == "active_flag":
            return str(value).strip().lower() in {"true", "1", "yes", "active"}
        if field == "price":
            try:
                return Decimal(str(value)).normalize()
            except (InvalidOperation, ValueError):
                return str(value).strip()
        return str(value).strip()

    @staticmethod
    def option_labels(records: list[dict[str, Any]], limit: int = 20) -> list[str]:
        return [
            str(record.get("reference_label") or record.get("reference_code"))
            for record in records[:limit]
        ]

    def suggestions(self, message: str, limit: int = 5) -> list[str]:
        """Legacy hook; semantic suggestions belong to a later step."""
        return []
