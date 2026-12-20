"""Answer contracts for every model call: schema, the prompt's rules, and one correction.

``base`` holds the shared loop (``call_structured``); ``understanding`` and ``recommendation`` hold each call's
answer models, rule checks and repairs.
"""

from .base import CallResult, CallSpec, Fix, Problem, StrictModel, call_structured

__all__ = ["CallResult", "CallSpec", "Fix", "Problem", "StrictModel", "call_structured"]
