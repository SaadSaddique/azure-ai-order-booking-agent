"""Model access for the graph: one structured ``UnderstandingProposal`` per eligible turn.

The model only proposes (intent, action, field candidates, catalogue references);
Python validates and decides. The graph never asks the model for customer-facing prose.
Since every answer goes through its contract (``contracts/understanding.py``): the prompt's rules
are checked, one correction is sent when the model must fix something, and the rest is repaired.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Protocol

import openai
from pydantic import ValidationError

from ...contracts import understanding as contract
from ...contracts.base import CallSpec, call_structured
from ...domain.context import ContextProjection
from ...domain.understanding import UnderstandingProposal
from ...prompts import understanding as understanding_prompt
from ...prompts.understanding import PROMPT_VERSION, render_messages

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# structured understanding model
# --------------------------------------------------------------------------

DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_ATTEMPTS = 2  # one retry, transient errors only


@dataclass(frozen=True)
class UnderstandingResult:
    """Outcome of one logical understanding call (possibly 2 HTTP attempts)."""

    status: str  # ok | timeout | connection | rate_limited | server_error | invalid_request | invalid_output | refused | error
    proposal: UnderstandingProposal | None
    attempts: int
    latency_ms: float
    prompt_version: str = PROMPT_VERSION
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None  # part of output_tokens: the model's thinking before the answer
    corrections: int = 0                 # correction messages sent (contracts)
    problems: tuple[str, ...] = ()       # rule problems found in the model's answers


class UnderstandingModel(Protocol):
    def understand(self, message: str, context: ContextProjection) -> UnderstandingResult: ...


_RETRYABLE = {"timeout", "connection", "rate_limited", "server_error"}
UNDERSTANDING_CONTRACT = CallSpec("understanding", understanding_prompt.PROMPT, UnderstandingProposal, contract.check,
                                  contract.repair)


def failure_cause(error: BaseException) -> str:
    """The exception chain, for the log: a "connection" category alone cannot say what failed."""
    chain, current = [], error
    while current is not None and len(chain) < 4:
        chain.append(type(current).__name__)
        last, current = current, current.__cause__ or current.__context__
    return f"{' < '.join(chain)}: {str(last)[:160]}"


def classify_model_error(error: BaseException) -> str:
    """Map SDK/parse exceptions to safe categories (no message text kept)."""
    if isinstance(error, openai.APITimeoutError):
        return "timeout"
    if isinstance(error, openai.APIConnectionError):
        return "connection"
    if isinstance(error, openai.RateLimitError):
        return "rate_limited"
    if isinstance(error, openai.InternalServerError):
        return "server_error"
    if isinstance(error, openai.BadRequestError):
        return "invalid_request"
    if isinstance(error, (ValidationError, ValueError, openai.LengthFinishReasonError,
                          openai.ContentFilterFinishReasonError)):
        return "invalid_output"
    return "error"


class AzureUnderstandingModel:
    """``responses.parse`` with the existing OpenAI/Azure client and deployment."""

    def __init__(
        self,
        client: Any,
        deployment: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        reasoning_effort: str | None = None,
        clock: Any = time.perf_counter,
    ) -> None:
        self._client = client.with_options(timeout=timeout_seconds, max_retries=0)
        self._deployment = deployment
        self._max_attempts = max(1, max_attempts)
        # None: the model's default reasoning effort; e.g. "low" thinks less before answering (faster).
        self._options = {"reasoning": {"effort": reasoning_effort}} if reasoning_effort else {}
        self._clock = clock

    def understand(self, message: str, context: ContextProjection) -> UnderstandingResult:
        started = self._clock()
        tally: dict[str, Any] = {"attempts": 0, "status": "error", "input": None, "output": None, "reasoning": None}

        def send(conversation: list[dict[str, str]]) -> UnderstandingProposal | None:
            """One model answer (network errors retried); None when there is none."""
            for _ in range(self._max_attempts):
                tally["attempts"] += 1
                try:
                    response = self._client.responses.parse(model=self._deployment, input=conversation,
                                                            text_format=UnderstandingProposal, **self._options)
                except Exception as error:  # noqa: BLE001 - classified, never re-raised
                    tally["status"] = classify_model_error(error)
                    logger.warning("understanding_call_failed category=%s attempt=%s cause=%s", tally["status"],
                                   tally["attempts"], failure_cause(error))
                    if tally["status"] not in _RETRYABLE:
                        return None
                    continue
                usage = getattr(response, "usage", None)
                for key, value in (("input", getattr(usage, "input_tokens", None)),
                                   ("output", getattr(usage, "output_tokens", None)),
                                   ("reasoning", getattr(getattr(usage, "output_tokens_details", None),
                                                         "reasoning_tokens", None))):
                    if isinstance(value, int):
                        tally[key] = (tally[key] or 0) + value  # a correction adds its tokens
                parsed = getattr(response, "output_parsed", None)
                if not isinstance(parsed, UnderstandingProposal):
                    tally["status"] = "refused"
                    return None
                tally["status"] = "ok"
                return parsed
            return None

        # the answer contract: schema + the prompt's rules + one correction at most
        called = call_structured(send, UNDERSTANDING_CONTRACT, render_messages(message, context),
                                 {"message": message, "context": context.model_dump()}, clock=self._clock)
        elapsed = (self._clock() - started) * 1000
        if called.answer is None:
            return UnderstandingResult(tally["status"], None, tally["attempts"], elapsed)
        return UnderstandingResult("ok", called.answer, tally["attempts"], elapsed, input_tokens=tally["input"],
                                   output_tokens=tally["output"], reasoning_tokens=tally["reasoning"],
                                   corrections=called.corrections, problems=tuple(called.problem_codes))
