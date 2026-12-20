"""Request and response contracts for the catalogue matching API.

The shapes the booking system sees. Kept deliberately small: the caller sends
named items tagged with their catalogue level, and receives, per item, whether it
matched, the ``reference_code`` when it did, a 0-100 confidence, and "did you mean"
suggestions when it did not.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

#: The catalogue levels an item can be matched at, mapped to ``reference_domain`` in the service.
Level = Literal["group", "menu", "dish", "addon"]


class MatchItem(BaseModel):
    """One catalogue item to check, as it arrived in the order (a name, not a code)."""

    name: str = Field(..., min_length=1, description="The item text as received, e.g. a dish name.")
    level: Level = Field(..., description="Which catalogue level to match against.")
    parent_code: str | None = Field(
        default=None,
        description="Optional scoping code: the menu code for a dish; for an add-on the menu group code "
                    "or the menu code (we resolve the menu's group). Sharpens the match and resolves "
                    "same-code items; the name is always verified regardless.",
    )
    ref: str | None = Field(
        default=None,
        description="The caller's own id for this item; echoed back so async results map home.",
    )


class MatchRequest(BaseModel):
    """A batch of items from one order."""

    items: list[MatchItem] = Field(..., description="The items to match; must not be empty.")
    request_id: str | None = Field(
        default=None,
        description="The caller's correlation id; generated and returned when omitted.",
    )


class Suggestion(BaseModel):
    """A catalogue candidate for an item that did not match exactly."""

    reference_code: str
    label: str
    parent_code: str | None = Field(default=None, description="The candidate's parent code (composite identity).")
    confidence: int | None = Field(default=None, description="0-100, or null when the scale is unknown.")
    price: float | None = Field(
        default=None,
        description="The candidate's catalogue price, so the caller can disambiguate same-named records "
                    "by price; null when the catalogue has no price for it.",
    )


class MatchResult(BaseModel):
    """The verdict for one item."""

    ref: str | None = None
    name: str
    level: Level
    matched: bool
    reference_code: str | None = Field(default=None, description="The approved code when matched.")
    parent_code: str | None = Field(default=None, description="The matched record's parent code (composite identity).")
    confidence: int | None = Field(default=None, description="0-100; 100 for an exact match.")
    status: Literal["approved", "not_found", "ambiguous", "error"]
    method: Literal["exact", "vector"] | None = Field(
        default=None, description="How it was resolved, when it was.",
    )
    note: str | None = Field(
        default=None, description="A qualifier, e.g. the name exists under a different menu.",
    )
    suggestions: list[Suggestion] = Field(default_factory=list)
    candidates: list[Suggestion] = Field(
        default_factory=list,
        description="When status is 'ambiguous': every approved record the name resolved to "
                    "(each with its own reference_code and parent_code). The caller disambiguates; "
                    "empty for every other status.",
    )


class AcceptedResponse(BaseModel):
    """The immediate reply: the work was accepted and will be delivered to the callback."""

    request_id: str
    status: Literal["accepted"] = "accepted"
    item_count: int


class CallbackPayload(BaseModel):
    """What we POST to the caller's callback once matching has run (or failed)."""

    request_id: str
    status: Literal["completed", "failed"]
    results: list[MatchResult] = Field(default_factory=list)
    error: str | None = Field(default=None, description="A failure category when status is failed.")
