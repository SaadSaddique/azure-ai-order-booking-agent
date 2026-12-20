"""The ``/parse/address`` route: split one address into its parts and return them.

Synchronous, unlike ``/match/menu``: parsing is pure text work, so there is nothing
to run in the background.

Stateless: no session, no cookie. Mounted only when the shared API key is configured.
"""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException

from menu_agent.api.matching.auth import require_api_key
from menu_agent.domain.validation.billing_information import split_address

from .models import ParseAddressRequest, ParseAddressResponse


def create_router() -> APIRouter:
    """Build the address parsing router."""
    router = APIRouter(prefix="/parse", tags=["parse"])

    @router.post(
        "/address",
        response_model=ParseAddressResponse,
        dependencies=[Depends(require_api_key)],
    )
    def parse_address(request: ParseAddressRequest) -> ParseAddressResponse:
        if not request.address.strip():
            raise HTTPException(status_code=422, detail="An address is required.")
        parts = split_address(request.address)
        return ParseAddressResponse(**asdict(parts), line=parts.line or None)

    return router
