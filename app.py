"""FastAPI entry point for the Menu Agent."""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from menu_agent.api.cso import (
    create_router as create_cso_router,
)
from menu_agent.api.customer import (
    create_router as create_customer_router,
)
from menu_agent.api.facade import (
    configure_understanding_model,
    run_conversation_turn,
)
from menu_agent.api.matching import (
    create_router as create_matching_router,
)
from menu_agent.api.matching import (
    enabled as matching_enabled,
)
from menu_agent.api.parsing import (
    create_router as create_parsing_router,
)
from menu_agent.channels.live_call import CallAgents

try:  # the Voice Agent package (separate folder): phone calls are mounted only when it is installed
    from voice_agent.transports.twilio import create_router as create_twilio_router
except ImportError:
    create_twilio_router = None
from menu_agent.channels.whatsapp.cso import enabled as cso_enabled
from menu_agent.channels.whatsapp.webhook import (
    WhatsAppConversation,
)
from menu_agent.channels.whatsapp.webhook import (
    create_router as create_whatsapp_router,
)
from menu_agent.config.settings import (
    recommendation_reasoning_effort,
    understanding_model_enabled,
    understanding_reasoning_effort,
    vector_catalogue_enabled,
)
from menu_agent.domain.access import ActorContext, SessionAccessError
from menu_agent.integrations.booking_handoff import BookingHandoff, HandoffRetrier
from menu_agent.integrations.fabric.catalogue_repository import CatalogueRepository
from menu_agent.integrations.fabric.customer_store import FabricCustomerSessionStore
from menu_agent.integrations.fabric.menu_agent_store import MenuAgentStore
from menu_agent.integrations.llm.azure_openai import AzureOpenAIService
from menu_agent.integrations.llm.menu_recommender import (
    AzureMenuRecommender,
    configure_menu_recommender,
)
from menu_agent.integrations.llm.understanding_model import AzureUnderstandingModel
from menu_agent.integrations.onemap import OneMap
from menu_agent.integrations.search.catalogue_search import configure_vector_catalogue
from menu_agent.integrations.search.refresh import DailyIndexRefresh, refresh_time
from menu_agent.integrations.storage.catalogue_snapshot import CatalogueSnapshot
from menu_agent.integrations.storage.catalogue_snapshot import (
    refresh_hours as catalogue_refresh_hours,
)
from menu_agent.integrations.storage.draft_store import DraftStore
from menu_agent.integrations.storage.sqlite_backend import (
    SqliteBookingWriter,
    SqliteCatalogueRepository,
    SqliteCustomerSessionStore,
    SqliteMenuAgentStore,
    fabric_backend_enabled,
    initialize,
    sqlite_backend_enabled,
    sqlite_path,
)
from menu_agent.integrations.storage.synthetic_catalogue import (
    SyntheticCatalogueRepository,
    synthetic_catalogue_enabled,
)
from menu_agent.integrations.erp import ErpCustomerLookupClient
from menu_agent.presentation.replies import MOVED_TO_NEW_ORDER
from menu_agent.services.chat_service import ChatService
from menu_agent.services.customer_lookup import CustomerLookupService
from menu_agent.services.menu_service import MenuService
from menu_agent.services.submission import LocalSubmissionStateStore

BASE_DIR = Path(__file__).resolve().parent
# The project .env is the application configuration for this process. Override
# any stale shell value so a previous false flag cannot disable persistence.
load_dotenv(BASE_DIR / ".env", override=True)

LOCAL_DB: Path | None = None
CATALOGUE_SNAPSHOT: CatalogueSnapshot | None = None
# MENU_AGENT_STORAGE_BACKEND=fabric: catalogue, sessions, drafts and customers on Fabric;
# the SQLite file (MENU_AGENT_SQLITE_PATH) keeps only the order bookkeeping (MA- numbers, confirm-once, hand-off queue).
FABRIC_LIVE = fabric_backend_enabled()
if FABRIC_LIVE:
    LOCAL_DB = sqlite_path(BASE_DIR)
    initialize(LOCAL_DB)
