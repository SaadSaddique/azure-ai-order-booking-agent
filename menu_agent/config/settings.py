"""Runtime switches read at call time (no import-time configuration side effects)."""

from __future__ import annotations

import os


def understanding_model_enabled() -> bool:
    """``MENU_AGENT_UNDERSTANDING_MODEL=off`` runs the labelled fallback rules instead of Azure (local checks)."""
    return os.getenv("MENU_AGENT_UNDERSTANDING_MODEL", "on").strip().lower() != "off"


def _effort(name: str, default: str) -> str | None:
    effort = os.getenv(name, default).strip().lower()
    return None if effort in ("", "default") else effort


def understanding_reasoning_effort() -> str | None:
    """``MENU_AGENT_UNDERSTANDING_EFFORT``: how much the model thinks before reading a customer
    message. Default ``low``: it runs on most turns, so this is the fastest place to save time."""
    return _effort("MENU_AGENT_UNDERSTANDING_EFFORT", "low")


def recommendation_reasoning_effort() -> str | None:
    """``MENU_AGENT_REASONING_EFFORT``: the same for group and menu recommendations. Default
    ``medium`` (reasons well); ``low`` is faster; ``default`` leaves the model's own setting."""
    return _effort("MENU_AGENT_REASONING_EFFORT", "medium")


def gst_rate() -> str:
    """``MENU_AGENT_GST_RATE``: the GST rate the Menu Agent adds to the estimate, as a
    fraction. Default ``0.09`` (Singapore GST 9%); catalogue prices are before GST."""
    return os.getenv("MENU_AGENT_GST_RATE", "0.09").strip() or "0.09"


def vector_catalogue_enabled() -> bool:
    """Menu recommendations read from the catalogue vector store (``integrations/search/``);
    ``MENU_AGENT_VECTOR_CATALOGUE=off`` gives the model the approved menu list instead."""
    return os.getenv("MENU_AGENT_VECTOR_CATALOGUE", "on").strip().lower() != "off"
