"""
The Monzo login pages: /monzo/login, /monzo/callback and /monzo/status.

These paths skip the broker-key check because a browser cannot send one. Instead every
request must carry a valid Cloudflare Access login for an allow-listed email, checked
here with the same verifier and settings as the OAuth consent page
(``broker.oauth.consent_access_gate``). Unlike the consent page, an unset gate means
nobody gets in: otherwise a stranger could connect their own Monzo account.
"""

from __future__ import annotations

import html
from functools import lru_cache
from typing import Literal

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from broker.config import BrokerConfig
from broker.services.access_jwt import AccessJwtError, AccessJwtVerifier
from broker.services.inbound_oauth_helpers import audit_log_oauth_event
from connectors.monzo import adapter
from connectors.monzo.config import MonzoError

Page = Literal["login", "callback", "status"]

_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
_STYLE = (
    "body{font:17px/1.5 system-ui,sans-serif;max-width:34rem;margin:12vh auto;padding:0 1.25rem}"
    "h1{font-size:1.5rem}"
)
_LOGIN_LINK = '<p><a href="/monzo/login">Log in to Monzo</a></p>'
_RELOAD_SECONDS = 3


async def handle(page: Page, request: Request, broker: BrokerConfig) -> Response:
    refusal = await _gate(request, broker)
    if refusal is not None:
        return refusal
    callback_url = f"{broker.public_url}monzo/callback"
    try:
        if page == "login":
            target = await adapter.SERVICE.start_login(callback_url)
            return RedirectResponse(target, status_code=302, headers=_HEADERS)
        if page == "callback":
            return await _callback(request, callback_url)
    except MonzoError as problem:
        return _html("Monzo login failed", html.escape(str(problem)), _LOGIN_LINK, status=400)
    return _status()


async def _callback(request: Request, callback_url: str) -> Response:
    code, state = request.query_params.get("code"), request.query_params.get("state")
    if not code or not state:
        raise MonzoError("Monzo did not complete the login. Please start again")
    await adapter.SERVICE.complete_login(code, state, callback_url)
    # Redirect so the one-time code does not stay in the address bar or history.
    return RedirectResponse("/monzo/status", status_code=303, headers=_HEADERS)


def _status() -> Response:
    service = adapter.SERVICE
    match service.stage:
        case "approval":
            return _html(
                "Open the Monzo app",
                "Monzo has sent you a notification. Open it and approve access. "
                "This page moves on by itself, and your history only downloads in full "
                "if you approve within a few minutes.",
                reload=True,
            )
        case "downloading":
            return _html(
                "Downloading your history", "Approved. This can take a minute or two.", reload=True
            )
        case "ready":
            return _html(
                "Monzo is connected", "Your history is downloaded. You can close this page."
            )
        case "failed":
            return _html("Try again", html.escape(service.problem), _LOGIN_LINK)
        case _:
            return _html("Monzo", "No login is in progress.", _LOGIN_LINK)


# === GATE ===


@lru_cache(maxsize=1)
def _verifier(team_domain: str, audience: str, emails: tuple[str, ...]) -> AccessJwtVerifier:
    """Kept between requests so Cloudflare's signing keys stay cached."""
    return AccessJwtVerifier(team_domain, audience, list(emails))


async def _gate(request: Request, broker: BrokerConfig) -> Response | None:
    gate = broker.oauth.consent_access_gate
    if gate is None:
        return _html(
            "Not available",
            "Set broker.oauth.consent_access_gate first: it is what limits this page to you.",
            status=403,
        )
    verifier = _verifier(gate.team_domain, gate.audience, tuple(gate.allowed_emails))
    try:
        await verifier.verify(request.headers.get("cf-access-jwt-assertion", ""))
    except AccessJwtError as reason:
        audit_log_oauth_event("monzo_gate_denied", reason=str(reason))
        return _html(
            "Sign-in required", "Open this page through the broker's Cloudflare login.", status=403
        )
    return None


# === HTML ===


def _html(  # noqa: PLR0913 -- one small template; two of the five are keyword-only flags
    title: str, text: str, extra: str = "", *, status: int = 200, reload: bool = False
) -> HTMLResponse:
    """``text`` and ``extra`` are trusted or already-escaped HTML."""
    refresh = f'<meta http-equiv="refresh" content="{_RELOAD_SECONDS}">' if reload else ""
    return HTMLResponse(
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">{refresh}'
        f"<title>{title}</title><style>{_STYLE}</style></head>"
        f"<body><h1>{title}</h1><p>{text}</p>{extra}</body></html>",
        status_code=status,
        headers=_HEADERS,
    )
