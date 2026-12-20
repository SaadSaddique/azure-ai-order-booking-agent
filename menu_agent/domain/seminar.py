"""Seminar packages, viewed as half or full day.

The catalogue's SEMINAR rows are packages (Half Day, Full Day, Full Day Deluxe; Sets A–E). Each names the menus it
bundles in ``extra_attributes.menus`` (Lunch + Morning Break, + Afternoon Break for a full day), and its price is
their sum ($24 = $15 + $9). Packages are whole sets: the customer picks a package, as one menu, then the dishes
of each part. So, over any catalogue repository:

* each complete package is offered as one menu in its parts' menu group (Corporate): code = the package code,
  price and minimum guests = the package's, item count = the parts' item counts together, delivery fee = the
  parts' fees together (each part is its own delivery). It is public only when the package and every part are.
* the part menus are no longer offered on their own;
* the package's dishes are its parts' dishes, each marked with its part (``parent_code`` "<package>:<part menu>",
  as a dish can sit in two parts), shown in a section per part with that part's limit;
* the booking system gets one line per part (``seminar_lines``), with the part's own menu code and price.

A package whose parts are not all active menus of one group (Set E's lunch ``HALF_SEM_E`` doesn't exist) is not
offered. ``MENU_AGENT_SEMINAR_PACKAGES=false`` switches all of this off.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable, Mapping
from typing import Any

PART_KEY = "seminar_part"            # the part's name on a package dish ("Lunch")
PART_ORDER_KEY = "seminar_part_order"
PART_LIMIT_KEY = "seminar_part_items"  # the part's item count
PARTS_ATTRIBUTE = "seminarParts"     # on the package menu: [{name, menu_id, label, price, noItem}]
_SEPARATOR = ":"
_TTL_S = 600.0


def enabled() -> bool:
    return os.getenv("MENU_AGENT_SEMINAR_PACKAGES", "true").strip().lower() not in {"0", "false", "no", "off"}


def _attributes(record: Mapping[str, Any]) -> dict[str, Any]:
    raw = record.get("extra_attributes")
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _public(record: Mapping[str, Any]) -> bool:
    return str(record.get("is_public", "")).strip().lower() in {"true", "1", "yes"}


def _active(record: Mapping[str, Any]) -> bool:
    return str(record.get("active_flag", "")).strip().lower() in {"true", "1", "yes", "active"}


def _code(value: Any) -> str:
    return str(value or "").strip().upper()


def parts(menu: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """A package menu's parts, in order; [] for any other menu."""
    if not isinstance(menu, Mapping):
        return []
    found = _attributes(menu).get(PARTS_ATTRIBUTE)
    return [dict(p) for p in found if isinstance(p, Mapping)] if isinstance(found, list) else []


def is_package(menu: Mapping[str, Any] | None) -> bool:
    return bool(parts(menu))


def part_menu(dish: Mapping[str, Any]) -> str | None:
    """The part menu a package dish comes from, or None for an ordinary dish."""
    parent = str(dish.get("parent_code") or "")
    return parent.split(_SEPARATOR, 1)[1] if _SEPARATOR in parent else None


def is_package_dish(dish: Mapping[str, Any]) -> bool:
    return bool(dish.get(PART_KEY)) or part_menu(dish) is not None


def limit_problem(dishes: Iterable[Mapping[str, Any]]) -> str | None:
    """Why this dish selection doesn't fit its parts ("Lunch takes up to 9 dishes"), or None."""
    counts: dict[str, int] = {}
    limits: dict[str, int] = {}
    for dish in dishes:
        name = str(dish.get(PART_KEY) or "")
        limit = dish.get(PART_LIMIT_KEY)
        if not name or not limit:
            continue
        counts[name] = counts.get(name, 0) + 1
        limits[name] = int(limit)
    for name, count in counts.items():
        if count > limits[name]:
            return (f"{name} takes up to {limits[name]} dish{'es' if limits[name] != 1 else ''}, and this would make "
                    f"{count}, so nothing was changed. Please remove one from {name} first.")
    return None