if sqlite_backend_enabled():
    # Local development without Fabric: catalogue, booking input and bookings in one SQLite file.
    LOCAL_DB = sqlite_path(BASE_DIR)
    initialize(LOCAL_DB)
    catalogue_repository = SqliteCatalogueRepository(LOCAL_DB)
    CATALOGUE_SOURCE = f"local SQLite dev_erp_reference ({LOCAL_DB.name}, DEV only)"
    logging.getLogger(__name__).warning("Local SQLite backend enabled: DEV testing only, no Fabric.")
elif synthetic_catalogue_enabled():
    # DEV-only manual UI testing when Fabric is unreachable (off by default).
    catalogue_repository = SyntheticCatalogueRepository()
    CATALOGUE_SOURCE = "synthetic test catalogue (MENU_AGENT_SYNTHETIC_CATALOGUE, DEV only)"
    logging.getLogger(__name__).warning("Synthetic catalogue enabled: DEV testing only, not a source of truth.")
else:
    try:
        catalogue_repository = CatalogueRepository()
        catalogue_repository.fabric_repository.test_connection()
        # the catalogue is read from Fabric at start-up and every
        # MENU_AGENT_CATALOGUE_REFRESH_HOURS (default 6) into a local file; conversations read only that file.
        if hasattr(catalogue_repository, "list_all_for_index"):  # a source that can give the whole table
            CATALOGUE_SNAPSHOT = CatalogueSnapshot(catalogue_repository, BASE_DIR / "data" / "catalogue")
            CATALOGUE_SNAPSHOT.refresh()
            CATALOGUE_SNAPSHOT.remove_old_files()
            CATALOGUE_SNAPSHOT.start(catalogue_refresh_hours())
            catalogue_repository = CATALOGUE_SNAPSHOT
    except Exception as error:
        raise RuntimeError(
            "Microsoft Fabric DEV catalogue repository is unavailable; the application "
            "cannot start without its authoritative catalogue."
        ) from error
    CATALOGUE_SOURCE = "Microsoft Fabric dbo.stg_erp_reference"

menu_service = MenuService(catalogue_repository=catalogue_repository)
VECTOR_STORE_COUNT: int | None = None
VECTOR_STORE_ERROR = "not initialized at startup"
# Retriever shared with the catalogue matching API (set when the vector store opens).
MATCHING_RETRIEVER = None

response_service = AzureOpenAIService()
# MENU_AGENT_DRAFTS_DB (optional): a scratch draft database for local UI checks; default unchanged.
draft_store = DraftStore(Path(os.getenv("MENU_AGENT_DRAFTS_DB", "").strip() or BASE_DIR / "data" / "chat_drafts_and_sessions.db"))
local_writer = SqliteBookingWriter(LOCAL_DB) if LOCAL_DB else None
chat_service = ChatService(
    menu_service,
    draft_store,
    submission_store=LocalSubmissionStateStore(LOCAL_DB) if LOCAL_DB else None,
    submission_writer=local_writer,
    submission_reconciler=local_writer.reconcile if local_writer else None,
)
if FABRIC_LIVE:
    # Every turn and every customer straight into Fabric's stg_menu_agent_session / _draft / _customer.
    chat_service.fabric_store = MenuAgentStore()
    chat_service.fabric_draft_persistence_enabled = True
    chat_service.customer_store = FabricCustomerSessionStore()
elif LOCAL_DB:
    # Session/draft checkpoints go to the local stg_menu_agent_session/_draft tables.
    chat_service.fabric_store = SqliteMenuAgentStore(LOCAL_DB)
    chat_service.fabric_draft_persistence_enabled = True
    # Customer IDs and resuming an unfinished order: stg_menu_agent_customer + stg_menu_agent_session.
    chat_service.customer_store = SqliteCustomerSessionStore(LOCAL_DB)
