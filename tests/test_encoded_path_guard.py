"""Encoded-path guard — ambiguous percent-encoding in the path must never reach a route.

Regression for a live bypass (2026-11-29): Cloudflare Access gated
/oauth/authorize, but /oauth%2Fauthorize slipped past the edge (which leaves
%2F encoded) and was routed to the consent handler after uvicorn decoded it.
Encoded letters (/oauth/%61uthorize) are only caught at the edge while
Cloudflare's URL normalization is on, so the origin refuses them too.
"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from broker.middleware.encoded_path_guard import EncodedPathGuardMiddleware


def _client() -> TestClient:
    async def authorize(request):  # noqa: ANN001, ANN202 -- test stub
        return PlainTextResponse("consent-page")

    async def proxy(request):  # noqa: ANN001, ANN202 -- test stub
        return PlainTextResponse("proxy-ok")

    async def admin_key(request):  # noqa: ANN001, ANN202 -- test stub
        return PlainTextResponse(request.path_params["app_key"])

    app = Starlette(
        routes=[
            Route("/oauth/authorize", authorize, methods=["GET", "POST"]),
            Route("/proxy/{connector_name}/{path:path}", proxy, methods=["GET", "POST"]),
            Route("/admin/keys/{app_key:path}/rotate", admin_key, methods=["POST"]),
        ]
    )
    app.add_middleware(EncodedPathGuardMiddleware)
    return TestClient(app)


@pytest.mark.parametrize(
    "path",
    [
        "/oauth%2Fauthorize",  # encoded slash: the live bypass
        "/oauth%2fauthorize",
        "/oauth/%61uthorize",  # encoded letters: edge-safe only while normalization is on
        "/%6Fauth/authorize",
        "/oauth/authoriz%65",
        "/oauth/%41uthorize",  # upper-case letter range
    ],
)
def test_ambiguous_encodings_cannot_reach_the_consent_page(path: str) -> None:
    client = _client()
    for response in (client.get(path), client.post(path, data={"action": "approve"})):
        assert response.status_code == 400
        assert "consent-page" not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/proxy/gcp%2F..%2Fadmin/mcp",  # encoded slash
        "/proxy/gcp/%2E%2E/%2E%2E/x",  # encoded dot segments
        "/proxy/gcp/a%5Cb",  # encoded backslash
        "/proxy/gcp/%7Euser",  # encoded tilde (unreserved)
        "/proxy/gcp/%5Fx",  # encoded underscore (unreserved)
        "/proxy/gcp/%2Dx",  # encoded hyphen (unreserved)
        "/proxy/gcp/%39",  # encoded digit
    ],
)
def test_ambiguous_encodings_in_proxy_paths_are_rejected(path: str) -> None:
    response = _client().get(path)
    assert response.status_code == 400
    assert "proxy-ok" not in response.text


def test_plain_paths_are_untouched() -> None:
    client = _client()
    assert client.get("/oauth/authorize").text == "consent-page"
    assert client.post("/proxy/gcp/mcp").text == "proxy-ok"
    assert client.post("/admin/keys/my_company:app1/rotate").text == "my_company:app1"


def test_legitimate_reserved_and_non_ascii_encodings_are_allowed() -> None:
    client = _client()
    # %3A (":") is a reserved character: Cloudflare and uvicorn agree on it.
    assert client.post("/admin/keys/my_company%3Aapp1/rotate").text == "my_company:app1"
    # Non-ASCII (UTF-8 bytes) and an encoded space are unambiguous too.
    assert client.get("/proxy/gcp/caf%C3%A9").text == "proxy-ok"
    assert client.get("/proxy/gcp/a%20b").text == "proxy-ok"


def test_encodings_in_the_query_string_are_allowed() -> None:
    # The real authorize URL carries redirect_uri=https%3A%2F%2Fclaude.ai%2F...
    response = _client().get(
        "/oauth/authorize?redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback&x=%61"
    )
    assert response.status_code == 200
    assert response.text == "consent-page"


async def test_missing_raw_path_fails_closed() -> None:
    reached = False

    async def app(scope, receive, send):  # noqa: ANN001, ANN202 -- test stub
        nonlocal reached
        reached = True

    sent: list[dict] = []

    async def receive():  # noqa: ANN202 -- test stub
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):  # noqa: ANN001, ANN202 -- test stub
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/oauth/authorize", "headers": []}
    await EncodedPathGuardMiddleware(app)(scope, receive, send)
    assert not reached
    assert sent[0]["status"] == 400


def test_guard_is_the_outermost_middleware_of_the_broker_app() -> None:
    from broker.main import app

    # add_middleware prepends, so index 0 is the layer that sees requests first.
    assert app.user_middleware[0].cls is EncodedPathGuardMiddleware
