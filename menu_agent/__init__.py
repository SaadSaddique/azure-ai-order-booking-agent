"""the business Menu Agent: a LangGraph conversation over Python-authoritative domain rules.

Layers: ``api`` (the turn entry point and session wiring), ``config`` (settings), ``contracts`` (typed model
inputs and outputs), ``conversation`` (the LangGraph builder, state, routes and nodes), ``domain`` (pure order,
catalogue, pricing, access and validation rules), ``services`` (sessions, catalogue, submission, confirmation),
``presentation`` (replies, UI blocks, voice text), ``prompts`` and ``observability`` (run traces).

``channels`` are the ways customers reach the agent: web (routes in ``app.py``, files in ``frontend/``),
``whatsapp`` and ``voice`` (Voice Live API). ``integrations`` are the external systems: ``llm`` (Azure OpenAI),
``fabric``, ``storage`` (local SQLite), ``search`` (Azure AI Search) and ``booking_handoff`` (the confirmed
order as JSON to the booking system's intake API).
"""
