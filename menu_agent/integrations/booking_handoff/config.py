"""Hand-off settings from the environment (``.env``; app.py loads it at start).

confirmed orders go to the booking system's intake API as JSON.

* ``HANDOFF_ENABLED`` is the switch: anything but "true" means nothing is sent (the order is still confirmed, and
  the skipped hand-off is recorded). ``HANDOFF_EMAIL_ENABLED`` is still read when ``HANDOFF_ENABLED`` is not set.
* ``HANDOFF_METHOD``: ``api`` (default) posts the JSON to ``BOOKING_INTAKE_BASE_URL`` with
  ``BOOKING_INTAKE_API_KEY``; ``email`` sends the older HTML email through Microsoft Graph (an Entra app with the
  ``Mail.Send`` application permission), kept until the API is in use.
* ``BOOKING_STATUS_API_KEY``: the same secret as the booking system's
  ``MENU_AGENT_STATUS_KEY``, for its order status API at ``BOOKING_INTAKE_BASE_URL``. Empty: no status is looked up.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parents[3] / "data" / "booking_handoff_outbox.db"
API, EMAIL = "api", "email"

_EMAIL_REQUIRED = {
    "HANDOFF_EMAIL_FROM": "sender",
    "HANDOFF_EMAIL_TO": "recipient",
    "GRAPH_TENANT_ID": "tenant_id",
    "GRAPH_CLIENT_ID": "client_id",
    "GRAPH_CLIENT_SECRET": "client_secret",
}
_API_REQUIRED = {
    "BOOKING_INTAKE_BASE_URL": "intake_base_url",
    "BOOKING_INTAKE_API_KEY": "intake_api_key",
}


@dataclass(frozen=True)
class HandoffSettings:
    enabled: bool = False
    sender: str = ""
    recipient: str = ""
    tenant_id: str = ""
    client_id: str = ""
    client_secret: str = field(default="", repr=False)  # never printed or logged
    method: str = EMAIL
    intake_base_url: str = ""
    intake_api_key: str = field(default="", repr=False)  # never printed or logged
    status_api_key: str = field(default="", repr=False)  # never printed or logged

    @classmethod
    def from_env(cls) -> HandoffSettings:
        values = {attr: os.getenv(name, "").strip() for name, attr in {**_EMAIL_REQUIRED, **_API_REQUIRED}.items()}
        switch = os.getenv("HANDOFF_ENABLED")
        if switch is None or not switch.strip():
            switch = os.getenv("HANDOFF_EMAIL_ENABLED", "")
        method = os.getenv("HANDOFF_METHOD", "").strip().lower() or API
        return cls(enabled=switch.strip().lower() == "true", method=method,
                   status_api_key=os.getenv("BOOKING_STATUS_API_KEY", "").strip(), **values)

    def missing(self) -> list[str]:
        """Names of the settings this method still needs (the values themselves are never returned)."""
        if self.method not in (API, EMAIL):
            return ["HANDOFF_METHOD (api or email)"]
        required = _API_REQUIRED if self.method == API else _EMAIL_REQUIRED
        return [name for name, attr in required.items() if not getattr(self, attr)]


def database_path(folder: Path | None = None) -> Path:
    """Where the hand-off records are kept: ``HANDOFF_DB_PATH``, else ``booking_handoff_outbox.db`` in ``folder`` (the
    app passes its local database's folder), else in ``data/``."""
    configured = os.getenv("HANDOFF_DB_PATH", "").strip()
    if configured:
        return Path(configured)
    return Path(folder) / DEFAULT_DB.name if folder else DEFAULT_DB