def sections(dishes: list[dict]) -> list[tuple[str, list[dict]]] | None:
    """Package dishes by part, in the package's order ("Lunch (up to 9)", "Morning Break (up to 6)"); None when
    the dishes aren't a package's."""
    if not dishes or not all(dish.get(PART_KEY) for dish in dishes):
        return None
    grouped: dict[str, list[dict]] = {}
    order: dict[str, tuple[int, int | None]] = {}
    for dish in dishes:
        name = str(dish[PART_KEY])
        grouped.setdefault(name, []).append(dish)
        order[name] = (int(dish.get(PART_ORDER_KEY) or 0), dish.get(PART_LIMIT_KEY))
    titled = []
    for name in sorted(grouped, key=lambda n: order[n][0]):
        limit = order[name][1]
        titled.append((f"{name} (up to {limit})" if limit else name, grouped[name]))
    return titled


def split_by_part(dishes: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """Package dishes by their part menu code."""
    found: dict[str, list[Mapping[str, Any]]] = {}
    for dish in dishes:
        code = part_menu(dish)
        if code:
            found.setdefault(code, []).append(dish)
    return found


class SeminarCatalogue:
    """Any catalogue repository, with the seminar packages offered as menus (see the module notes)."""

    def __init__(self, base: Any) -> None:
        self._base = base
        self._cache: tuple[float, dict[str, dict], dict[str, dict]] | None = None

    def __getattr__(self, name: str) -> Any:  # everything else as the base repository has it
        if name == "list_active_dishes_for_group":  # only when the base has it (MenuService checks for it)
            getattr(self._base, name)
            return self._dishes_for_group
        return getattr(self._base, name)

    # -- the packages ----------------------------------------------------------------------------------------
    def _packages(self) -> tuple[dict[str, dict], dict[str, dict]]:
        """(package code -> package menu, part menu code -> its package ({} when that can't be offered)), kept
        ``_TTL_S``."""
        now = time.monotonic()
        if self._cache and self._cache[0] > now:
            return self._cache[1], self._cache[2]
        packages: dict[str, dict] = {}
        part_of: dict[str, dict] = {}
        finder = getattr(self._base, "list_active_seminars", None)
        rows = finder() if enabled() and finder is not None else []
        menus_by_group: dict[str, dict[str, dict]] = {}
        for row in rows:  # every menu a package names is a part, even when its package can't be offered
            for named in _attributes(row).get("menus") or []:
                if isinstance(named, Mapping) and named.get("menu_id"):
                    part_of.setdefault(_code(named["menu_id"]), {})
            menu = self._package_menu(row, menus_by_group)
            if menu is not None:
                packages[_code(menu["reference_code"])] = menu
                for part in parts(menu):
                    part_of[_code(part["menu_id"])] = menu
        self._cache = (now + _TTL_S, packages, part_of)
        return packages, part_of

    def _group_menus(self, group: str, menus_by_group: dict[str, dict[str, dict]]) -> dict[str, dict]:
        if group not in menus_by_group:
            menus_by_group[group] = {_code(m.get("reference_code")): m for m in self._base.list_active_menus(group)}
        return menus_by_group[group]

    def _part_records(self, wanted: list[tuple[str, str]],
                      menus_by_group: dict[str, dict[str, dict]]) -> list[tuple[str, dict]] | None:
        for group in ("CORPORATE", *[g for g in self._groups() if g != "CORPORATE"]):
            menus = self._group_menus(group, menus_by_group)
            found = [(name, menus.get(_code(code))) for name, code in wanted]
            if all(record is not None and _active(record) for _, record in found):
                return [(name, record) for name, record in found if record is not None]
            if any(record is not None for _, record in found):
                return None  # parts split over groups, or one missing: not offered
        return None

    def _groups(self) -> list[str]:
        return [str(g.get("reference_code") or "") for g in self._base.list_active_menu_groups()]

    def _package_menu(self, row: Mapping[str, Any], menus_by_group: dict[str, dict[str, dict]]) -> dict | None:
        attrs = _attributes(row)
        wanted = [(str(p.get("package_name") or "").strip(), str(p.get("menu_id") or "").strip())
                  for p in attrs.get("menus") or [] if isinstance(p, Mapping)]
        if not wanted or not all(name and code for name, code in wanted) or not _active(row):
            return None
        found = self._part_records(sorted(wanted, key=_part_rank), menus_by_group)
        if not found:
            return None
        group = str(found[0][1].get("parent_code") or "")
        described = []
        for name, record in found:
            part_attrs = _attributes(record)
            described.append({"name": name, "menu_id": str(record.get("reference_code")),
                              "label": str(record.get("reference_label") or ""),
                              "price": _number(record.get("price")),
                              "noItem": int(_number(part_attrs.get("noItem")) or 0) or None,
                              "deliveryFee": _number(part_attrs.get("deliveryFee"))})
        items = [p["noItem"] for p in described]
        fees = [p["deliveryFee"] for p in described if p["deliveryFee"]]
        extra = {"minPax": attrs.get("minPax"), PARTS_ATTRIBUTE: described}
        if all(items):
            extra["noItem"] = sum(items)
        if fees:
            extra["deliveryFee"] = sum(fees)
        name = str(row.get("reference_label") or row.get("reference_code") or "")
        menu = {key: row.get(key) for key in row}
        menu.update(reference_domain="MENU", parent_code=group, reference_label=name, active_flag=1,
                    is_public=1 if _public(row) and all(_public(r) for _, r in found) else 0,
                    extra_attributes=json.dumps(extra))
        if "reference_label_2" in row:  # the customer name: the catalogue's own, else the package's name
            menu["reference_label_2"] = str(row.get("reference_label_2") or "").strip() or name
        return menu

    # -- the repository calls MenuService makes ----------------------------------------------------------------
    def list_active_menus(self, menu_group_code: str) -> list[dict[str, Any]]:
        menus = self._base.list_active_menus(menu_group_code)
        packages, part_of = self._packages()
        if not packages:
            return menus
        group = _code(menu_group_code)
        offered = [m for m in menus if _code(m.get("reference_code")) not in part_of]
        added = [dict(p) for p in packages.values() if _code(p.get("parent_code")) == group]
        return offered + sorted(added, key=lambda m: str(m.get("reference_label") or ""))

    def list_active_dishes(self, menu_code: str, menu_group_code: str | None = None) -> list[dict[str, Any]]:
        packages, _ = self._packages()
        package = packages.get(_code(menu_code))
        if package is None:
            return self._base.list_active_dishes(menu_code, menu_group_code)
        if menu_group_code is not None and _code(menu_group_code) != _code(package.get("parent_code")):
            return []
        return self._package_dishes(package)

    def _package_dishes(self, package: Mapping[str, Any]) -> list[dict[str, Any]]:
        dishes = []
        code = str(package.get("reference_code"))
        for order, part in enumerate(parts(package)):
            for dish in self._base.list_active_dishes(part["menu_id"], package.get("parent_code")):
                dishes.append({**dish, "parent_code": f"{code}{_SEPARATOR}{part['menu_id']}", PART_KEY: part["name"],
                               PART_ORDER_KEY: order, PART_LIMIT_KEY: part.get("noItem")})
        return dishes

    def _dishes_for_group(self, menu_group_code: str) -> list[dict[str, Any]]:
        dishes = self._base.list_active_dishes_for_group(menu_group_code)
        packages, _ = self._packages()
        group = _code(menu_group_code)
        for package in packages.values():
            if _code(package.get("parent_code")) == group:
                dishes = dishes + [{**d, "parent_code": package["reference_code"]}
                                   for d in self._package_dishes(package)]
        return dishes

    def get_record(self, reference_domain: str, reference_code: str, parent_code: str) -> dict[str, Any] | None:
        if reference_domain == "MENU":
            package = self._packages()[0].get(_code(reference_code))
            if package is not None and _code(package.get("parent_code")) == _code(parent_code):
                return dict(package)
        return self._base.get_record(reference_domain, reference_code, parent_code)


_PART_ORDER = ("MORNING", "LUNCH", "AFTERNOON")


def _part_rank(part: tuple[str, str]) -> int:
    """Morning Break, Lunch, Afternoon Break: the order of the day (the catalogue lists them A–Z)."""
    name = part[0].upper()
    return next((i for i, word in enumerate(_PART_ORDER) if word in name), len(_PART_ORDER))
