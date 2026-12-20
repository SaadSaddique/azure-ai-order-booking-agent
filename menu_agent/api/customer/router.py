"""The ``POST /match/customer`` route: find existing ERP customers for the booking system.

Synchronous (one request, one ranked list back; no callback), like ``/parse/address``. It reuses the
matching API's shared ``X-API-Key``. The ranking is the Menu Agent's own
(``services.customer_lookup`` + ``domain.customer_matching``), so a match here agrees with what the
conversation engine would pick.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException

from menu_agent.api.matching.auth import require_api_key
from menu_agent.integrations.erp.client import ErpUnavailable
from menu_agent.services.customer_lookup import CustomerLookupService

from .models import (
    CustomerLookupRequest,
    CustomerLookupResponse,
    CustomerMatchModel,
    CustomerRecord,
)

logger = logging.getLogger(__name__)


def create_router(service: CustomerLookupService | None) -> APIRouter:
    """Build the customer-lookup router. ``service`` is None when ERP is unconfigured (→ 503)."""
    router = APIRouter(prefix="/match", tags=["match"])

    @router.post(
        "/customer",
        response_model=CustomerLookupResponse,
        dependencies=[Depends(require_api_key)],
    )
    def match_customer(request: CustomerLookupRequest) -> CustomerLookupResponse:
        name, email = (request.name or "").strip(), (request.email or "").strip()
        if not name and not email:
            raise HTTPException(status_code=422, detail="At least one of name or email is required.")
        if service is None:
            raise HTTPException(status_code=503, detail="Customer lookup is not configured.")
        try:
            result = service.lookup(name, email, request.contact_type)
        except ErpUnavailable as error:
            logger.warning("customer_lookup_unavailable reason=%s", str(error)[:80])
            raise HTTPException(status_code=503, detail="Customer lookup is temporarily unavailable.") from error
        logger.info("customer_lookup request_id=%s status=%s matches=%s",
                    str(request.request_id or "")[:64], result.status, len(result.matches))
        return CustomerLookupResponse(
            request_id=request.request_id,
            status=result.status,
            message=result.message,
            results=[
                CustomerMatchModel(
                    cust_id=match.cust_id, cust_name=match.cust_name, cust_email=match.cust_email,
                    contact_type=match.contact_type, confidence=match.confidence, matched_on=match.matched_on,
                    customer=CustomerRecord(**match.record),
                )
                for match in result.matches
            ],
        )

    return router
