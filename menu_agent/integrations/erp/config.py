"""ERP API settings from the environment (``.env``; app.py loads it at start).

the Menu Agent calls ERP's ``POST api/CustomerLookup`` to find
existing customers for the booking system. ``ERP_API_URI`` is the base URL; ``ERP_API_KEY``
is a secret sent as the ``apikey`` header on every ERP request and is never logged. Both are
separate from the Menu Agent's own ``MENU_AGENT_MATCH_API_KEY``. Either empty: the lookup is
unconfigured, and the endpoint answers 503.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

URI_SETTING, KEY_SETTING = "ERP_API_URI", "ERP_API_KEY"


@dataclass(frozen=True)
class ErpSettings:
    base_url: str = ""
    api_key: str = field(default="", repr=False)  # secret: never printed or logged

    @classmethod
    def from_env(cls) -> ErpSettings:
        return cls(base_url=os.getenv(URI_SETTING, "").strip(), api_key=os.getenv(KEY_SETTING, "").strip())

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def missing(self) -> list[str]:
        """Names of the settings still needed (the values themselves are never returned)."""
        return [name for name, value in ((URI_SETTING, self.base_url), (KEY_SETTING, self.api_key)) if not value]
