"""The ``/cso`` routes the booking system's Live Chat page calls. Answers carry the session id, never the customer's number.

| Method | Path | What it does |
|--------|------|--------------|
| GET  | /cso/queue | chats waiting for a CSO, and mine |
| POST | /cso/chats/{session_id}/claim | take a waiting chat (the agent stops answering in it) |
| GET  | /cso/chats/{session_id}/summary | why the CSO was called, the order so far, the conversation |
| POST | /cso/chats/{session_id}/message | the CSO's message to the customer |
| POST | /cso/chats/{session_id}/release | back to the queue |
| POST | /cso/chats/{session_id}/transfer | to another CSO |
| POST | /cso/chats/{session_id}/handback | back to the agent |
| POST | /cso/availability | available / standby / offline |
| GET  | /cso/chats/{session_id}/catalogue | our public menus: groups, a group's menus, or ?q= by name |
| POST | /cso/chats/{session_id}/present | menu cards to the customer; their tap goes into the order |
| POST | /cso/chats/{session_id}/order | change one order detail, through the agent's checks |
| POST | /cso/chats/{session_id}/confirm | confirm the order on the customer's behalf |
"""

from __future__ import annotations

import os
import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from menu_agent.channels.whatsapp.cso import CsoDesk, CsoError
from menu_agent.domain.access import CSO_ROLE, ActorContext

# The same server-to-server boundary as (app.py ``resolve_request_actor``)
WEB_KEY_SETTING, WEB_KEY_HEADER = "MENU_AGENT_WEB_KEY", "X-Menu-Agent-Key"
USER_ID_HEADER, USER_NAME_HEADER, USER_ROLE_HEADER = "X-User-Id", "X-User-Name", "X-User-Role"
STATUS = {"not_found": 404, "not_waiting": 409, "not_yours": 409, "unavailable": 409, "at_capacity": 409,
          "unknown_agent": 409, "unreachable": 409, "not_sent": 502, "bad_request": 422,
          "rejected": 422, "not_ready": 409}


def require_cso(request: Request) -> ActorContext:
    """The verified CSO making the call (fails closed: 401 without the shared key, 403 without a CSO)."""
    expected = os.getenv(WEB_KEY_SETTING, "").strip()
    supplied = (request.headers.get(WEB_KEY_HEADER) or "").strip()
    if not expected or not supplied or not secrets.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="A valid key is required.")
    user_id = (request.headers.get(USER_ID_HEADER) or "").strip()
    role = (request.headers.get(USER_ROLE_HEADER) or "").strip().lower().replace(" ", "_")
    if not user_id or role != CSO_ROLE:
        raise HTTPException(status_code=403, detail="Only a CSO can use Live Chat.")
    name = " ".join((request.headers.get(USER_NAME_HEADER) or "").split())[:120] or None
    return ActorContext.verified_cso(user_id[:64], name=name)


CsoActor = Annotated[ActorContext, Depends(require_cso)]


class MessageRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)


class TransferRequest(BaseModel):
    to_actor_id: str = Field(..., min_length=1, max_length=64)


class AvailabilityRequest(BaseModel):
    availability: str = Field(..., description="available / standby / offline")


class MenuChoice(BaseModel):
    group: str = Field(..., min_length=1, max_length=100, description="the menu group's code (from /catalogue)")
    menu: str = Field(..., min_length=1, max_length=100, description="the menu's code (from /catalogue)")


class PresentRequest(BaseModel):
    menus: list[MenuChoice] = Field(..., min_length=1, max_length=10)
    note: str | None = Field(None, max_length=1000, description="the text above the cards (a default when empty)")


class EditRequest(BaseModel):
    field: str = Field(..., min_length=1, max_length=60, description="an order detail, e.g. event_date, packs_count")
    value: str = Field(..., min_length=1, max_length=500, description="its new value, as a customer would type it")


def create_router(desk: CsoDesk) -> APIRouter:
    router = APIRouter(prefix="/cso", tags=["cso"])

    def run(action: Any, *args: Any) -> Any:
        try:
            return action(*args)
        except CsoError as error:
            raise HTTPException(status_code=STATUS.get(error.code, 409),
                                detail={"code": error.code, "message": str(error)}) from error

    @router.get("/queue")
    def queue(actor: CsoActor) -> dict[str, Any]:
        return run(desk.queue, actor)

    @router.post("/chats/{session_id}/claim")
    def claim(session_id: str, actor: CsoActor) -> dict[str, Any]:
        return run(desk.claim, session_id, actor)

    @router.get("/chats/{session_id}/summary")
    def summary(session_id: str, actor: CsoActor) -> dict[str, Any]:
        return run(desk.summary, session_id, actor)

    @router.post("/chats/{session_id}/message")
    def message(session_id: str, body: MessageRequest, actor: CsoActor) -> dict[str, Any]:
        return run(desk.message, session_id, actor, body.text)

    @router.post("/chats/{session_id}/release")
    def release(session_id: str, actor: CsoActor) -> dict[str, Any]:
        return run(desk.release, session_id, actor)

    @router.post("/chats/{session_id}/transfer")
    def transfer(session_id: str, body: TransferRequest,
                 actor: CsoActor) -> dict[str, Any]:
        return run(desk.transfer, session_id, actor, body.to_actor_id)

    @router.post("/chats/{session_id}/handback")
    def handback(session_id: str, actor: CsoActor) -> dict[str, Any]:
        return run(desk.handback, session_id, actor)

    @router.post("/availability")
    def availability(body: AvailabilityRequest, actor: CsoActor) -> dict[str, Any]:
        return run(desk.set_availability, actor, body.availability)

    @router.get("/chats/{session_id}/catalogue")
    def catalogue(session_id: str, actor: CsoActor, group: str | None = None, q: str | None = None) -> dict[str, Any]:
        return run(desk.catalogue, session_id, actor, group, q)

    @router.post("/chats/{session_id}/present")
    def present(session_id: str, body: PresentRequest, actor: CsoActor) -> dict[str, Any]:
        return run(desk.present, session_id, actor, [m.model_dump() for m in body.menus], body.note)

    @router.post("/chats/{session_id}/order")
    def order(session_id: str, body: EditRequest, actor: CsoActor) -> dict[str, Any]:
        return run(desk.edit, session_id, actor, body.field, body.value)

    @router.post("/chats/{session_id}/confirm")
    def confirm(session_id: str, actor: CsoActor) -> dict[str, Any]:
        return run(desk.confirm, session_id, actor)

    return router
