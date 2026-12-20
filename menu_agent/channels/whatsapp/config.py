"""WhatsApp Cloud API settings, read from the environment at call time.

Values come from the Meta app dashboard (WhatsApp → API Setup / Configuration, App settings → Basic).
Fill them in ``Menu_Agent/.env``; they are never logged.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

GRAPH_API_URL = "https://graph.facebook.com"
DEFAULT_GRAPH_VERSION = "v23.0"  # use the version shown on API Setup


class WhatsAppConfigurationError(RuntimeError):
    """A required WhatsApp setting is missing from .env."""


@dataclass(frozen=True)
class WhatsAppConfig:
    access_token: str      # WHATSAPP_ACCESS_TOKEN: temporary token from API Setup, later a system-user token
    phone_number_id: str   # WHATSAPP_PHONE_NUMBER_ID: API Setup (not the phone number itself)
    verify_token: str      # WHATSAPP_VERIFY_TOKEN: any string you choose; the same one in WhatsApp → Configuration
    app_secret: str        # WHATSAPP_APP_SECRET: App settings → Basic; empty skips the signature check (local tests)
    graph_version: str     # WHATSAPP_GRAPH_VERSION
    webhook_key: str = ""  # WHATSAPP_WEBHOOK_PATH_KEY: the webhook is /whatsapp/webhook/<key>; empty: /webhook

    @classmethod
    def from_env(cls) -> WhatsAppConfig:
        return cls(
            access_token=os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip(),
            phone_number_id=os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip(),
            verify_token=os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip(),
            app_secret=os.getenv("WHATSAPP_APP_SECRET", "").strip(),
            graph_version=os.getenv("WHATSAPP_GRAPH_VERSION", "").strip() or DEFAULT_GRAPH_VERSION,
            webhook_key=os.getenv("WHATSAPP_WEBHOOK_PATH_KEY", "").strip(),
        )

    @property
    def messages_url(self) -> str:
        return f"{GRAPH_API_URL}/{self.graph_version}/{self.phone_number_id}/messages"

    def require_sending(self) -> None:
        missing = [name for name, value in (("WHATSAPP_ACCESS_TOKEN", self.access_token),
                                            ("WHATSAPP_PHONE_NUMBER_ID", self.phone_number_id)) if not value]
        if missing:
            raise WhatsAppConfigurationError("Missing WhatsApp settings in .env: " + ", ".join(missing))


def whatsapp_config() -> WhatsAppConfig:
    return WhatsAppConfig.from_env()
