"""
Telegram alert for a login approved on the OAuth consent page.

The bot token is part of Telegram's request URL, and an ``httpx`` error can carry that
URL. So failures are reported by status code or error type, never by the error's text.
"""

from __future__ import annotations

import httpx

from broker.config import LoginAlertConfig

_SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"
_TIMEOUT_SECONDS = 5.0
_HTTP_OK = 200


class LoginAlertError(Exception):
    """Telegram did not accept the alert. ``str(exc)`` is a short reason, safe to show."""


async def send_login_alert(config: LoginAlertConfig, connector: str) -> None:
    """Tell the owner that a login for ``connector`` was approved, or raise ``LoginAlertError``.

    ``connector`` must be the name the broker resolved itself. Nothing the caller chose
    (client name, state, scope) belongs in the text: it could be used to explain the
    alert away.
    """
    message = {
        "chat_id": config.telegram_chat_id,
        # The quoted heading is in README.md. Keep the two the same.
        "text": f"MCP broker: a login for the {connector} connector was just approved. "
        "If that wasn't you, stop the broker and follow \"If an alert wasn't you\" in its README.",
    }
    url = _SEND_URL.format(token=config.telegram_bot_token)
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.post(url, json=message)
    except httpx.HTTPError as exc:
        raise LoginAlertError(type(exc).__name__) from None
    if response.status_code != _HTTP_OK or not _says_ok(response):
        raise LoginAlertError(f"HTTP {response.status_code}")


def _says_ok(response: httpx.Response) -> bool:
    try:
        answer = response.json()
    except ValueError:
        return False
    return isinstance(answer, dict) and answer.get("ok") is True
