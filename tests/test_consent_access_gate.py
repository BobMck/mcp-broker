"""Fail-closed consent gate: Cloudflare Access JWT on /oauth/authorize + cross-site POST check.

The consent page has no identity layer of its own. When ``consent_access_gate`` is
configured, both GET and POST /oauth/authorize must carry a valid Cloudflare Access
application JWT (``Cf-Access-Jwt-Assertion``): RS256 signed by the team's published
keys, right audience and issuer, unexpired, ``type == "app"`` and carrying an email.
So if the edge Access app is ever deleted, loosened or bypassed, strangers still
cannot approve. Independently, a POST whose Origin (or Sec-Fetch-Site) shows a
cross-site submission is refused, so a malicious page cannot submit Approve in the
owner's browser.

Only outbound HTTP (the team's JWKS endpoint) is mocked, with respx; the RSA keys,
signatures, endpoints and SQLite store are real.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from pydantic import ValidationError
from starlette.datastructures import FormData

from broker.api.oauth_server import OAuthServerEndpoints
from broker.config import ConsentAccessGateConfig, OAuthInboundConfig
from broker.services.inbound_auth_store import SQLiteInboundAuthStore

# === CONSTANTS ===

APP_KEY = "acme:claude_ai"
PUBLIC_URL = "https://broker.example.com/"
PUBLIC_ORIGIN = "https://broker.example.com"
REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"
RESOURCE = "https://broker.example.com/proxy/notion"
TEAM = "acme-team.cloudflareaccess.com"
CERTS_URL = f"https://{TEAM}/cdn-cgi/access/certs"
AUD = "3" * 64
KID = "kid-current"
EMAIL = "alice@example.com"
_VERIFIER = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
_DROP = object()

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


# === JWT / JWKS HELPERS ===


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _int_b64(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def _jwks(*pairs: tuple[str, rsa.RSAPrivateKey]) -> dict[str, Any]:
    keys = []
    for kid, key in pairs:
        numbers = key.public_key().public_numbers()
        keys.append(
            {"kid": kid, "kty": "RSA", "alg": "RS256", "use": "sig",
             "e": _int_b64(numbers.e), "n": _int_b64(numbers.n)}
        )  # fmt: skip
    return {"keys": keys, "public_cert": {}, "public_certs": []}


def _claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "aud": [AUD],
        "email": EMAIL,
        "exp": now + 600,
        "iat": now - 5,
        "nbf": now - 5,
        "iss": f"https://{TEAM}",
        "type": "app",
        "sub": "user-1",
    }
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not _DROP}


def _jwt(
    claims: dict[str, Any] | None = None,
    *,
    key: rsa.RSAPrivateKey = _KEY,
    alg: str = "RS256",
    kid: str = KID,
) -> str:
    header = {"alg": alg, "kid": kid, "typ": "JWT"}
    signing_input = (
        f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims or _claims()).encode())}"
    )
    signature = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64(signature)}"


# === FIXTURES / REQUEST FAKES ===


def _gate(**overrides: Any) -> ConsentAccessGateConfig:
    values: dict[str, Any] = {"team_domain": TEAM, "audience": AUD, "allowed_emails": [EMAIL]}
    values.update(overrides)
    return ConsentAccessGateConfig(**values)


def _endpoints(
    store: SQLiteInboundAuthStore, gate: ConsentAccessGateConfig | None
) -> OAuthServerEndpoints:
    config = OAuthInboundConfig(enabled=True, app_key=APP_KEY, consent_access_gate=gate)
    return OAuthServerEndpoints(
        inbound_auth_store=store,
        config=config,
        connector_names_provider=lambda: ["notion"],
        public_url=PUBLIC_URL,
    )


@pytest.fixture
async def store(tmp_path: Path) -> SQLiteInboundAuthStore:
    initialized = SQLiteInboundAuthStore(str(tmp_path / "inbound_oauth.db"))
    await initialized.setup()
    return initialized


@pytest.fixture
def jwks_route():
    with respx.mock(assert_all_called=False) as router:
        route = router.get(CERTS_URL).mock(
            return_value=httpx.Response(200, json=_jwks((KID, _KEY)))
        )
        yield route


async def _client_id(endpoints: OAuthServerEndpoints) -> str:
    request = MagicMock()
    request.json = AsyncMock(
        return_value={
            "client_name": "Claude",
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "none",
        }
    )
    request.headers = {}
    request.query_params = {}
    request.client.host = "203.0.113.10"
    response = await endpoints.register(request)
    return json.loads(response.body)["client_id"]


def _params(client_id: str) -> dict[str, str]:
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(_VERIFIER.encode()).digest()).rstrip(b"=").decode()
    )
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "s",
        "scope": "mcp:proxy:notion",
        "resource": RESOURCE,
    }


def _get(params: dict[str, str], headers: dict[str, str] | None = None) -> MagicMock:
    request = MagicMock()
    request.query_params = params
    request.headers = headers or {}
    request.client.host = "203.0.113.10"
    return request


def _post(params: dict[str, str], headers: dict[str, str] | None = None) -> MagicMock:
    request = MagicMock()
    request.form = AsyncMock(return_value=FormData(list((params | {"action": "approve"}).items())))
    request.headers = headers or {}
    request.query_params = {}
    request.client.host = "203.0.113.10"
    return request


def _codes(store: SQLiteInboundAuthStore) -> int:
    conn = sqlite3.connect(store._db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM oauth_codes").fetchone()[0]
    finally:
        conn.close()


def _jwt_header(token: str) -> dict[str, str]:
    return {"cf-access-jwt-assertion": token}


# === GATE: HAPPY PATH ===


async def test_valid_access_jwt_renders_consent_and_approve_mints_code(store, jwks_route) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    page = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
    assert page.status_code == 200
    assert b"Approve" in page.body
    approve = await endpoints.authorize_post(
        _post(_params(client_id), _jwt_header(_jwt()) | {"origin": PUBLIC_ORIGIN})
    )
    assert approve.status_code == 302
    assert approve.headers["location"].startswith(REDIRECT_URI + "?code=")
    assert _codes(store) == 1


async def test_email_match_is_case_insensitive(store, jwks_route) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    token = _jwt(_claims(email="Alice@Example.COM"))
    assert (
        await endpoints.authorize_get(_get(_params(client_id), _jwt_header(token)))
    ).status_code == 200


async def test_mixed_case_allowlist_entry_is_normalized(store, jwks_route) -> None:
    endpoints = _endpoints(store, _gate(allowed_emails=["Alice@Example.com"]))
    client_id = await _client_id(endpoints)
    token = _jwt(_claims(email="alice@example.com"))
    assert (
        await endpoints.authorize_get(_get(_params(client_id), _jwt_header(token)))
    ).status_code == 200


async def test_jwks_is_cached_between_requests(store, jwks_route) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    for _ in range(3):
        await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
    assert jwks_route.call_count == 1


async def test_rotated_signing_key_triggers_one_refetch(store) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    with respx.mock() as router:
        route = router.get(CERTS_URL).mock(
            side_effect=[
                httpx.Response(200, json=_jwks((KID, _KEY))),
                httpx.Response(200, json=_jwks((KID, _KEY), ("kid-new", _OTHER_KEY))),
            ]
        )
        first = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
        rotated = await endpoints.authorize_get(
            _get(_params(client_id), _jwt_header(_jwt(key=_OTHER_KEY, kid="kid-new")))
        )
    assert first.status_code == 200
    assert rotated.status_code == 200
    assert route.call_count == 2


# === GATE: FAIL CLOSED ===


async def test_get_without_access_jwt_is_refused(store, jwks_route) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    response = await endpoints.authorize_get(_get(_params(client_id)))
    assert response.status_code == 403
    assert b"Approve" not in response.body


async def test_post_approve_without_access_jwt_mints_nothing(store, jwks_route) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    response = await endpoints.authorize_post(_post(_params(client_id), {"origin": PUBLIC_ORIGIN}))
    assert response.status_code == 403
    assert _codes(store) == 0


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_jwt(_claims(aud=["0" * 64])), id="wrong-audience"),
        pytest.param(_jwt(_claims(aud=_DROP)), id="no-audience"),
        pytest.param(
            _jwt(_claims(iss="https://evil-team.cloudflareaccess.com")), id="wrong-issuer"
        ),
        pytest.param(_jwt(_claims(exp=int(time.time()) - 3600)), id="expired"),
        pytest.param(_jwt(_claims(exp=_DROP)), id="no-expiry"),
        pytest.param(_jwt(_claims(nbf=int(time.time()) + 3600)), id="not-yet-valid"),
        pytest.param(_jwt(_claims(type="meta")), id="meta-token-from-login-redirect"),
        pytest.param(_jwt(_claims(type=_DROP)), id="no-type"),
        pytest.param(_jwt(_claims(email=_DROP)), id="service-token-no-email"),
        pytest.param(_jwt(_claims(email="mallory@example.com")), id="email-not-allowed"),
        pytest.param(_jwt(key=_OTHER_KEY), id="signed-by-another-key"),
        pytest.param(_jwt(kid="unknown-kid"), id="unknown-kid"),
        pytest.param(_jwt().rsplit(".", 1)[0] + ".", id="signature-stripped"),
        pytest.param(
            _jwt().split(".")[0]
            + "."
            + _b64(json.dumps(_claims(email="mallory@example.com")).encode())
            + "."
            + _jwt().split(".")[2],
            id="payload-swapped",
        ),
        pytest.param("not-a-jwt", id="garbage"),
        pytest.param("a.b.c.d", id="four-segments"),
        pytest.param("", id="empty"),
    ],
)
async def test_invalid_access_jwts_are_refused(store, jwks_route, token: str) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    get = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(token)))
    post = await endpoints.authorize_post(
        _post(_params(client_id), _jwt_header(token) | {"origin": PUBLIC_ORIGIN})
    )
    assert get.status_code == 403
    assert post.status_code == 403
    assert _codes(store) == 0


@pytest.mark.parametrize("alg", ["none", "HS256", "RS512", "PS256"])
async def test_only_rs256_is_accepted(store, jwks_route, alg: str) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    token = _jwt(alg=alg)  # signed with RS256 bytes but the header claims another alg
    assert (
        await endpoints.authorize_get(_get(_params(client_id), _jwt_header(token)))
    ).status_code == 403


async def test_jwks_unreachable_fails_closed(store) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    with respx.mock() as router:
        router.get(CERTS_URL).mock(return_value=httpx.Response(503))
        response = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
    assert response.status_code == 403


async def test_jwks_connection_error_fails_closed(store) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    with respx.mock() as router:
        router.get(CERTS_URL).mock(side_effect=httpx.ConnectError("down"))
        response = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
    assert response.status_code == 403


async def test_gate_refusal_logs_reason_but_never_the_token(store, jwks_route, caplog) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    token = _jwt(_claims(email="mallory@example.com"))
    with caplog.at_level("DEBUG"):
        await endpoints.authorize_get(_get(_params(client_id), _jwt_header(token)))
    assert "authorize_gate_denied" in caplog.text
    assert token not in caplog.text
    assert token.split(".")[2] not in caplog.text


# === GATE OFF: UNCHANGED BEHAVIOUR ===


async def test_without_gate_config_consent_works_without_access_jwt(store) -> None:
    endpoints = _endpoints(store, None)
    client_id = await _client_id(endpoints)
    assert (await endpoints.authorize_get(_get(_params(client_id)))).status_code == 200


# === CROSS-SITE APPROVE (CSRF), ALWAYS ON ===


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"origin": "https://evil.example"}, id="foreign-origin"),
        pytest.param({"origin": "null"}, id="opaque-origin"),
        pytest.param({"origin": "http://broker.example.com"}, id="http-downgrade-origin"),
        pytest.param({"sec-fetch-site": "cross-site"}, id="sec-fetch-cross-site"),
        pytest.param({"sec-fetch-site": "same-site"}, id="sec-fetch-same-site-subdomain"),
    ],
)
async def test_cross_site_approve_is_refused(store, headers: dict[str, str]) -> None:
    endpoints = _endpoints(store, None)
    client_id = await _client_id(endpoints)
    response = await endpoints.authorize_post(_post(_params(client_id), headers))
    assert response.status_code == 403
    assert _codes(store) == 0


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"origin": PUBLIC_ORIGIN}, id="same-origin"),
        pytest.param({"origin": PUBLIC_ORIGIN + "/"}, id="same-origin-trailing-slash"),
        pytest.param({"sec-fetch-site": "same-origin"}, id="sec-fetch-same-origin"),
        pytest.param({}, id="non-browser-client"),
    ],
)
async def test_same_origin_or_non_browser_approve_is_allowed(
    store, headers: dict[str, str]
) -> None:
    endpoints = _endpoints(store, None)
    client_id = await _client_id(endpoints)
    response = await endpoints.authorize_post(_post(_params(client_id), headers))
    assert response.status_code == 302
    assert _codes(store) == 1


# === CONFIG VALIDATION ===


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"team_domain": "evil.example.com"}, id="not-cloudflareaccess"),
        pytest.param(
            {"team_domain": "https://acme-team.cloudflareaccess.com"}, id="scheme-included"
        ),
        pytest.param({"team_domain": "acme-team.cloudflareaccess.com/x"}, id="path-included"),
        pytest.param({"audience": "short"}, id="audience-too-short"),
        pytest.param({"unexpected": True}, id="extra-key"),
        pytest.param({"allowed_emails": []}, id="empty-allowlist-would-not-fail-closed"),
        pytest.param({"allowed_emails": ["straße@example.com"]}, id="non-ascii-entry"),
        pytest.param({"allowed_emails": ["no-at-sign"]}, id="not-an-email"),
        pytest.param({"allowed_emails": [" alice@example.com"]}, id="whitespace"),
    ],
)
def test_gate_config_rejects_bad_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _gate(**overrides)


# === REVIEW REGRESSIONS (2026-12-02 adversarial review) ===


def _jwt_raw_payload(payload_json: str) -> str:
    """Sign an arbitrary (possibly non-standard) JSON payload with the trusted key."""
    header = _b64(json.dumps({"alg": "RS256", "kid": KID, "typ": "JWT"}).encode())
    signing_input = f"{header}.{_b64(payload_json.encode())}"
    signature = _KEY.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64(signature)}"


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "1e309"])
@pytest.mark.parametrize("claim", ["exp", "nbf", "iat"])
async def test_signed_non_finite_time_claims_are_refused(
    store, jwks_route, claim: str, literal: str
) -> None:
    claims = json.dumps(_claims()).replace(f'"{claim}": ', f'"{claim}": {literal}, "_was": ', 1)
    token = _jwt_raw_payload(claims)
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    post = await endpoints.authorize_post(
        _post(_params(client_id), _jwt_header(token) | {"origin": PUBLIC_ORIGIN})
    )
    assert post.status_code == 403
    assert _codes(store) == 0


async def test_real_meta_token_shape_is_refused_even_if_type_were_faked(store, jwks_route) -> None:
    # Shape of the genuine Cloudflare-signed meta token exposed by the login redirect
    # (observed live): string aud, no iss/email/sub, extra redirect bookkeeping.
    now = int(time.time())
    meta = {
        "type": "meta",
        "aud": AUD,
        "hostname": "broker.example.com",
        "redirect_url": "/oauth/authorize",
        "service_token_status": False,
        "is_warp": False,
        "is_gateway": False,
        "exp": now + 300,
        "nbf": now,
        "iat": now,
        "auth_status": "NONE",
        "real_country": "GB",
        "app_session_hash": "f" * 64,
    }
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    for claims in (meta, meta | {"type": "app"}):  # type faked: still no iss/email
        response = await endpoints.authorize_get(
            _get(_params(client_id), _jwt_header(_jwt(claims)))
        )
        assert response.status_code == 403


@pytest.mark.parametrize(
    "document",
    [
        pytest.param({"keys": {"kid": KID}}, id="keys-is-object"),
        pytest.param({"keys": ["not-a-jwk", 3, None]}, id="keys-are-scalars"),
        pytest.param(["keys"], id="document-is-list"),
        pytest.param({"keys": [{"kty": "RSA", "kid": KID, "n": 5, "e": "AQAB"}]}, id="n-not-str"),
        pytest.param({"keys": [{"kty": "EC", "kid": KID, "x": "a", "y": "b"}]}, id="no-rsa-keys"),
    ],
)
async def test_malformed_jwks_fails_closed_with_403(store, document: Any) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    with respx.mock() as router:
        router.get(CERTS_URL).mock(return_value=httpx.Response(200, json=document))
        response = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
    assert response.status_code == 403


async def test_failed_key_fetch_backs_off_instead_of_refetching_per_request(store) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    with respx.mock() as router:
        route = router.get(CERTS_URL).mock(return_value=httpx.Response(503))
        for _ in range(10):
            response = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
            assert response.status_code == 403
    assert route.call_count == 1


async def test_concurrent_cold_requests_share_one_key_fetch(store) -> None:
    endpoints = _endpoints(store, _gate())
    verifier = endpoints._access_verifier
    assert verifier is not None
    with respx.mock() as router:
        route = router.get(CERTS_URL).mock(
            return_value=httpx.Response(200, json=_jwks((KID, _KEY)))
        )
        results = await asyncio.gather(*(verifier.verify(_jwt()) for _ in range(10)))
    assert len(results) == 10
    assert route.call_count == 1


async def test_concurrent_requests_during_key_rotation_are_all_accepted(store) -> None:
    endpoints = _endpoints(store, _gate())
    verifier = endpoints._access_verifier
    assert verifier is not None
    with respx.mock() as router:
        route = router.get(CERTS_URL).mock(
            side_effect=[
                httpx.Response(200, json=_jwks((KID, _KEY))),
                httpx.Response(200, json=_jwks((KID, _KEY), ("kid-new", _OTHER_KEY))),
            ]
        )
        await verifier.verify(_jwt())  # warm the cache with the old key set
        rotated = _jwt(key=_OTHER_KEY, kid="kid-new")
        results = await asyncio.gather(*(verifier.verify(rotated) for _ in range(5)))
    assert len(results) == 5
    assert route.call_count == 2


async def test_cached_keys_survive_a_failed_refresh_but_not_forever(store) -> None:
    endpoints = _endpoints(store, _gate())
    client_id = await _client_id(endpoints)
    verifier = endpoints._access_verifier
    assert verifier is not None
    with respx.mock() as router:
        router.get(CERTS_URL).mock(
            side_effect=[httpx.Response(200, json=_jwks((KID, _KEY))), httpx.Response(503)]
        )
        assert (
            await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
        ).status_code == 200
        verifier._fetched_at -= 2 * 3600  # cache expired; the refresh will now fail
        stale_ok = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
        verifier._fetched_at -= 24 * 3600  # far beyond the bounded stale window
        too_old = await endpoints.authorize_get(_get(_params(client_id), _jwt_header(_jwt())))
    assert stale_ok.status_code == 200
    assert too_old.status_code == 403


@pytest.mark.parametrize(
    ("allowed", "presented"),
    [
        ("strasse@example.com", "straße@example.com"),
        ("kate@example.com", "Kate@example.com"),  # KELVIN SIGN folds to 'k'
        ("sam@example.com", "ſam@example.com"),  # LONG S folds to 's'
        ("fiona@example.com", "ﬁona@example.com"),  # 'fi' ligature
    ],
)
async def test_unicode_lookalike_emails_never_match_the_allowlist(
    store, jwks_route, allowed: str, presented: str
) -> None:
    endpoints = _endpoints(store, _gate(allowed_emails=[allowed]))
    client_id = await _client_id(endpoints)
    token = _jwt(_claims(email=presented))
    assert (
        await endpoints.authorize_get(_get(_params(client_id), _jwt_header(token)))
    ).status_code == 403
