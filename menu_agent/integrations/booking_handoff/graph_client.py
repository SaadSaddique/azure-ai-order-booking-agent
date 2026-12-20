"""Microsoft Graph: an app-only token (credentials) and ``sendMail`` from the sender mailbox.

Only the HTTP status and Graph's error code are kept on failure; the secret and the token are never logged.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from .config import HandoffSettings
from .email_body import CATEGORY, HEADER_NAME, HEADER_VALUE

LOGIN = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
SEND = "https://graph.microsoft.com/v1.0/users/{sender}/sendMail"
SCOPE = "https://graph.microsoft.com/.default"
TIMEOUT = 20.0


class GraphSendError(RuntimeError):
    """Sending failed. ``transient``: worth another try (throttling, server or network error)."""

    def __init__(self, message: str, *, transient: bool) -> None:
        super().__init__(message)
        self.transient = transient


def _error(response: httpx.Response, step: str) -> GraphSendError:
    try:
        detail = response.json()
        code = (detail.get("error") or {}).get("code") if isinstance(detail.get("error"), dict) \
            else detail.get("error")
    except ValueError:
        code = None
    transient = response.status_code == 429 or response.status_code >= 500
    return GraphSendError(f"{step} failed: HTTP {response.status_code}" + (f" ({code})" if code else ""),
                          transient=transient)


class GraphMailClient:
    def __init__(self, settings: HandoffSettings, http: httpx.Client | None = None,
                 clock: Any = time.monotonic) -> None:
        self.settings = settings
        self.http = http or httpx.Client(timeout=TIMEOUT)
        self.clock = clock
        self._token: str | None = None
        self._expires = 0.0

    def _access_token(self) -> str:
        if self._token and self.clock() < self._expires:
            return self._token
        s = self.settings
        try:
            response = self.http.post(LOGIN.format(tenant=s.tenant_id), data={
                "client_id": s.client_id, "client_secret": s.client_secret,
                "scope": SCOPE, "grant_type": "client_credentials"})
        except httpx.HTTPError as error:
            raise GraphSendError(f"token request failed: {type(error).__name__}", transient=True) from None
        if response.status_code != 200:
            raise _error(response, "token request")
        data = response.json()
        self._token = str(data["access_token"])
        self._expires = self.clock() + max(int(data.get("expires_in", 3600)) - 120, 60)
        return self._token

    def send(self, subject: str, body: str) -> None:
        """Send one email from the sender to the recipient. Graph answers 202 when accepted.

        HTML bodies go as HTML (records made before are plain text and go as text). Every email
        carries the ``X-Menu-Agent`` header and the "Menu Agent" Outlook category."""
        s = self.settings
        kind = "HTML" if body.lstrip().startswith("<") else "Text"
        message = {"message": {"subject": subject, "body": {"contentType": kind, "content": body},
                               "toRecipients": [{"emailAddress": {"address": s.recipient}}],
                               "categories": [CATEGORY],
                               "internetMessageHeaders": [{"name": HEADER_NAME, "value": HEADER_VALUE}]},
                   "saveToSentItems": True}
        try:
            response = self.http.post(SEND.format(sender=s.sender), json=message,
                                      headers={"Authorization": f"Bearer {self._access_token()}"})
        except httpx.HTTPError as error:
            raise GraphSendError(f"sendMail failed: {type(error).__name__}", transient=True) from None
        if response.status_code == 401:
            self._token = None  # an expired token: the next try gets a new one
        if response.status_code != 202:
            raise _error(response, "sendMail")
