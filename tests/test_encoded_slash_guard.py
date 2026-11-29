"""Encoded-slash guard — a %2F inside the path must never reach a route.

Regression for a live bypass (2026-11-29): Cloudflare Access gated
/oauth/authorize, but /oauth%2Fauthorize slipped past the edge (which leaves
%2F encoded) and was routed to the consent handler after uvicorn decoded it.
"""

from __future__ import annotations

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from broker.middleware.encoded_slash_guard import EncodedSlashGuardMiddleware


def _client() -> TestClient:
    async def authorize(request):  # noqa: ANN001, ANN202 -- test stub
        return PlainTextResponse("consent-page")

    async def proxy(request):  # noqa: ANN001, ANN202 -- test stub
        return PlainTextResponse("proxy-ok")

    app = Starlette(
        routes=[
            Route("/oauth/authorize", authorize, methods=["GET", "POST"]),
            Route("/proxy/{connector_name}/{path:path}", proxy, methods=["GET", "POST"]),
        ]
    )
    app.add_middleware(EncodedSlashGuardMiddleware)
    return TestClient(app)


def test_encoded_slash_cannot_reach_the_consent_page() -> None:
    r = _client().get("/oauth%2Fauthorize")
    assert r.status_code == 400
    assert "consent-page" not in r.text


def test_encoded_slash_post_cannot_reach_the_consent_handler() -> None:
    r = _client().post("/oauth%2Fauthorize", data={"action": "approve"})
    assert r.status_code == 400
    assert "consent-page" not in r.text


def test_lowercase_encoded_slash_is_rejected() -> None:
    r = _client().get("/oauth%2fauthorize")
    assert r.status_code == 400


def test_encoded_slash_in_a_proxy_path_is_rejected() -> None:
    r = _client().get("/proxy/gcp%2F..%2Fadmin/mcp")
    assert r.status_code == 400
    assert "proxy-ok" not in r.text


def test_plain_paths_are_untouched() -> None:
    client = _client()
    assert client.get("/oauth/authorize").text == "consent-page"
    assert client.post("/proxy/gcp/mcp").text == "proxy-ok"


def test_encoded_slashes_in_the_query_string_are_allowed() -> None:
    # The real authorize URL carries redirect_uri=https%3A%2F%2Fclaude.ai%2F...
    r = _client().get(
        "/oauth/authorize?redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback"
    )
    assert r.status_code == 200
    assert r.text == "consent-page"


def test_guard_is_wired_into_the_broker_app() -> None:
    from broker.main import app

    assert any(m.cls is EncodedSlashGuardMiddleware for m in app.user_middleware)
