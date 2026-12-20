"""The ``/match/menu`` route: accept a batch, match asynchronously, deliver via callback.

Flow (async design):

1. Authenticate the shared key, validate the batch.
2. Return ``202 Accepted`` immediately with a ``request_id`` so the caller never waits.
3. In the background, run matching and POST the result (success or failure) to the
   caller's callback endpoint.

Stateless: no session, no cookie. Mounted only when the API key is configured.
"""

from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException

from . import config
from .auth import require_api_key
from .callback import post_results
from .models import AcceptedResponse, CallbackPayload, MatchItem, MatchRequest
from .service import MenuMatchService

logger = logging.getLogger(__name__)


def _dump(payload: CallbackPayload) -> dict:
    """pydantic payload as a plain dict (v2 ``model_dump``, with a v1 fallback)."""
    return payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()


def _process(service: MenuMatchService, request_id: str, items: list[MatchItem]) -> None:
    """Run matching and deliver the result to the callback. Runs off the request path."""
    try:
        results = service.match_all(items)
        payload = CallbackPayload(request_id=request_id, status="completed", results=results)
    except Exception as error:
        logger.exception("match_batch_failed request_id=%s", request_id)
        payload = CallbackPayload(request_id=request_id, status="failed", error=type(error).__name__)
    post_results(_dump(payload))


def create_router(catalogue_repository, retriever=None) -> APIRouter:
    """Build the matching router over the given catalogue repository and (optional) retriever."""
    router = APIRouter(prefix="/match", tags=["match"])
    service = MenuMatchService(catalogue_repository, retriever)

    @router.post(
        "/menu",
        response_model=AcceptedResponse,
        status_code=202,
        dependencies=[Depends(require_api_key)],
    )
    def match_menu(request: MatchRequest, background: BackgroundTasks) -> AcceptedResponse:
        if not request.items:
            raise HTTPException(status_code=422, detail="At least one item is required.")
        limit = config.max_items()
        if len(request.items) > limit:
            raise HTTPException(status_code=413, detail=f"Too many items (max {limit}).")
        request_id = (request.request_id or "").strip() or ("match-" + secrets.token_hex(8))
        background.add_task(_process, service, request_id, list(request.items))
        logger.info("match_accepted request_id=%s items=%s", request_id, len(request.items))
        return AcceptedResponse(request_id=request_id, item_count=len(request.items))

    return router
