"""Answer a customer question from approved catalogue data only (no mutation).

Never selects a record, never infers dietary/allergen facts, then resumes the
pending step with the existing deterministic prompt.
"""

from __future__ import annotations

import re
from typing import Any

from menu_agent.integrations.fabric.connection import FabricConnectionError

from ...domain.catalogue import declines_order_type
from ...domain.field_specs import FIELD_BY_NAME, question_for
from ...presentation import replies
from ...presentation.copy import (
    DIETARY_DISCLAIMER,
    DIETARY_WORDS,
    EXPLORE_HINT,
    off_topic_line,
)
from ...services.customer_session import on_whatsapp
from ..state import GraphDeps, GraphState, actor_from_state
from .catalogue import stage_prompt
from .catalogue_selection import catalogue_failure

_CATALOGUE_TOPIC = re.compile(r"\b(?:menus?|dish(?:es)?|options?|food|catalogue|packages?)\b", re.IGNORECASE)


def _mentioned(message: str, records: list[dict[str, Any]], normalize) -> dict[str, Any] | None:
    text = f" {normalize(re.sub(r'[^A-Za-z0-9 ]', ' ', message))} "
    hits = []
    for record in records:
        for key in ("reference_label", "reference_code"):
            value = normalize(record.get(key) or "")
            if value and f" {value} " in text:
                hits.append(record)
                break
    return hits[0] if len(hits) == 1 else None


def _listing(prefix: str, labels: list[str]) -> str:
    return f"{prefix}: {', '.join(labels)}." if labels else f"{prefix}: none are currently available."


def answer_question(state: GraphState, deps: GraphDeps) -> dict:
    actor = actor_from_state(state)
    message = state["message"]
    order = state["order"]
    draft = order.to_legacy()
    stage = state["order_before"].stage
    catalogue = deps.catalogue
    parts: list[str] = []
    try:
        if stage == "menu_group":
            groups = catalogue.menu_groups(actor)
            group = _mentioned(message, groups, catalogue.normalize)
            if group:
                menus = catalogue.menus(group["reference_code"], actor)
                parts.append(_listing(f"{group['reference_label']} includes these approved menus", catalogue.labels(menus)))
            else:
                parts.append(_listing("The approved menu groups are", catalogue.labels(groups)))
        elif stage == "menu":
            menus = catalogue.menus(draft.get("menu_group"), actor)
            menu = _mentioned(message, menus, catalogue.normalize)
            if menu:
                dishes = catalogue.dishes(menu["reference_code"], draft.get("menu_group"), actor, validated_menu=menu)
                parts.append(_listing(f"{menu['reference_label']} includes these approved dishes", catalogue.labels(dishes)))
            else:
                parts.append(_listing("The approved menus in this group are", catalogue.labels(menus)))
        elif stage in {"dish", "addon"}:
            dishes = catalogue.dishes(draft.get("menu"), draft.get("menu_group"), actor,
                                      validated_menu=draft.get("menu_record"))
            dish = _mentioned(message, dishes, catalogue.normalize)
            if dish:
                parts.append(f"{dish['reference_label']} is an approved dish on your selected menu.")
            else:
                parts.append(_listing("The approved dishes on your selected menu are", catalogue.labels(dishes)))
        elif stage == "order_type":
            declined = state["interpretation"].get("action") == "decline" or declines_order_type(message)
            parts.append(replies.ORDER_TYPE_DECLINED if declined else replies.ORDER_TYPE_EXPLAINED)
        elif _CATALOGUE_TOPIC.search(message):
            # the groups' names, not their codes; on WhatsApp, the way to
            # look at them now
            groups = [replies.group_name(g) for g in catalogue.menu_groups(actor)]
            parts.append(_listing("Our menu groups are", groups))
            parts.append(EXPLORE_HINT if on_whatsapp(state.get("channel"))
                         else "We'll choose the menu right after a few order details.")
        elif state["interpretation"].get("question_topic") == "other":  # a question not about the order
            parts.append(off_topic_line(draft))
        else:
            parts.append("I can help with your catering order details and the approved menu.")
        if DIETARY_WORDS.search(message):
            parts.append(DIETARY_DISCLAIMER)
        if stage in FIELD_BY_NAME and stage != "order_type":  # order type: the reply above already asks
            parts.append(question_for(stage, draft))
        elif stage in {"menu_group", "menu", "dish"}:
            parts.append(stage_prompt(deps, draft, actor))
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    return {
        "order": state["order_before"].model_copy(deep=True),  # questions never mutate
        "reply_parts": parts,
        "trace": [{"node": "answer_question", "stage": stage}],
    }
