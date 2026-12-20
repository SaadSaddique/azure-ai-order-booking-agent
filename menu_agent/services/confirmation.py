"""Guarded order confirmation: the only route from a conversation to a booking write.

Only an exact confirmation phrase reaches the writer, and only after (1) a completeness
check, (2) revalidation of the selected catalogue against ``MenuService``, and (3) the
``SubmissionCoordinator`` (durable IN_PROGRESS, UNKNOWN blocks blind retries, SUBMITTED never
writes twice). Without an injected store and writer, confirmation refuses to write.
Channel independent. (Moved from ``ChatService`` on.) Once an order is saved, the booking hand-off
(``integrations.booking_handoff``) emails it to the booking system, in the background.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from menu_agent.domain.access import ActorContext
from menu_agent.integrations.fabric.connection import (
    FabricConnectionError,
    safe_error_category,
)
from menu_agent.services.menu_service import MenuService
from menu_agent.services.submission import (
    SubmissionCoordinator,
    SubmissionResult,
    SubmissionStatus,
    SubmissionStoreError,
)

from ..domain.dependencies import clear_group_selection, clear_menu_selection
from ..domain.policies import is_confirmation
from ..domain.readiness import missing_for_confirmation

# Submission states in which the conversation may not change or re-submit the order.
BLOCKING_STATUSES = frozenset({
    SubmissionStatus.SUBMISSION_IN_PROGRESS.value,
    SubmissionStatus.SUBMISSION_UNKNOWN.value,
    SubmissionStatus.SUBMITTED.value,
})

Outcome = tuple[str, str, dict[str, str]]  # (order_persistence, customer text, diagnostic)

CATALOGUE_CHECK_FAILED = ("I couldn't verify the latest menu information. Your draft is saved, and no new "
                          "order confirmation was completed.")
IN_PROGRESS = "Your order submission is already being processed. Please wait a moment before checking again."
UNKNOWN = ("I couldn't verify whether the order submission completed. Your order details are saved. "
           "Please do not retry until the submission has been checked by our team.")
NOT_STARTED = "I couldn't start the order submission safely. Your order details are saved; please try again shortly."


def _diagnostic(phase: str, result: str, category: str) -> dict[str, str]:
    return {"operation": "confirm_order", "phase": phase, "result": result, "error_category": category}


class ConfirmationService:
    def __init__(self, menu_service: MenuService, coordinator: SubmissionCoordinator,
                 lock_for: Callable[[str], threading.Lock], handoff: Any = None) -> None:
        self.menu_service = menu_service
        self.coordinator = coordinator
        self._lock_for = lock_for
        self.handoff = handoff  # integrations.booking_handoff.BookingHandoff, or None (no hand-off email)

    def status(self, session_id: str) -> str | None:
        """The stored submission status of the session (``None`` when not configured or none yet)."""
        if not self.coordinator.configured:
            return None
        try:
            record = self.coordinator.current(session_id)
        except SubmissionStoreError:
            return "STORE_UNAVAILABLE"
        return record.status.value if record else None

    def guarded_turn(self, session_id: str, state: dict[str, Any], message: str,
                     actor: ActorContext, channel: str | None = None) -> Outcome | None:
        """Handle a review-stage message; ``None`` means "not a confirmation, continue the review"."""
        confirming = is_confirmation(message)
        with self._lock_for(session_id):
            existing = self.coordinator.resolve_existing(session_id)
            if existing is not None:
                if existing.outcome in {"not_configured", "store_error"} and not confirming:
                    return None
                return self._reply(state, existing)
            if not confirming:
                return None
            missing = missing_for_confirmation(state)
            state["missing_fields"] = missing
            if missing:
                return ("not_requested", "Your order still needs: " + ", ".join(missing) + ".",
                        _diagnostic("completeness_validation", "blocked", "missing_information"))
            try:
                validation = self.menu_service.validate_state_catalogue(state, actor)
            except FabricConnectionError as error:
                return ("failed", CATALOGUE_CHECK_FAILED,
                        _diagnostic("catalogue_validation", "failed", safe_error_category(error)))
            if validation["status"] != "valid":
                return ("not_requested", self._catalogue_changed(state, validation),
                        _diagnostic("catalogue_validation", "blocked", str(validation["status"])))
            result = self.coordinator.submit(session_id, state)
            outcome = self._reply(state, result)
            if result.outcome == "submitted" and self.handoff is not None:  # saved now (not a repeat)
                self.handoff.send(str(state["fabric_order_id"]), session_id, state, channel=channel)
            return outcome

    def _catalogue_changed(self, state: dict[str, Any], validation: dict[str, Any]) -> str:
        """Bring the order back to the step that needs a new choice and say why."""
        status = validation["status"]
        if status == "group_unavailable":
            clear_group_selection(state)
            state["stage"] = "menu_group"
            options = self.menu_service.option_labels(validation.get("groups", []))
            return ("The selected menu group is no longer available for this actor. Please choose an approved menu "
                    f"group: {', '.join(options) if options else 'No approved menu groups are currently available.'}")
        if status == "menu_unavailable":
            clear_menu_selection(state)
            state["stage"] = "menu"
            options = self.menu_service.option_labels(validation.get("menus", []))
            return ("The selected menu is no longer available under the selected group. Please choose an approved "
                    f"menu: {', '.join(options) if options else 'No approved menus are currently available.'}")
        if status == "dishes_unavailable":
            state.update(dishes=[], stage="dish")
            return ("One or more selected dishes are no longer available. "
                    "Please choose the current approved dishes again before confirming.")
        if status == "material_catalogue_changed":
            state.update(menu_group_record=validation["group"], menu_record=validation["menu"],
                         dishes=validation.get("selected_dishes", []), catalogue_reconfirmation_required=True)
            return ("Approved catalogue details changed since this selection was made. The current catalogue values "
                    "were refreshed. Please review the order and reply Confirm again to reconfirm it.")
        if status == "addons_unavailable":
            active = {tuple(key) for key in validation.get("active_addons") or []}
            kept = [a for a in state.get("addons") or [] if (str(a.get("reference_domain")),
                    str(a.get("reference_code")), str(a.get("parent_code"))) in active]
            state.update(addons=kept, stage="complete")
            return ("Some selected add-ons are no longer available and were removed. Please review the order and "
                    "confirm again.")
        return "The catalogue selection needs review before confirmation."

    @staticmethod
    def _reply(state: dict[str, Any], result: SubmissionResult) -> Outcome:
        diagnostic = {"operation": "confirm_order", "phase": "submission_state", "result": result.outcome,
                      "submission_status": result.status.value if result.status else "none"}
        if result.error_category:
            diagnostic["error_category"] = result.error_category
        if result.outcome in {"submitted", "duplicate"} and result.order_id:
            state["fabric_order_id"] = int(result.order_id) if result.order_id.isdigit() else result.order_id
            state["order_status"] = "CONFIRMED"
            state["catalogue_reconfirmation_required"] = False
        if result.outcome == "submitted":
            return ("saved", f"The order has been confirmed and saved. Confirmation ID: {state['fabric_order_id']}.",
                    diagnostic)
        if result.outcome == "duplicate":
            return ("already_confirmed", "This order has already been confirmed. No duplicate submission was created.",
                    diagnostic)
        if result.outcome == "blocked":
            return ("in_progress", IN_PROGRESS, diagnostic)
        if result.outcome == "unknown":
            return ("unknown", UNKNOWN, diagnostic)
        if result.outcome == "invalid":
            return ("not_requested", "Your order needs attention before it can be submitted: "
                    + ", ".join(result.problems) + ".", diagnostic)
        if result.outcome == "failed":
            text = ("We checked and your earlier submission was not completed. "
                    "Your order details are saved; reply Confirm to submit it again."
                    if result.error_category == "reconciled_not_found" else
                    "The order could not be submitted. Your order details are saved; reply Confirm to try again.")
            return ("failed", text, diagnostic)
        return ("failed", NOT_STARTED, diagnostic)
