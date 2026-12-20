"""Correction prompt: tells the model exactly which rules its last answer broke.

Sent by ``contracts.base.call_structured`` as one extra user message, after the model's own answer, only for
problems the model must fix (``Fix.RETRY``). At most one correction per call.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .base import PromptTemplate

PROMPT = PromptTemplate("correction", "1.0.0", """
Your previous answer broke these rules:
{{problems}}

Fix ONLY these problems and keep everything else in your answer the same.
Return the corrected JSON object only, with exactly the keys of the output contract. No text.
""")


def render(problems: Iterable[Any]) -> str:
    lines = "\n".join(f"{number}. {problem.path}: {problem.message}" for number, problem in enumerate(problems, 1))
    return PROMPT.render(problems=lines)
