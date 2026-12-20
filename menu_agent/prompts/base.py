"""Prompt templates, versions and labelled data parts for every model call of the Menu Agent.

* A prompt is a ``PromptTemplate``: a name, a version and text with ``{{placeholder}}`` slots. ``render``
  fills every slot from named values and fails loudly when a value is missing or not used, so a prompt can
  never go out half-filled. Double braces leave the JSON examples in the prompts (single braces) untouched.
* ``prompt.id`` ("menu_choice@2.0.0") goes into the run trace and the answer caches, so a prompt change is
  visible in traces and never reuses an answer given to an older prompt.
* The live data of a call goes in the user message as labelled parts, one per key
  (``<customer>…</customer>``); the system prompt names the parts it uses. ``<`` and ``>`` inside the data
  are escaped, so nothing in the data can open or close a part.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

_SLOT = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")
_PART = re.compile(r"<([a-z][a-z0-9_]*)>\n(.*?)\n</\1>", re.DOTALL)


class PromptError(ValueError):
    """A prompt was rendered with a missing or an unknown placeholder value."""


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    version: str
    template: str

    @property
    def id(self) -> str:
        return f"{self.name}@{self.version}"

    @property
    def placeholders(self) -> frozenset[str]:
        return frozenset(_SLOT.findall(self.template))

    def render(self, **values: Any) -> str:
        missing = self.placeholders - values.keys()
        unknown = values.keys() - self.placeholders
        if missing or unknown:
            raise PromptError(f"{self.id}: missing {sorted(missing)}, unknown {sorted(unknown)}")
        return _SLOT.sub(lambda slot: str(values[slot.group(1)]), self.template).strip()


def _escaped(text: str) -> str:
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


def part(name: str, value: Any) -> str:
    """One labelled part of a user message: text as it is, anything else as compact JSON."""
    body = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True,
                                                           separators=(",", ":"), default=str)
    return f"<{name}>\n{_escaped(body)}\n</{name}>"


def user_message(parts: Iterable[tuple[str, Any]]) -> str:
    return "\n\n".join(part(name, value) for name, value in parts)


def read_parts(text: str) -> dict[str, Any]:
    """The parts of a user message again (tests and evaluations): JSON values decoded, text kept."""
    found: dict[str, Any] = {}
    for name, body in _PART.findall(text):
        try:
            found[name] = json.loads(body)
        except ValueError:
            found[name] = body.replace("\\u003c", "<").replace("\\u003e", ">")
    return found


def messages(system: str, user: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


@dataclass(frozen=True)
class Example:
    """One worked example in a prompt. ``output`` is the exact answer the model should give; tests validate
    every ``output`` against the call's Pydantic answer model, so an example can never drift from the schema."""
    title: str
    situation: str      # what the model is given, in short
    output: Mapping[str, Any]


def examples(items: Iterable[Example]) -> str:
    """Numbered examples; each answer is pretty JSON, one key per line."""
    blocks = []
    for number, item in enumerate(items, 1):
        answer = json.dumps(item.output, ensure_ascii=False, indent=2)
        blocks.append(f"## Example {number}: {item.title}\n{item.situation.strip()}\nCorrect answer:\n{answer}")
    return "\n\n".join(blocks)


def bullet_lines(items: Iterable[str], indent: str = "") -> str:
    return "\n".join(f"{indent}- {item}" for item in items)


def weights(table: Mapping[str, int]) -> str:
    """{"CELEBRATION": 3, "BUFFET": 2} -> "CELEBRATION +3, BUFFET +2"."""
    return ", ".join(f"{code} {'+' if points > 0 else ''}{points}" for code, points in table.items())
