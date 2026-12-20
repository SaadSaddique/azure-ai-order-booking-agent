"""Per-run runtime trace of the LangGraph path: ``trace.json`` (full detail), ``summary.md``
(one row per turn) and ``graph.mmd`` (compact timeline, one box per turn).

One *run* is one conversation session. Every turn appends the nodes that
actually executed, the route taken, stage transitions, model-call markers,
validation decisions (field names and reasons only), catalogue actions,
persistence results and the outcome. Failed turns are recorded too (partial
node list + error category).

Privacy: the session id is hashed, and no customer message, field value,
prompt, credential or token is written. Catalogue labels (approved menu/dish
names) are not personal data and are kept for readability.

Enabled when ``MENU_AGENT_TRACE_DIR`` is set (``app.py`` sets a default of
``../audit/runtime-runs``); ``MENU_AGENT_TRACE=off`` disables it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PIPELINE = ("load_session", "build_context_projection", "understand_message", "validate_proposal_schema",
            "validate_candidates", "apply_updates", "invalidate_dependents")


def trace_root(default: Path | None = None) -> Path | None:
    """Env ``MENU_AGENT_TRACE_DIR`` wins; ``MENU_AGENT_TRACE=off`` disables; else ``default``."""
    if os.getenv("MENU_AGENT_TRACE", "").strip().lower() in {"off", "false", "0", "no"}:
        return None
    configured = os.getenv("MENU_AGENT_TRACE_DIR", "").strip()
    return Path(configured) if configured else default


def run_id_for(session_id: str) -> str:
    return "run-" + hashlib.sha256(f"menu-agent/run\0{session_id}".encode()).hexdigest()[:12]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _details(entry: dict[str, Any]) -> list[str]:
    """Safe, short facts for one trace entry (names, counts, statuses only)."""
    node = entry.get("node")
    facts: list[str] = []
    if node == "understand_message":
        facts.append(f"intent: {entry.get('intent')}")
        if entry.get("model_status") not in (None, "not_called"):
            facts.append(f"model: {entry.get('model_status')}")
    elif node == "validate_proposal_schema" and entry.get("used"):
        facts.append(f"model intent: {entry.get('model_intent')} -> {entry.get('intent')}")
        if entry.get("accepted"):
            facts.append("accepted: " + ", ".join(entry["accepted"]))
        if entry.get("rejected"):
            facts.append("rejected: " + ", ".join(entry["rejected"]))
    elif node == "validate_candidates":
        if entry.get("accepted"):
            facts.append("valid: " + ", ".join(entry["accepted"]))
        if entry.get("rejected"):
            facts.append("invalid: " + ", ".join(entry["rejected"]))
    elif node == "apply_updates":
        for key in ("applied", "corrections", "review_corrections"):
            if entry.get(key):
                facts.append(f"{key}: " + ", ".join(entry[key]))
        if entry.get("rejected"):
            facts.append("answer rejected")
    elif node == "resolve_catalogue_request":
        facts.append(f"action: {entry.get('action')}")
        for key in ("reason", "menu", "field"):
            if entry.get(key):
                facts.append(f"{key}: {entry[key]}")
        if entry.get("dishes"):
            facts.append("dishes: " + ", ".join(entry["dishes"]))
    elif node in {"update_dishes", "change_catalogue_selection", "recommend_catalogue"}:
        facts += [f"{k}: {entry[k]}" for k in ("action", "reason", "applied", "suggested") if k in entry]
    elif node in {"revalidate_catalogue", "confirmation_guard"}:
        facts += [f"{k}: {entry[k]}" for k in ("status", "result", "skipped") if k in entry]
    elif node == "select_menu_group":
        if entry.get("recommended_from"):
            facts.append(f"recommended from: {entry['recommended_from']}")
        if entry.get("menu_prompt"):
            facts.append(f"menu prompt: {entry['menu_prompt']}")
        if entry.get("menu_checks"):
            facts.append("menu answer checks: " + ", ".join(entry["menu_checks"]))
    elif node == "persist_turn":
        facts.append(f"checkpoint: {entry.get('fabric')}")
    if entry.get("stage") and node not in {"load_session"}:
        facts.append(f"stage: {entry['stage']}")
    return facts


def turn_record(number: int, trace: list[dict[str, Any]], metadata: dict[str, Any] | None,
                stage_before: str | None, stage_after: str | None, error: str | None = None) -> dict[str, Any]:
    metadata = metadata or {}
    return {
        "turn": number,
        "at": _now(),
        "stage_before": stage_before,
        "stage_after": stage_after,
        "route": metadata.get("route"),
        "nodes": [{"node": e.get("node"), "details": _details(e)} for e in trace],
        "model": {"calls": metadata.get("model_calls", 0), "status": metadata.get("model_status"),
                  "attempts": metadata.get("model_attempts", 0), "prompt_version": metadata.get("prompt_version"),
                  "prompts": metadata.get("prompts") or {}, "contract": metadata.get("model_contract") or {}},
        "validation": {k: (metadata.get("proposal_validation") or {}).get(k) for k in ("intent", "accepted", "rejected")},
        "persistence": metadata.get("final_action"),
        "outcome": "error" if error else "ok",
        "error_category": error or metadata.get("error_category"),
        "latency_ms": metadata.get("latency_ms"),
    }


_SAFE = re.compile(r"[^A-Za-z0-9 _:.,()/>+\-→·]")


def _label(text: str) -> str:
    return _SAFE.sub("", str(text)).replace("->", "→")[:80]


_KEY_PREFIXES = ("applied:", "corrections:", "answer rejected", "invalid:", "action:", "reason:", "dishes:",
                 "status:", "result:", "model intent:", "recommended from:")


def _key_facts(turn: dict[str, Any], limit: int = 2) -> list[str]:
    """The few facts that explain where a turn went (applied/rejected fields, catalogue action, booking)."""
    facts = [d for node in turn.get("nodes") or [] for d in node.get("details") or []
             if d.startswith(_KEY_PREFIXES)]
    return list(dict.fromkeys(facts))[:limit]


def _turn_label(turn: dict[str, Any]) -> str:
    title = f"Turn {turn['turn']}: {turn.get('stage_before') or '-'} → {turn.get('stage_after') or '-'}"
    route = f"route: {turn.get('route') or '-'}"
    if turn.get("model", {}).get("calls"):
        route += f" · model {turn['model'].get('status')}"
    return "<br/>".join(_label(x) for x in [title, route, *_key_facts(turn)])


def mermaid(run_id: str, started_at: str, turns: list[dict[str, Any]]) -> str:
    """Compact timeline of the run: one box per turn, in order.

    Every executed node of every turn stays in ``trace.json``; the static node graph is in
    ``audit/architecture/``."""
    lines = ["flowchart TD", f'    start(["{_label(run_id)} · started {_label(started_at)}"])']
    previous = "start"
    for turn in turns:
        node_id = f"t{turn['turn']}"
        if turn["outcome"] == "error":
            text = _turn_label(turn) + f"<br/>error: {_label(turn.get('error_category'))} (partial trace)"
            lines.append(f'    {node_id}["{text}"]:::err')
        elif turn.get("route") in {"confirmation_guard", "edit_order", "review_order"}:
            lines.append('    ' + node_id + '{{"' + _turn_label(turn) + '"}}')
        else:
            lines.append(f'    {node_id}["{_turn_label(turn)}"]')
        lines.append(f"    {previous} --> {node_id}")
        previous = node_id
    if turns:
        last = turns[-1]
        outcome = f"outcome: {last['outcome']} · stage {last.get('stage_after')} · persistence {last.get('persistence')}"
        lines.append(f'    finish(["{_label(outcome)}"])')
        lines.append(f"    {previous} --> finish")
    lines.append("    classDef err fill:#fdd,stroke:#c00;")
    return "\n".join(lines) + "\n"


def summary(run_id: str, started_at: str, turns: list[dict[str, Any]]) -> str:
    """One table row per turn (no customer text): the quickest way to see where a run went."""
    rows = [f"# {run_id}", "", f"Started {started_at}. Full detail: `trace.json`.", "",
            "| Turn | Stage | Route | Model | Key facts | Outcome | ms |", "|---:|---|---|---|---|---|---:|"]
    for turn in turns:
        model = turn.get("model") or {}
        status = model.get("status") if model.get("calls") else "-"
        facts = "; ".join(_key_facts(turn, limit=3)).replace("|", "/") or "-"
        outcome = turn["outcome"] + (f" ({turn.get('error_category')})" if turn["outcome"] == "error" else "")
        rows.append(f"| {turn['turn']} | {turn.get('stage_before')} → {turn.get('stage_after')} | "
                    f"{turn.get('route') or '-'} | {status} | {facts} | {outcome} | {turn.get('latency_ms') or ''} |")
    return "\n".join(rows) + "\n"


class RunTraceRecorder:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def record(self, session_id: str, record_fn) -> Path:
        """Append one turn (built by ``record_fn(turn_number)``) and rewrite both files."""
        run_id = run_id_for(session_id)
        folder = self.root / run_id
        folder.mkdir(parents=True, exist_ok=True)
        data_path = folder / "trace.json"
        data = json.loads(data_path.read_text(encoding="utf-8")) if data_path.exists() else {
            "run_id": run_id, "started_at": _now(), "turns": []}
        data["turns"].append(record_fn(len(data["turns"]) + 1))
        data["updated_at"] = _now()
        # UTF-8 always: the mermaid graph and summary contain non-ASCII (e.g. the "→" stage arrow), which
        # the platform default codec (cp1252 on Windows) cannot encode. Without this the whole turn raised
        # UnicodeEncodeError, surfacing to callers as a generic /chat 500.
        data_path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        (folder / "graph.mmd").write_text(mermaid(run_id, data["started_at"], data["turns"]), encoding="utf-8")
        (folder / "summary.md").write_text(summary(run_id, data["started_at"], data["turns"]), encoding="utf-8")
        return folder
