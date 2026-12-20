"""Filters in a neutral form, so business code never writes store-specific syntax.

Only what every store can run is allowed: equals, at most, and AND. Each store gets one
translation here: ``to_chroma`` and ``to_odata`` (Azure AI Search).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SearchFilter:
    equals: Mapping[str, Any] = field(default_factory=dict)
    at_most: Mapping[str, float] = field(default_factory=dict)


_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _odata_value(value: Any) -> str:
    if isinstance(value, bool):  # before int: True is an int in Python
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"  # OData escapes a quote by doubling it


def _odata_field(name: str) -> str:
    if not _FIELD_NAME.match(name):
        raise ValueError(f"Not a filterable field name: {name!r}")
    return name


def to_odata(search: SearchFilter) -> str | None:
    """Azure AI Search: the same terms as ``to_chroma``, as ``a eq 'x' and b le 5``."""
    terms = [f"{_odata_field(name)} eq {_odata_value(value)}" for name, value in search.equals.items()]
    terms += [f"{_odata_field(name)} le {_odata_value(value)}" for name, value in search.at_most.items()]
    return " and ".join(terms) or None


def to_chroma(search: SearchFilter) -> dict[str, Any] | None:
    terms: list[dict[str, Any]] = [{name: value} for name, value in search.equals.items()]
    terms += [{name: {"$lte": value}} for name, value in search.at_most.items()]
    if not terms:
        return None
    return terms[0] if len(terms) == 1 else {"$and": terms}