# Booking hand-off: confirmed orders are sent as JSON to the booking system's intake API
# (menu_agent/integrations/booking_handoff/). HANDOFF_ENABLED not "true" (default) records the order but sends nothing.
chat_service.booking_handoff = BookingHandoff.from_env(LOCAL_DB.parent if LOCAL_DB else None)
# orders that failed to reach the booking system for a passing reason are sent again every
# 5 minutes for an hour (also those a restart cut off while sending). Shown by /health.
HANDOFF_RETRY = HandoffRetrier(chat_service.booking_handoff)
HANDOFF_RETRY.start()
# Customer lookup: find an existing ERP customer (by name/email) to attach an order
# to. The same service backs the /match/customer endpoint and the conversation engine; None when ERP_API_URI /
# ERP_API_KEY are unset, so the endpoint answers 503 and internal callers fall back as before.
_customer_lookup_client = ErpCustomerLookupClient.from_env()
customer_lookup_service = CustomerLookupService(_customer_lookup_client) if _customer_lookup_client else None
chat_service.customer_lookup = customer_lookup_service
# a postal code (or a WhatsApp location) at the address question is looked up with OneMap
# (menu_agent/integrations/onemap.py) when ONEMAP_EMAIL and ONEMAP_PASSWORD are set; otherwise addresses are typed.
chat_service.address_lookup = OneMap.from_env(BASE_DIR / "data")
# Runtime LangGraph trace: <repo>/audit/runtime-runs/<run_id>/ (trace.json, summary.md, graph.mmd)
chat_service._trace_root = BASE_DIR.parent / "audit" / "runtime-runs"
# Structured understanding: one typed LLM proposal per turn; Python validates and decides.
# MENU_AGENT_UNDERSTANDING_MODEL=off (optional): offline local checks use the labelled
# fallback interpreter instead of Azure. Default: on.
# MENU_AGENT_UNDERSTANDING_EFFORT: low by default. MENU_AGENT_REASONING_EFFORT: recommendations, medium by default.
if understanding_model_enabled():
    configure_understanding_model(
        chat_service,
        AzureUnderstandingModel(response_service.client, response_service.deployment,
                                reasoning_effort=understanding_reasoning_effort()),
    )
    # Menu recommendations: the model picks up to 3 menus of the chosen group.
    configure_menu_recommender(
        AzureMenuRecommender(response_service.client, response_service.deployment,
                             reasoning_effort=recommendation_reasoning_effort())
    )
    # Catalogue vector store: optional, the agent works the same without it.
    if vector_catalogue_enabled():
        try:
            from menu_agent.integrations.search.retriever import (
                open_catalogue_retriever,
            )

            catalogue_retriever, VECTOR_STORE_COUNT = open_catalogue_retriever()
            configure_vector_catalogue(catalogue_retriever if VECTOR_STORE_COUNT else None)
            MATCHING_RETRIEVER = catalogue_retriever if VECTOR_STORE_COUNT else None
            VECTOR_STORE_ERROR = None if VECTOR_STORE_COUNT else "empty: run scripts/index_catalogue.py --apply"
        except Exception as error:  # noqa: BLE001 - reported by /health, never stops the app
            VECTOR_STORE_ERROR = type(error).__name__
            logging.getLogger(__name__).warning("Catalogue vector store unavailable: %s", VECTOR_STORE_ERROR)
# the search index is refreshed daily from the catalogue the agent reads, at
# MENU_AGENT_INDEX_REFRESH_AT (Singapore "HH:MM"; empty = off). Needs AZURE_SEARCH_ADMIN_KEY. Shown by /health.
INDEX_REFRESH = None
if vector_catalogue_enabled() and refresh_time() is not None:
    def _writable_store():
        from menu_agent.integrations.search.embeddings import build_embeddings
        from menu_agent.integrations.search.factory import get_vector_store

        return get_vector_store(build_embeddings(), writable=True)

    # The daily run reads Fabric once: it refreshes the catalogue snapshot and the index from the same rows.
    INDEX_REFRESH = DailyIndexRefresh(CATALOGUE_SNAPSHOT.rows_for_index if CATALOGUE_SNAPSHOT
                                      else catalogue_repository.list_all_for_index, _writable_store, refresh_time())
    INDEX_REFRESH.start()
