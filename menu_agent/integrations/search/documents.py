"""Turn ``dev_erp_reference`` rows into search entries (pure functions, no I/O).

Every row becomes one entry, public or private, active or not. Metadata keeps the SQLite column
names; only three fields are derived, because a store cannot look at a record's parents:
``customer_visible``, ``sales_visible`` and ``menu_group_code``.

The text of a customer-visible record lists only customer-visible children, so a customer's
search can never match on something private. Sales managers reach those children by their own
entries. ``dish_category`` and ``minPax`` come from the same helpers the recommendation rules use.

Names: ``reference_label`` is the catalogue's customer name (label 2, else the label) and
``source_label`` the original. An entry's own line carries both, so a search finds either wording; lists of
children use the name shown only.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

from langchain_core.documents import Document

from menu_agent.domain import recommendation as recs

MENU_GROUP, MENU, DISH = "MENU_GROUP", "MENU", "PACKAGE_DISH"
_DOMAIN_ORDER = {MENU_GROUP: 0, MENU: 1, DISH: 2}
MAX_CHILD_CHARACTERS = {MENU_GROUP: 1500, MENU: 3000}
NOT_IN_MENU_TEXT = "DK"  # drinks repeat across most menus and say nothing about the food

_SHORT_PREFIX = re.compile(r"^\((?!v\))[a-z0-9 ]{1,5}\)\s*", re.IGNORECASE)  # "(BQA) ", kept: "(V)"
_VEGETARIAN_MARK = re.compile(r"\(\s*v\s*\)", re.IGNORECASE)
_CONTAINER_NOTE = re.compile(r"\(\s*cambro\s*\)", re.IGNORECASE)


class Access(NamedTuple):
    customer: bool
    sales: bool


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _active(row: Mapping[str, Any], name: str = "active_flag") -> bool:
    return str(row.get(name)).strip().lower() in {"1", "true", "yes", "active"}


def clean_label(label: Any) -> str:
    """Readable search text; the original stays in ``reference_label``."""
    text = _SHORT_PREFIX.sub("", _text(label).replace("_", " "))
    text = _VEGETARIAN_MARK.sub("vegetarian", _CONTAINER_NOTE.sub("", text))
    return _text(text)


def names_of(row: Mapping[str, Any]) -> str:
    """The name shown, then the original and label 2 when they differ: "A / B"."""
    found: list[str] = []
    for name in (clean_label(row.get("reference_label")), clean_label(row.get("source_label")),
                 clean_label(row.get("reference_label_2"))):
        if name and name.lower() not in {n.lower() for n in found}:
            found.append(name)
    return " / ".join(found)


def entry_id(row: Mapping[str, Any]) -> str:
    """Stable ID from the table's primary key, safe for Chroma and Azure AI Search alike."""
    key = json.dumps([_text(row.get(k)) for k in ("reference_domain", "reference_code", "parent_code")])
    return "cat-" + hashlib.sha256(key.encode("utf-8")).hexdigest()


