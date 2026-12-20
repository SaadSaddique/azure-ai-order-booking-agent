"""The shared contract machinery for every model answer.

Three layers check a model answer:

1. Schema: the Pydantic answer model (``StrictModel``), sent to the API as a strict JSON schema and parsed by
   Pydantic: every key, no extra key, right types, values from fixed lists.
2. Rules: one ``check`` function per call returns ``Problem``s, judged with the call's context (offered codes,
   known fields, guests, budget). These are the rules the prompt states ("MUST ALWAYS" / "MUST NEVER").
3. Correction: a problem the model must fix (``Fix.RETRY``) goes back to the model once, with its exact
   location; problems Python can fix safely are repaired (``Fix.REPAIR``) or removed (``Fix.DROP``) without
   another call.

``call_structured`` runs this loop for any call. It never loops endlessly: at most ``max_corrections`` extra
model calls, and none once ``time_budget_ms`` is used up. An answer that still has a ``RETRY`` problem after
that is kept as the model gave it (the behaviour before contracts) and the problem is recorded.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict

from ..prompts import correction
from ..prompts.base import PromptTemplate

logger = logging.getLogger(__name__)

A = TypeVar("A", bound=BaseModel)
C = TypeVar("C")


class StrictModel(BaseModel):
    """Base of every answer model: no extra key is accepted."""

    model_config = ConfigDict(extra="forbid")


class Fix(StrEnum):
    RETRY = "retry"    # the model must fix it: one correction message
    REPAIR = "repair"  # Python fixes it safely
    DROP = "drop"      # Python removes the item


@dataclass(frozen=True)
class Problem:
    path: str          # where: "picks[1].code", "fields[0].evidence"
    code: str          # what: "not_offered", "evidence_not_in_message", …
    message: str       # plain words for the model
    fix: Fix


@dataclass(frozen=True)
class CallSpec(Generic[A, C]):
    name: str
    prompt: PromptTemplate
    answer: type[A]
    check: Callable[[A, C], list[Problem]]
    repair: Callable[[A, list[Problem], C], A]
    max_corrections: int = 1
    time_budget_ms: int = 15_000


@dataclass
class CallResult(Generic[A]):
    answer: A | None
    calls: int = 0                                  # model calls made, corrections included
    corrections: int = 0                            # correction messages sent
    problems: list[Problem] = field(default_factory=list)   # every problem seen, all attempts
    unresolved: list[Problem] = field(default_factory=list)  # RETRY problems left after the last attempt

    @property
    def problem_codes(self) -> list[str]:
        return [problem.code for problem in self.problems]


def to_json(answer: BaseModel) -> str:
    return json.dumps(answer.model_dump(mode="json"), ensure_ascii=False)


def call_structured(send: Callable[[list[dict[str, str]]], A | None], spec: CallSpec[A, C],
                    messages: list[dict[str, str]], context: C, *,
                    clock: Callable[[], float] = time.perf_counter) -> CallResult[A]:
    """Ask, check, correct once if needed, repair, and return the answer with what was found.

    ``send`` makes one model call (with its own network retries) and returns the parsed answer, or ``None``
    when there is none (a failed call, a refusal or an answer that does not match the schema)."""
    started = clock()
    result: CallResult[A] = CallResult(answer=None)
    conversation = list(messages)
    answer: A | None = None
    while True:
        reply = send(conversation)
        result.calls += 1
        if reply is None:
            if answer is None:
                return result  # no answer at all: the caller falls back, as before contracts
            break  # a correction call failed: keep the earlier answer
        answer = reply
        problems = spec.check(answer, context)
        result.problems += problems
        retry = [problem for problem in problems if problem.fix is Fix.RETRY]
        elapsed_ms = (clock() - started) * 1000
        if not retry or result.corrections >= spec.max_corrections or elapsed_ms >= spec.time_budget_ms:
            result.unresolved = retry
            break
        result.corrections += 1
        logger.info("contract_correction call=%s problems=%s", spec.name, ",".join(p.code for p in retry))
        conversation = [*conversation, {"role": "assistant", "content": to_json(answer)},
                        {"role": "user", "content": correction.render(retry)}]
    fixable = [problem for problem in spec.check(answer, context) if problem.fix is not Fix.RETRY]
    result.answer = spec.repair(answer, fixable, context) if fixable else answer
    if result.problems:
        logger.info("contract call=%s calls=%s problems=%s unresolved=%s", spec.name, result.calls,
                    ",".join(result.problem_codes), ",".join(p.code for p in result.unresolved))
    return result