SESSION_CAPABILITY_COOKIE = "menu_agent_session_capabilities"
SESSION_COOKIE_MAX_AGE = 60 * 60 * 24
SESSION_COOKIE_MAX_SESSIONS = 20
logger = logging.getLogger(__name__)

app = FastAPI(title="Basic Menu Agent", version="0.3.0")
# The internal test chat page (frontend/) is not in the shared repository: it is served only where it
# exists locally. Without it the API (/chat, /health, the channels) runs unchanged and / answers 404.
FRONTEND_DIR = BASE_DIR / "frontend"
if FRONTEND_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
# WhatsApp Cloud API webhook: /whatsapp/webhook (/whatsapp/webhook/<key> with WHATSAPP_WEBHOOK_PATH_KEY,
#), same conversation engine as /chat.
# a phone call works on the caller's WhatsApp order live, through the same conversation.
whatsapp_conversation = WhatsAppConversation(chat_service)
app.include_router(create_whatsapp_router(chat_service, whatsapp_conversation))
# a CSO on the booking system's Live Chat page joins the customer's WhatsApp chat (/cso/*, menu_agent/api/cso/).
# Only with MENU_AGENT_CSO_HANDOFF=true; off, "talk to a person" still gives the team's email. Fabric: db/fabric/006.
if cso_enabled():
    try:
        logging.getLogger(__name__).info("CSO live chat: %s chats restored", whatsapp_conversation.cso.restore())
    except Exception as error:  # noqa: BLE001 - the queue starts empty; new chats still work
        logging.getLogger(__name__).warning("CSO live chat restore failed: %s", type(error).__name__)
    app.include_router(create_cso_router(whatsapp_conversation.cso))
# Phone calls (Voice Agent package, optional): /voice/twilio, /voice/twilio/stream; the voice service hears and
# speaks, /chat decides.
if create_twilio_router is not None:
    app.include_router(create_twilio_router(agents=CallAgents(whatsapp_conversation, chat_service)))
# Catalogue matching API: stateless /match/menu for the booking system (menu_agent/api/matching/).
# Mounted only when MENU_AGENT_MATCH_API_KEY is set; shares the catalogue repository and vector retriever.
if matching_enabled():
    app.include_router(create_matching_router(catalogue_repository, MATCHING_RETRIEVER))
    logger.info("Catalogue matching API enabled at /match/menu")
# Address parsing API: stateless /parse/address for the booking system
# (menu_agent/api/parsing/). Same key as matching, so mounted under the same condition.
if matching_enabled():
    app.include_router(create_parsing_router())
    logger.info("Address parsing API enabled at /parse/address")
# Customer lookup API: stateless /match/customer for the booking system
# (menu_agent/api/customer/). Same key as matching; the router answers 503 until ERP is configured.
if matching_enabled():
    app.include_router(create_customer_router(customer_lookup_service))
    logger.info("Customer lookup API enabled at /match/customer")


class ChatRequest(BaseModel):
    session_id: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1, max_length=20000)  # hard ceiling; over 2,000 gets a reply


# Sales Managers sign in on the order UI (the order UI), not in the chat. order UI
# calls /chat server-to-server with the shared key and the signed-in user's ID, name and role.
WEB_KEY_SETTING = "MENU_AGENT_WEB_KEY"
WEB_KEY_HEADER = "X-Menu-Agent-Key"
USER_ID_HEADER, USER_NAME_HEADER, USER_ROLE_HEADER = "X-User-Id", "X-User-Name", "X-User-Role"


