"""The single readiness authority.

Review, confirmation, routing and the UI projection all ask this module.
Required fields come from ``field_specs`` (state-aware policy); format checks
reuse the ``final_validation_problems``; calendar and cross-field rules
come from ``validators``. ``services.confirmation`` uses ``missing_for_confirmation``
before any booking write.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from menu_agent.services.submission import final_validation_problems, order_revision

from . import validators
from .field_specs import FIELD_SPECS, is_required

# Labels kept identical to the legacy confirmation check.
_LABELS = {
    "order_type": "order type", "contact_type": "contact type", "customer_name": "customer name",
    "customer_email": "customer email", "event_date": "event date", "packs_count": "guest count",
    "delivery_type": "delivery type", "delivery_time_from": "delivery start time",
    "delivery_address": "delivery address", "delivery_postal_code": "delivery postal code",
}
_ORDER = ("order_type", "contact_type", "customer_name", "customer_email", "event_date", "packs_count",
          "billing_attention", "billing_address", "billing_postal_code", "delivery_type")
FULFILMENT_FIELDS = ("delivery_type", "delivery_date", "delivery_time_from", "delivery_address",
                     "delivery_postal_code", "delivery_attention", "delivery_phone")


def _present(value: Any) -> bool:
    return not (value is None or (isinstance(value, str) and not value.strip()))


def _label(name: str, state: Mapping[str, Any]) -> str:
    if name == "delivery_time_from" and state.get("delivery_type") == "SELF_COLLECT":
        return "collection time"
    return _LABELS.get(name) or next(s.label.lower() for s in FIELD_SPECS if s.name == name)


def missing_required_fields(state: Mapping[str, Any]) -> list[str]:
    """Field names that are required now (policy-aware) and have no value."""
    return [spec.name for spec in FIELD_SPECS if is_required(spec.name, state) and not _present(state.get(spec.name))]


def missing_for_confirmation(state: Mapping[str, Any]) -> list[str]:
    """Customer-safe labels of everything still missing for review/confirmation."""
    missing_fields = missing_required_fields(state)
    ordered = [n for n in _ORDER if n in missing_fields] + [n for n in missing_fields if n not in _ORDER]
    labels = [_label(name, state) for name in ordered if name not in {"delivery_time_from", "delivery_address",
                                                                       "delivery_postal_code"}]
    labels += ["menu group"] if not _present(state.get("menu_group")) else []
    labels += ["menu"] if not _present(state.get("menu")) else []
    labels += [_label(name, state) for name in ("delivery_time_from", "delivery_address", "delivery_postal_code")
               if name in missing_fields]
    return labels


@dataclass(frozen=True)
class Readiness:
    missing: tuple[str, ...]
    problems: tuple[str, ...]
    intake_complete: bool = True
    fulfilment_complete: bool = True
    catalogue_complete: bool = True
    review_current: bool = False

    @property
    def ready(self) -> bool:
        """Reviewable: everything required is present and valid."""
        return not self.missing and not self.problems

    @property
    def confirmable(self) -> bool:
        return self.ready and self.review_current

    def summary(self) -> dict[str, Any]:
        """Display-only projection for the UI (the UI never decides readiness)."""
        return {
            "intake_complete": self.intake_complete,
            "fulfilment_complete": self.fulfilment_complete,
            "catalogue_complete": self.catalogue_complete,
            "can_review": self.ready,
            "review_current": self.review_current,
            "can_confirm": self.confirmable,
            "missing": list(self.missing),
            "problems": list(self.problems),
        }


def readiness(state: Mapping[str, Any]) -> Readiness:
    missing = tuple(missing_for_confirmation(state))
    rule_problems = tuple(message for _, message in validators.cross_field_problems(state))
    problems = rule_problems + (() if missing else tuple(final_validation_problems(state)))
    required = set(missing_required_fields(state))
    reviewed = state.get("review_version")
    return Readiness(
        missing=missing,
        problems=tuple(dict.fromkeys(problems)),
        intake_complete=not (required - set(FULFILMENT_FIELDS)),
        fulfilment_complete=not (required & set(FULFILMENT_FIELDS)),
        catalogue_complete=_present(state.get("menu_group")) and _present(state.get("menu"))
        and bool(state.get("dishes_finished") or state.get("stage") == "complete"),
        review_current=bool(reviewed) and reviewed == order_revision(state),
    )
