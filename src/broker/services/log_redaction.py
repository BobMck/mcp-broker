"""
Keep credentials that travel in URLs out of the logs.

Two loggers write full request URLs at INFO:

- ``uvicorn.access`` logs inbound paths with their query string, so every OAuth callback
  would record its authorization code and state.
- ``httpx`` logs outbound URLs, which for some providers carry an API key or account ID.
"""

from __future__ import annotations

import logging

_PATH_ARG = 2  # uvicorn.access args: client, method, full path, HTTP version, status


class _CallbackQueryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) > _PATH_ARG:
            path, mark, _ = str(args[_PATH_ARG]).partition("?")
            if mark and path.endswith("/callback"):
                record.args = (*args[:_PATH_ARG], f"{path}?[redacted]", *args[_PATH_ARG + 1 :])
        return True


def install() -> None:
    """Idempotent. Call after logging is configured."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(existing, _CallbackQueryFilter) for existing in access.filters):
        access.addFilter(_CallbackQueryFilter())
    logging.getLogger("httpx").setLevel(logging.WARNING)