def resolve_request_actor(request: Request) -> ActorContext:
    """Resolve the trusted actor boundary (fails closed).

    A request is a verified Sales Manager only when ``MENU_AGENT_WEB_KEY`` is set, the ``X-Menu-Agent-Key`` header
    matches it (constant time), ``X-User-Role`` is ``sales_manager`` and ``X-User-Id`` is given. Anything else is
    the anonymous customer. Roles in the request body are never read.
    """
    expected = os.getenv(WEB_KEY_SETTING, "").strip()
    supplied = (request.headers.get(WEB_KEY_HEADER) or "").strip()
    if not expected or not supplied or not secrets.compare_digest(supplied.encode(), expected.encode()):
        return ActorContext.anonymous_customer()
    user_id = (request.headers.get(USER_ID_HEADER) or "").strip()
    role = (request.headers.get(USER_ROLE_HEADER) or "").strip().lower().replace(" ", "_")
    if not user_id or role != "sales_manager":
        return ActorContext.anonymous_customer()
    name = " ".join((request.headers.get(USER_NAME_HEADER) or "").split())[:120] or None
    return ActorContext.verified_sales_manager(user_id[:64], name=name)


def session_cookie_secure() -> bool:
    """Use Secure cookies by default; local HTTP must opt out explicitly."""
    return os.getenv("MENU_AGENT_COOKIE_SECURE", "true").strip().lower() != "false"


def read_session_capabilities(value: str | None) -> dict[str, str]:
    """Parse the HttpOnly multi-session capability cookie safely."""
    if not value:
        return {}
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    return {
        str(session_id): str(capability)
        for session_id, capability in decoded.items()
        if isinstance(session_id, str)
        and isinstance(capability, str)
        and session_id
        and capability
    }


def write_session_capabilities(values: dict[str, str]) -> str:
    return json.dumps(values, separators=(",", ":"), ensure_ascii=True)


@app.get("/")
def serve_chat_ui() -> FileResponse:
    # no-cache: the browser always checks for the latest page, so it never runs an old app.js
    """Serve the internal test chat page, or 404 where it is not installed (the shared repository has none)."""
    index = FRONTEND_DIR / "index.html"
    if not index.is_file():
        raise HTTPException(status_code=404, detail="Not found.")
    return FileResponse(index, headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "healthy",
        "reference_records": None,
        "vector_store_records": VECTOR_STORE_COUNT,
        "vector_store_error": VECTOR_STORE_ERROR,
        "catalogue_source": CATALOGUE_SOURCE,
        "catalogue_index_refresh": INDEX_REFRESH.status if INDEX_REFRESH else None,
        "catalogue_snapshot": CATALOGUE_SNAPSHOT.status if CATALOGUE_SNAPSHOT else None,
        "booking_handoff_retry": HANDOFF_RETRY.status,
        "draft_database": str(draft_store.path),
    }


# a web conversation that was set aside ("start a new order") or carried into another one never
# takes new details: a page still on it (an old tab or an old app.js) is moved to a new conversation with the
# same customer ID. Kept in memory: after a restart the first such message opens a new conversation again.
MOVED_CONVERSATIONS: dict[str, str] = {}
CLOSED_FOR_NEW_DETAILS = ("SET_ASIDE", "CONTINUED")


def open_web_conversation(actor: ActorContext, carried: dict[str, Any]) -> tuple[str, str]:
    session_id = "web-" + secrets.token_hex(16)
    capability = chat_service.prepare_session(session_id, actor, None)
    chat_service._session(session_id).update(carried)
    return session_id, capability


def moved_conversation(session_id: str, actor: ActorContext, capabilities: dict[str, str]) -> tuple[str, str] | None:
    """(conversation, capability) where a set-aside conversation's messages go now, or None when it is open."""
    target = MOVED_CONVERSATIONS.get(session_id)
    for _ in range(10):  # follow later moves (that conversation was set aside too)
        if target not in MOVED_CONVERSATIONS:
            break
        target = MOVED_CONVERSATIONS[target]
    if target and target in capabilities:
        try:
            return target, chat_service.prepare_session(target, actor, capabilities[target])
        except SessionAccessError:
            pass
    store = getattr(chat_service, "customer_store", None)
    if store is None:
        return None
    try:
        saved = store.load_session(session_id)
    except sqlite3.Error:
        return None
    if not saved or saved.get("session_status") not in CLOSED_FOR_NEW_DETAILS:
        return None
    state = saved.get("state_json") or {}
    moved = open_web_conversation(actor, {k: state[k] for k in ("customer_id", "customer_code") if state.get(k)})
    MOVED_CONVERSATIONS[session_id] = moved[0]
    return moved


