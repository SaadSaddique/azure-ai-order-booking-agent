"""Typed order draft with an exact round trip to the flat session state dict.

The session state kept by ``ChatService`` (and the saved SQLite/Fabric drafts) is a
flat dict. ``OrderDraft.from_legacy`` / ``to_legacy`` convert losslessly, so saved
drafts load unchanged while the graph works on typed, grouped data. Unknown keys
are preserved in ``extra``.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = 1


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CustomerDetails(_Section):
    order_type: str | None = None
    contact_type: str | None = None
    customer_name: str | None = None
    customer_email: str | None = None
    billing_attention: str | None = None
    billing_phone: str | None = None
    billing_address: str | None = None
    billing_postal_code: str | None = None


class EventDetails(_Section):
    occasion: str | None = None
    event_date: str | None = None
    packs_count: int | str | None = None
    eating_time: str | None = None
    budget_per_pax: str | None = None  # SGD per guest: "20" or "20-25"


class DeliveryDetails(_Section):
    delivery_address: str | None = None
    delivery_postal_code: str | None = None
    delivery_attention: str | None = None
    delivery_phone: str | None = None
    lift_available: bool | None = None
    parking_available: bool | None = None
    setup_required: bool | None = None
    special_instruction: str | None = None


class FulfilmentDetails(_Section):
    delivery_type: str | None = None  # DELIVERY | SELF_COLLECT
    delivery_date: str | None = None  # delivery or collection date
    delivery_time_from: str | None = None
    delivery: DeliveryDetails = Field(default_factory=DeliveryDetails)


class CatalogueSelection(_Section):
    menu_group: str | None = None
    menu_group_record: dict[str, Any] | None = None
    menu: str | None = None
    menu_record: dict[str, Any] | None = None
    dishes: list[dict[str, Any]] = Field(default_factory=list)
    addons: list[dict[str, Any]] = Field(default_factory=list)
    addon_review_requests: list[str] = Field(default_factory=list)
    catalogue_reconfirmation_required: bool = False


class OrderDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = SCHEMA_VERSION
    stage: str = "order_type"
    customer: CustomerDetails = Field(default_factory=CustomerDetails)
    event: EventDetails = Field(default_factory=EventDetails)
    fulfilment: FulfilmentDetails = Field(default_factory=FulfilmentDetails)
    catalogue: CatalogueSelection = Field(default_factory=CatalogueSelection)
    skipped_fields: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_legacy(cls, state: dict[str, Any]) -> OrderDraft:
        remaining = dict(state)
        sections: dict[str, Any] = {}
        for name, model in (("customer", CustomerDetails), ("event", EventDetails), ("catalogue", CatalogueSelection)):
            sections[name] = model(**{key: remaining.pop(key) for key in list(model.model_fields) if key in remaining})
        delivery = DeliveryDetails(
            **{key: remaining.pop(key) for key in list(DeliveryDetails.model_fields) if key in remaining}
        )
        fulfilment = FulfilmentDetails(
            delivery=delivery,
            **{key: remaining.pop(key) for key in ("delivery_type", "delivery_date", "delivery_time_from") if key in remaining},
        )
        return cls(
            stage=remaining.pop("stage", "order_type"),
            fulfilment=fulfilment,
            skipped_fields=list(remaining.pop("skipped_fields", []) or []),
            missing_fields=list(remaining.pop("missing_fields", []) or []),
            extra=remaining,
            **sections,
        )

    def to_legacy(self) -> dict[str, Any]:
        state: dict[str, Any] = {"stage": self.stage}
        state.update(self.customer.model_dump())
        state.update(self.event.model_dump())
        state.update(self.fulfilment.model_dump(exclude={"delivery"}))
        state.update(self.fulfilment.delivery.model_dump())
        state.update(self.catalogue.model_dump())
        state["skipped_fields"] = list(self.skipped_fields)
        state["missing_fields"] = list(self.missing_fields)
        state.update(self.extra)
        return state
