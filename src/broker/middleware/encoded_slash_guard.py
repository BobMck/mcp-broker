"""
Encoded-slash guard.

Edge proxies match their rules against the URL path with percent-encoded slashes
left encoded: Cloudflare sees ``/oauth%2Fauthorize`` as a different path from
``/oauth/authorize``, so a Cloudflare Access application (or WAF rule) on
``/oauth/authorize`` does not apply to it. Uvicorn, however, percent-decodes the
whole path before Starlette routes it, so the same request lands on the
``/oauth/authorize`` handler. That edge/origin disagreement let a request skip the
Access gate on the OAuth consent page (found and verified live 2026-11-29).

No broker route needs an encoded ``/`` inside the path, so any request whose raw
path contains ``%2F`` (either case) is refused before routing. The query string
is deliberately not inspected: OAuth ``redirect_uri`` values legitimately carry
``%2F``.

Pure ASGI (not ``BaseHTTPMiddleware``) so it adds nothing to the proxy's
streaming responses — it either answers 400 up front or passes the request
through untouched.

This is defense-in-depth behind the recommended edge rule (a Cloudflare WAF
custom rule blocking ``%2F`` in the path).
"""

from __future__ import annotations

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_ENCODED_SLASH = b"%2f"


class EncodedSlashGuardMiddleware:
    """400s any HTTP request whose raw path contains a percent-encoded slash."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and _ENCODED_SLASH in (scope.get("raw_path") or b"").lower():
            response = JSONResponse({"error": "Bad Request"}, status_code=400)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
