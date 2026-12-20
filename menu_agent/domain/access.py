"""Trusted actor context and session-access primitives.

This module deliberately does not parse client role fields or arbitrary role
headers. Production code must construct an ``ActorContext`` at a trusted
identity boundary; tests may inject verified contexts directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field

CUSTOMER_ROLE = "customer"
SALES_MANAGER_ROLE = "sales_manager"
CSO_ROLE = "cso"  # a CSO on the booking system's Live Chat page, verified like a Sales Manager

@dataclass(frozen=True)
class ActorContext:
    """The verified identity and role used by authorization decisions."""

    actor_id: str | None = None
    role: str = CUSTOMER_ROLE
    authenticated: bool = False
    name: str | None = field(default=None, compare=False)  # the signed-in user's name, for display only

    @classmethod
    def anonymous_customer(cls) -> ActorContext:
        return cls(actor_id=None, role=CUSTOMER_ROLE, authenticated=False)

    @classmethod
    def verified_customer(cls, actor_id: str) -> ActorContext:
        return cls(actor_id=actor_id, role=CUSTOMER_ROLE, authenticated=True)

    @classmethod
    def verified_sales_manager(cls, actor_id: str, name: str | None = None) -> ActorContext:
        return cls(actor_id=actor_id, role=SALES_MANAGER_ROLE, authenticated=True, name=name)

    @classmethod
    def verified_cso(cls, actor_id: str, name: str | None = None) -> ActorContext:
        return cls(actor_id=actor_id, role=CSO_ROLE, authenticated=True, name=name)

    @property
    def is_verified_sales_manager(self) -> bool:
        return (
            self.authenticated
            and bool(self.actor_id)
            and self.role == SALES_MANAGER_ROLE
        )

    @property
    def is_verified_cso(self) -> bool:
        return self.authenticated and bool(self.actor_id) and self.role == CSO_ROLE

    @property
    def catalogue_scope(self) -> str:
        """Return ``public``, ``private``, or ``none`` for fail-closed policy use.

        Owner decision a verified Sales Manager orders from the private menus only
        (``is_public = 0``), not from both; customers from the public menus only. The same
        recommendation rules apply to both, each over their own menus."""
        if self.is_verified_sales_manager:
            return "private"
        if self.role == CUSTOMER_ROLE or self.is_verified_cso:  # a CSO orders for a customer
            return "public"
        return "none"


class SessionAccessError(RuntimeError):
    """The supplied actor or capability cannot access a conversation session."""

