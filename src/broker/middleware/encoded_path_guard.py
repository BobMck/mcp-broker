"""
Encoded-path guard.

Edge proxies match their rules against a *normalized* URL path that differs from
the one Starlette routes on. Cloudflare decodes percent-encoded unreserved
characters (letters, digits, ``-._~``) but leaves reserved ones such as ``/``
encoded. Uvicorn percent-decodes the whole path before routing. So:

- ``/oauth%2Fauthorize`` does not match a Cloudflare Access application (or WAF
  rule) on ``/oauth/authorize``, yet lands on the ``/oauth/authorize`` handler.
  This let a request skip the Access gate on the OAuth consent page (found and
  verified live 2026-11-29).
- ``/oauth/%61uthorize`` is caught at the edge only while Cloudflare's URL
  normalization is on. If it were ever turned off, it would slip past in the
  same way.

This guard refuses, before routing, any request whose raw path contains:

- an encoded ``/`` (``%2F``) or ``\\`` (``%5C``) — path separators the edge and
  the origin interpret differently; or
- an encoded *unreserved* character — RFC 3986 §2.3 says URI producers should
  never encode these, so only an evasion attempt sends them.

Encoded reserved characters (e.g. ``%3A`` for ``:``) and non-ASCII bytes are
allowed: the edge and the origin agree on them. The query string is not
inspected (OAuth ``redirect_uri`` values legitimately carry ``%2F``). A request
with no ``raw_path`` in its scope is refused too, so swapping the ASGI server
cannot silently disable the check.

Pure ASGI (not ``BaseHTTPMiddleware``) so it adds nothing to the proxy's
streaming responses — it either answers 400 up front or passes the request
through untouched.

Defense-in-depth behind the recommended edge rule (a Cloudflare WAF custom rule
blocking ``%2F`` in the path) and Cloudflare's URL normalization.
"""

from __future__ import annotations

import re

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# %2F "/", %5C "\" and every unreserved character: digits %30-%39, A-Z %41-%5A,
# a-z %61-%7A, "-" %2D, "." %2E, "_" %5F, "~" %7E.
_AMBIGUOUS_ENCODING = re.compile(
    rb"%(?:2[def]|3[0-9]|4[1-9a-f]|5[0-9acf]|6[1-9a-f]|7[0-9ae])", re.IGNORECASE
)


class EncodedPathGuardMiddleware:
    """400s HTTP requests whose raw path holds an encoding the edge reads differently."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            raw_path = scope.get("raw_path")
            if raw_path is None or _AMBIGUOUS_ENCODING.search(raw_path):
                response = JSONResponse({"error": "Bad Request"}, status_code=400)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