def _wording_for_actor(reply: Any, actor: ActorContext) -> Any:
    """A verified Sales Manager (the booking system's Order Assistant signs in as one, sending the verified-SM
    headers) creates the order on someone's behalf, so "for yourself" doesn't fit; show "for an individual" to
    match the Individual / Company choice. Direct customers on every channel are unaffected."""
    if isinstance(reply, str) and actor.is_verified_sales_manager:
        return reply.replace("for yourself or for a company", "for an individual or for a company")
    return reply


@app.post("/chat")
def chat(request: ChatRequest, http_request: Request) -> JSONResponse:
    actor = resolve_request_actor(http_request)
    capabilities = read_session_capabilities(
        http_request.cookies.get(SESSION_CAPABILITY_COOKIE)
    )
    capability = capabilities.get(request.session_id)
    try:
        issued_capability = chat_service.prepare_session(
            request.session_id, actor, capability
        )
        current = request.session_id
        moved = moved_conversation(current, actor, capabilities)  # checked after the owner check above
        if moved is not None:
            current, issued_capability = moved
            capabilities[current] = issued_capability
        # Every turn runs through the LangGraph engine.
        result = run_conversation_turn(
            chat_service,
            current,
            request.message,
            actor=actor,
            session_capability=issued_capability,
        )
        if moved is not None:
            result["reply"] = MOVED_TO_NEW_ORDER + " " + str(result.get("reply") or "")
            result["new_session_id"] = current
        active_sessions = chat_service.active_session_ids(actor)
        ordered_sessions = [current] + [
            session_id
            for session_id in active_sessions
            if session_id != current and session_id in capabilities
        ] + [
            session_id
            for session_id in capabilities
            if session_id != current and session_id not in active_sessions
        ]
        capabilities = {
            session_id: (
                issued_capability
                if session_id == current
                else capabilities[session_id]
            )
            for session_id in ordered_sessions[:SESSION_COOKIE_MAX_SESSIONS]
        }
        if result.get("new_conversation") is not None:
            # "start a new order" (read by the model): a fresh conversation with the same
            # customer ID; the browser switches to it (frontend/app.js).
            new_session_id, new_capability = open_web_conversation(actor, result.pop("new_conversation"))
            MOVED_CONVERSATIONS[current] = new_session_id  # an old page that does not switch still lands there
            kept = list(capabilities.items())[:SESSION_COOKIE_MAX_SESSIONS - 1]
            capabilities = {new_session_id: new_capability, **dict(kept)}
            result["new_session_id"] = new_session_id
    except SessionAccessError as error:
        raise HTTPException(
            status_code=403,
            detail="This conversation session could not be resumed. Please start a new conversation.",
        ) from error
    except Exception as error:
        error_reference = secrets.token_hex(8)
        logger.error(
            "Unexpected /chat failure reference=%s category=%s",
            error_reference,
            type(error).__name__,
        )
        raise HTTPException(
            status_code=500,
            detail="The request could not be completed.",
        ) from error
    result["reply"] = _wording_for_actor(result.get("reply"), actor)
    if result.get("voice_reply") is not None:
        result["voice_reply"] = _wording_for_actor(result.get("voice_reply"), actor)
    response = JSONResponse(content=jsonable_encoder(result))
    response.set_cookie(
        SESSION_CAPABILITY_COOKIE,
        write_session_capabilities(capabilities),
        httponly=True,
        samesite="lax",
        secure=session_cookie_secure(),
        max_age=SESSION_COOKIE_MAX_AGE,
    )
    return response

