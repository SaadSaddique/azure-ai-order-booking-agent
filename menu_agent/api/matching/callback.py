"""Deliver matching results to the caller's callback endpoint.

The async design: we accept the request, run matching, then POST the result
(success or failure) to the caller's own callback API. The callback URL and its auth
value come from configuration only, never from the request body, so this cannot be
pointed at an arbitrary host by a caller.

Uses the standard library (no new dependency). A few bounded, backed-off attempts;
a persistent failure is logged, not raised, because the caller is not waiting on us.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any

from . import config

logger = logging.getLogger(__name__)


def post_results(payload: dict[str, Any]) -> bool:
    """POST ``payload`` to the configured callback. Return whether it was delivered.

    When no callback URL is configured (e.g. before the caller has shared theirs),
    the result is logged and skipped rather than treated as an error.
    """
    url = config.callback_url()
    request_id = payload.get("request_id")
    if not url:
        logger.warning("match_callback_skipped reason=no_callback_url request_id=%s", request_id)
        return False

    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    auth_value = config.callback_auth_value()
    if auth_value:
        headers[config.callback_auth_header()] = auth_value

    attempts = config.callback_retries() + 1
    timeout = config.timeout_seconds()
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
            if 200 <= int(status) < 300:
                logger.info("match_callback_delivered request_id=%s status=%s attempt=%s",
                            request_id, status, attempt)
                return True
            logger.warning("match_callback_rejected request_id=%s status=%s attempt=%s",
                           request_id, status, attempt)
        except (urllib.error.URLError, OSError, ValueError) as error:
            logger.warning("match_callback_error request_id=%s category=%s attempt=%s",
                           request_id, type(error).__name__, attempt)
        if attempt < attempts:
            time.sleep(min(2 ** (attempt - 1), 8))
    logger.error("match_callback_failed request_id=%s attempts=%s", request_id, attempts)
    return False