def fingerprint(document: Document) -> str:
    """Changes when the entry changes, so unchanged rows are skipped on the next run."""
    payload = json.dumps([document.page_content, document.metadata], sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _joined(names: Iterable[str], limit: int) -> str:
    text = ""
    for name in names:
        addition = f"{', ' if text else ''}{name}"
        if len(text) + len(addition) > limit:
            break
        text += addition
    return text


def _group_name(group: Mapping[str, Any] | None) -> str:
    if group is None:
        return ""
    # Both, because some labels say little: CORPORATE is labelled "entry".
    names = {clean_label(group.get("reference_code")).lower(): clean_label(group.get("reference_code")),
             clean_label(group.get("reference_label")).lower(): clean_label(group.get("reference_label"))}
    return " ".join(names.values())


def build_documents(rows: Iterable[Mapping[str, Any]]) -> list[Document]:
    """One entry per row: groups, then menus, then the rest."""
    records = sorted(rows, key=lambda row: _DOMAIN_ORDER.get(str(row.get("reference_domain")), 3))
    groups = {r["reference_code"]: r for r in records if r.get("reference_domain") == MENU_GROUP}
    menus = {r["reference_code"]: r for r in records if r.get("reference_domain") == MENU}

    def own(row: Mapping[str, Any]) -> Access:
        active = _active(row)
        return Access(active and _active(row, "is_public"), active)

    group_access = {code: own(row) for code, row in groups.items()}

    def menu_access(row: Mapping[str, Any]) -> Access:
        parent = group_access.get(row.get("parent_code"), Access(False, False))
        mine = own(row)
        return Access(mine.customer and parent.customer, mine.sales and parent.sales)

    menu_accesses = {code: menu_access(row) for code, row in menus.items()}

    def access_of(row: Mapping[str, Any]) -> Access:
        domain = row.get("reference_domain")
        if domain == MENU_GROUP:
            return group_access[row["reference_code"]]
        if domain == MENU:
            return menu_accesses[row["reference_code"]]
        mine = own(row)
        if domain == DISH:
            parent = menu_accesses.get(row.get("parent_code"), Access(False, False))
            return Access(mine.customer and parent.customer, mine.sales and parent.sales)
        return mine

    children: dict[tuple[str, Any], list[Mapping[str, Any]]] = defaultdict(list)
    for row in records:
        if row.get("reference_domain") in {MENU, DISH}:
            children[(str(row["reference_domain"]), row.get("parent_code"))].append(row)

    def shown(kids: list[Mapping[str, Any]], access: Access) -> list[Mapping[str, Any]]:
        return [k for k in kids if (access_of(k).customer if access.customer else _active(k))]

    def text_of(row: Mapping[str, Any], access: Access) -> str:
        domain = row.get("reference_domain")
        if domain == MENU_GROUP:
            names = _joined((clean_label(m.get("reference_label"))
                             for m in shown(children[(MENU, row["reference_code"])], access)),
                            MAX_CHILD_CHARACTERS[MENU_GROUP])
            return "\n".join(filter(None, [f"Menu group: {_group_name(row)}", f"Menus: {names}" if names else ""]))
        if domain == MENU:
            food = [d for d in shown(children[(DISH, row["reference_code"])], access)
                    if recs.category(d) not in {None, NOT_IN_MENU_TEXT}]
            names = _joined((clean_label(d.get("reference_label")) for d in food), MAX_CHILD_CHARACTERS[MENU])
            return "\n".join(filter(None, [f"Menu: {names_of(row)}",
                                           f"Menu group: {_group_name(groups.get(row.get('parent_code')))}",
                                           f"Dishes: {names}" if names else ""]))
        kind = recs.CATEGORY_NAMES.get(recs.category(row) or "")
        return " | ".join(filter(None, [names_of(row), kind]))

    def group_code(row: Mapping[str, Any]) -> str:
        domain = row.get("reference_domain")
        if domain == MENU_GROUP:
            return str(row["reference_code"])
        if domain == MENU:
            return str(row.get("parent_code") or "")
        if domain == DISH:
            return str((menus.get(row.get("parent_code")) or {}).get("parent_code") or "")
        return ""

    documents = []
    for row in records:
        access = access_of(row)
        metadata: dict[str, Any] = {
            "reference_domain": str(row.get("reference_domain") or ""),
            "reference_code": str(row.get("reference_code") or ""),
            "reference_label": str(row.get("reference_label") or ""),
            "source_label": str(row.get("source_label") or row.get("reference_label") or ""),
            "parent_code": str(row.get("parent_code") or ""),
            "active_flag": _active(row),
            "is_public": _active(row, "is_public"),
            "customer_visible": access.customer,
            "sales_visible": access.sales,
            "menu_group_code": group_code(row),
        }
        if row.get("reference_domain") == MENU:
            metadata["minPax"] = recs.min_pax(row) or 1  # stores have no empty values; 1 = no minimum
            metadata["noItem"] = recs.item_count(row) or 0  # 0 = pick freely
            price = recs.price(row)
            if price is not None:
                metadata["price"] = price
        elif row.get("reference_domain") == DISH and recs.category(row):
            metadata["dish_category"] = recs.category(row)
        documents.append(Document(id=entry_id(row), page_content=text_of(row, access), metadata=metadata))
    return documents
