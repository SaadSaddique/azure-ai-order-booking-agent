# AI-Powered Order Booking & Menu Discovery Platform

An AI ordering agent for menu-based catering. It talks with a customer in plain language, from the first
"I need food for an event" to a confirmed, priced order, and hands that order to a booking system. The same
agent serves a web chat and WhatsApp, and, with the companion [Voice Agent](../Voice%20Agent/README.md),
phone and browser voice calls.

---

## Contents

- [The problem it solves](#the-problem-it-solves)
- [Who uses it](#who-uses-it)
- [What a conversation looks like](#what-a-conversation-looks-like)
- [Features](#features)
- [Channels](#channels)
- [Architecture](#architecture)
- [How one turn works](#how-one-turn-works)
- [Project structure](#project-structure)
- [API](#api)
- [Getting started](#getting-started)
- [Configuration](#configuration)
- [Deployment](#deployment)
- [Security and privacy](#security-and-privacy)
- [Observability](#observability)
- [Extending the agent](#extending-the-agent)
- [Tech stack](#tech-stack)

---

## The problem it solves

Ordering catering for an event usually means a long back-and-forth: browsing a large catalogue, asking what suits
the occasion and the guest count, picking dishes, adding extras, giving billing and delivery details, and waiting
for someone to work out a price. Most of that is routine, but it needs knowledge of the catalogue and care with
the details.

The Menu Agent does that routine part. A customer can describe the event in their own words ("lunch for 40 people
next Friday, around $20 a head") and the agent:

- understands the request, even when several details come in one message or out of order;
- suggests the menus that fit the occasion, the guest count, the eating time and the budget;
- guides the customer through dishes, add-ons and the contact, billing and delivery details;
- shows a clear price estimate and a full review before anything is confirmed;
- sends the confirmed order to the booking system, so staff pick it up ready to process.

People stay in the loop: the customer can ask for a person at any point, and sales staff can use the same agent
to take orders on a customer's behalf.

## Who uses it

| User | How they use it |
|---|---|
| **Customers** | Order through the web chat, WhatsApp or a phone call; come back later to resume an unfinished order or check their orders. |
| **Sales staff** | Signed in through a trusted order UI, they create orders on behalf of customers and see staff-only menus. |
| **Support staff** | Join a customer's WhatsApp chat live when the customer asks for a person or the agent hands over. |
| **Booking system** | Receives confirmed orders through an intake API, and uses partner APIs to match menus, parse addresses and look up customers. |

## What a conversation looks like

A typical order moves through these steps. The customer can jump around: change an earlier answer, ask a
question, or ask for the price at any point, and the agent keeps everything consistent.

```
1. Order type & contact   individual or company, name, email
2. Event details          occasion, date, number of guests, eating time, budget per guest
3. Menu group             e.g. buffet, bento, high tea; suggested from the event details
4. Menu                   suggested menus in that group, with price per guest and minimum guests
5. Dishes                 choose the dishes the menu allows
6. Add-ons                optional extras, with quantities
7. Billing & delivery     billing contact and address, delivery or self-collection, date, time, address
8. Review                 every detail and a price estimate (subtotal, delivery, surcharges, tax, total)
9. Confirm                the order is saved once and sent to the booking system
```

Example:

> **Customer:** Hi, I need lunch for a team meeting, about 30 people on the 14th.
> **Agent:** Happy to help. Is this for a company or for yourself? …
> **Customer:** Company. Budget around 18 per person.
> **Agent:** Here are three buffet menus that suit 30 guests at lunchtime within your budget: …
> **Customer:** The second one. How much would that be?
> **Agent:** For 30 guests that comes to … including delivery and tax. Shall we pick the dishes?

## Features

**Understanding**
- Reads free text into structured order details; several details in one message are all applied.
- Handles corrections ("actually make it 35 guests"), questions in the middle of a step, and "what's the price
  now?" at any time.
- Asks back before applying anything uncertain: a possible email typo, an unusual guest count, a vague date.
- Every model proposal is validated in code before it changes the order; the model never sets prices, access or
  identity.

**Recommendations**
- Scores menu groups and menus against the occasion, guest count, eating time, season and budget.
- Shows every related menu with a short reason why it fits, and the closest alternatives when nothing matches.
- Finds dishes and menus from free text with hybrid (vector + keyword) catalogue search.
- Answers catalogue questions ("is there a vegetarian option?", "which menus have chicken curry?").

**Order building**
- Dish selection with per-menu limits, swaps by name or number, and premium dishes.
- Add-ons by category, with quantities.
- Seminar-style packages made of several parts, each with its own dishes.
- Dietary needs: vegetarian menus are listed directly; needs that require care are passed to staff.
- Guest minimums: the customer can keep the menu's minimum or see menus for their own count.

**Pricing**
- Decimal arithmetic with cent rounding; per-guest and per-set pricing, extra-guest pricing, add-ons, delivery
  fees, surcharges and tax.
- Items without a price are shown as "price on request", never charged as zero.

**Details and validation**
- Names, emails, phone numbers, dates, times, addresses and postal codes are checked and normalised.
- Lead time in working days (with public holidays), latest delivery time, budget and guest-count limits.
- Optional postal-code address lookup to fill in and confirm the full address.
- "Same as billing" and "same as event date" shortcuts.

**Sessions and orders**
- Drafts are saved every turn; a customer can leave and resume later.
- Returning customers are recognised (on WhatsApp by their number), with "My orders" to see past orders and their
  booking status.
- Confirmation is guarded: the order must be reviewed, complete and valid, and is submitted exactly once.

**Hand-off**
- Confirmed orders are sent as JSON to the booking system's intake API (or as an HTML email), with automatic
  retries for temporary failures.
- Live handover to a support agent on WhatsApp, and an email contact when no one is available.

## Channels

| Channel | What the customer sees |
|---|---|
| **Web chat** (`frontend/`) | A chat page with menu cards, a dish picker, add-on picker, small forms and an order panel that fills in as they go. |
| **WhatsApp** | Buttons, lists, WhatsApp Flows (native forms), approved message templates, "Explore menus" browsing, and live chat with staff. |
| **Phone and browser voice** | Through the Voice Agent: the caller speaks, the Menu Agent decides, the Voice Agent speaks the reply. A call can be linked to the caller's WhatsApp chat so the order fills in there live. |

All channels share one conversation engine, so an order behaves the same wherever it is placed.

## Architecture

```
            ┌──────────────┐   ┌──────────────┐   ┌───────────────────────┐
            │   Web chat   │   │   WhatsApp   │   │ Voice Agent (calls)   │
            └──────┬───────┘   └──────┬───────┘   └───────────┬───────────┘
                   │ POST /chat       │ webhook               │ /chat or in-process
                   ▼                  ▼                       ▼
            ┌─────────────────────────────────────────────────────────────┐
            │                 FastAPI app (app.py)                        │
            │  session & access ─► conversation graph ─► reply + UI blocks │
            └───────┬───────────────────┬──────────────────────┬──────────┘
                    │                   │                      │
          ┌─────────▼────────┐ ┌────────▼─────────┐  ┌─────────▼──────────┐
          │ Understanding    │ │ Domain           │  │ Integrations       │
          │ model (LLM)      │ │ validation,      │  │ catalogue search,  │
          │ typed proposals  │ │ pricing, rules   │  │ storage, booking   │
          └──────────────────┘ └──────────────────┘  │ hand-off, ERP,     │
                                                     │ address lookup     │
                                                     └────────────────────┘
```

Design principles:

- **The model proposes, the code decides.** The language model turns a message into a typed proposal; Python
  validates it against the catalogue, the customer's access and the order rules before anything changes.
- **One source of truth per concern.** Field specifications, pricing and validation each live in one module;
  replies and UI blocks are built from the validated state, never from the model's text.
- **Channel-neutral core.** Channels only translate input and output; the conversation graph is the same for all.
- **Safe persistence.** Drafts are saved every turn; confirmation and hand-off are idempotent.

## How one turn works

Each message runs through a LangGraph state graph (`menu_agent/conversation/builder.py`):

```
load_session
  → build_context_projection      what the model may see: current step, offered options, order so far
  → understand_message            LLM: intent, field values, catalogue references, questions
  → validate_proposal_schema      typed contract check
  → validate_candidates           values checked field by field (dates, emails, counts, ...)
  → apply_validated_updates       accepted values written to the draft; uncertain ones asked back
  → invalidate_dependents         answers that depend on a changed value are cleared
  → identify_customer             new or returning customer, resume or start fresh
  → policy router                 picks the action for this turn:
        collect_missing · answer_question · catalogue steps · update_addons · price_breakdown
        edit_order · review_order · confirmation_guard · customer_request · guest_minimum
  → revalidate_catalogue          the selection re-checked against the live catalogue
  → persist_turn                  draft, session and conversation saved
  → respond                       reply text, quick replies, UI blocks, spoken reply
```

The catalogue sub-flow (`resolve_catalogue_request`) handles menu-group and menu selection, dishes,
recommendations, catalogue questions and the order preview.

## Project structure

```
Menu_Agent/
├── app.py                      FastAPI app: routes, start-up wiring, /chat
├── menu_agent/
│   ├── api/                    request facade, session store, partner APIs
│   │   ├── matching/           /match/menu: match free-text order lines to catalogue items
│   │   ├── parsing/            /parse/address: split a free-text address into parts
│   │   ├── customer/           /match/customer: find an existing customer
│   │   └── cso/                /cso/*: live chat for support staff
│   ├── channels/
│   │   ├── whatsapp/           webhook, messages, Flows, templates, support-staff desk
│   │   └── live_call.py        links a phone call to a WhatsApp conversation
│   ├── config/                 settings
│   ├── contracts/              typed model outputs (understanding, recommendation)
│   ├── conversation/           the state graph, routing and nodes
│   ├── domain/                 validation, pricing, lead time, add-ons, recommendations, access
│   ├── integrations/
│   │   ├── llm/                Azure OpenAI clients for understanding and recommendations
│   │   ├── search/             catalogue embeddings, Azure AI Search / local vector store
│   │   ├── storage/            SQLite drafts, sessions and catalogue snapshot
│   │   ├── fabric/             Microsoft Fabric SQL repositories
│   │   ├── booking_handoff/    intake API client, outbox with retries, email body
│   │   ├── erp/                customer lookup in the ERP
│   │   └── onemap.py           postal-code address lookup
│   ├── observability/          per-turn run traces
│   ├── presentation/           reply wording, UI blocks, spoken replies
│   ├── prompts/                versioned prompt templates and recommendation settings
│   └── services/               chat, sessions, menus, confirmation, submission
├── frontend/                   web chat page (HTML, CSS, JavaScript)
├── docker/entrypoint.sh        container start-up
├── Dockerfile, compose.yaml
├── requirements.txt
└── .env.example
```

## API

### `POST /chat`

One conversation turn.

```json
{ "session_id": "web-3f9c…", "message": "Lunch for 30 people next Friday" }
```

Response (main fields):

| Field | Meaning |
|---|---|
| `reply` | The agent's message |
| `order_state` | The order so far, for the order panel |
| `status` | `incomplete` or `complete` (at the review) |
| `quick_replies` | Suggested answers to show as buttons |
| `ui` | Display blocks: `choice_cards`, `dish_picker`, `addon_picker`, `form`, `buttons` |
| `readiness` | What is still missing before the order can be confirmed |
| `voice_reply` | The reply worded for speech (used by voice calls) |

A session cookie ties the browser to its session. A trusted order UI can call `/chat` server-to-server with a
shared key and the signed-in staff member's details to act as a sales staff member.

### Other endpoints

| Endpoint | Purpose | Enabled when |
|---|---|---|
| `GET /` | Web chat page | `frontend/` is present |
| `GET /health` | Health check (catalogue, storage, search, hand-off) | always |
| `GET/POST /whatsapp/webhook[/<key>]` | WhatsApp Cloud API webhook | WhatsApp settings set |
| `POST /match/menu` | Match order lines to the catalogue (async, result to a callback URL) | `MENU_AGENT_MATCH_API_KEY` |
| `POST /parse/address` | Parse a free-text address | `MENU_AGENT_MATCH_API_KEY` |
| `POST /match/customer` | Look up an existing customer (503 until the ERP settings are set) | `MENU_AGENT_MATCH_API_KEY` |
| `/cso/*` | Support-staff live chat | `MENU_AGENT_CSO_HANDOFF=true` |
| `/voice/twilio/*` | Phone calls | Voice Agent package installed |

## Getting started

Requirements: Python 3.14 (3.12+ works), an Azure OpenAI deployment.

```bash
cd Menu_Agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill in the Azure OpenAI settings in `.env`. For a first run, keep `MENU_AGENT_SYNTHETIC_CATALOGUE=true` and
`MENU_AGENT_STORAGE_BACKEND=sqlite`: the agent uses a small built-in catalogue and a local SQLite file.

```bash
uvicorn app:app --port 8765
```

Open http://127.0.0.1:8765 and start chatting. Check http://127.0.0.1:8765/health for the configuration in use.

To use your own catalogue, point `MENU_AGENT_SQLITE_PATH` at a SQLite catalogue, or switch the storage backend to
Microsoft Fabric. For semantic search, set up Azure AI Search (or the local Chroma store) and the embedding
deployment.

## Configuration

Every setting comes from the environment; `.env.example` lists them with short notes.

| Group | Examples |
|---|---|
| Language model | `AZURE_OPENAI_*` |
| Storage | `MENU_AGENT_STORAGE_BACKEND` (`sqlite` / `fabric`), `MENU_AGENT_SQLITE_PATH`, `FABRIC_*` |
| Catalogue search | `VECTOR_STORE_BACKEND`, `VECTOR_SEARCH_MODE`, `AZURE_SEARCH_*` |
| Business settings | business name, currency, time zone, tax rate, lead time, latest time, minimum guests, delivery fees, holidays |
| Identity and access | `MENU_AGENT_IDENTITY_KEY`, `MENU_AGENT_WEB_KEY`, `SALES_MANAGERS`, `MENU_AGENT_COOKIE_SECURE` |
| Booking hand-off | `HANDOFF_ENABLED`, `HANDOFF_METHOD`, `BOOKING_INTAKE_*`, `GRAPH_*` |
| Partner APIs | `MENU_AGENT_MATCH_*`, `ERP_API_*` |
| WhatsApp | `WHATSAPP_*` (token, phone number ID, app secret, Flows, templates) |
| Live chat and calls | `MENU_AGENT_CSO_*`, `MENU_AGENT_CALLBACK*`, `TWILIO_PHONE_NUMBER` |

Business values are settings, not code, so the same agent can run for different catalogues and price lists.

## Deployment

The app ships as one Docker image:

```bash
docker compose up --build          # local: port 8765, SQLite, data in ./data/docker
```

- One container, one Uvicorn worker on port 8765, running as a non-root user, with a health check on `/health`.
- Data (SQLite files, search cache, traces) lives in `/home/data`, a mounted volume, never in the image.
- Secrets come from the environment (app settings or a key vault in the cloud), never from a file in the image.
- The image includes the Microsoft ODBC driver for Fabric SQL; in the cloud, Fabric access uses a managed identity.
- Built for `linux/amd64` for cloud hosting (for example Azure App Service for Containers).

## Security and privacy

- **Model output is never trusted directly**: proposals are typed, validated and checked against the catalogue
  and the customer's access before they are applied.
- **Access control**: customers see public catalogue items only; staff-only items need a verified sales staff
  session.
- **Session ownership**: each session is bound to its owner through an HttpOnly, SameSite, Secure cookie
  capability; a request for someone else's session is refused.
- **Phone numbers are hashed** with a secret key before they are stored.
- **Webhook and API security**: WhatsApp signatures (HMAC-SHA256), constant-time key comparison for partner and
  staff APIs, and an optional secret webhook path.
- **No personal data in logs**: logs record event categories, not message text, phone numbers or keys.
- **Data requests**: a customer asking to see or delete their data is routed to staff.

## Observability

- `GET /health` reports the catalogue source and size, storage backend, search status and hand-off retry state.
- Optional per-turn run traces (`MENU_AGENT_TRACE`, `MENU_AGENT_TRACE_DIR`) record each turn's route, stage
  changes, model status and persistence result, for debugging conversations.
- The hand-off outbox keeps every confirmed order's delivery status, and a command-line tool can show and resend
  them (`python -m menu_agent.integrations.booking_handoff`).

## Extending the agent

- **A new channel**: translate its input to a `/chat` turn (or call the facade in-process) and render the reply,
  quick replies and UI blocks in that channel's format.
- **A new order field**: add its specification in `domain/field_specs.py` and its validation in
  `domain/validation/`; the prompts, readiness check and review pick it up from there.
- **Different recommendations**: adjust the groups, points and windows in `prompts/rules.py`.
- **Another booking system**: implement its intake client next to `integrations/booking_handoff/`.

## Tech stack

Python · FastAPI · LangGraph · Pydantic · Azure OpenAI · Azure AI Search / Chroma · SQLite · Microsoft Fabric
SQL (pyodbc) · WhatsApp Cloud API · Microsoft Graph · Docker
