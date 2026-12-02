"""
Cloudflare Access JWT verification for the OAuth consent page.

Cloudflare Access adds a ``Cf-Access-Jwt-Assertion`` header to every request it lets
through to the origin: an RS256 JWT signed with the Zero Trust team's keys
(published at ``https://<team>.cloudflareaccess.com/cdn-cgi/access/certs``). Checking
it at the origin turns the edge gate into a fail-closed one. If the Access app is
deleted, loosened or side-stepped, the header is missing or invalid and consent is
refused.

What a token must satisfy (anything else raises ``AccessJwtError``):

- three base64url segments, header ``alg == "RS256"`` (never ``none``/HMAC), a ``kid``
  present in the team's current key set, and a valid PKCS#1 v1.5 SHA-256 signature;
- ``type == "app"``. Cloudflare's login redirect publicly exposes a signed
  ``type: "meta"`` token for the same application, so audience and signature alone
  are NOT enough;
- ``iss`` equal to the team URL, ``aud`` containing the application's AUD tag;
- ``exp`` in the future, and ``nbf``/``iat`` (when present) not in the future, with
  60 s of clock leeway;
- an ``email`` claim (service tokens carry none), and membership in the optional
  allowlist (case-insensitive).

Keys are cached for an hour. An unknown ``kid`` triggers at most one refetch per
30 s (key rotation without letting junk tokens hammer the endpoint). Any failure to
fetch or parse keys fails closed. Error messages are short reasons, safe to log,
and never include token material.
"""

from __future__ import annotations

import base64
import json
import re
import time
from typing import Any, TypeGuard

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_JWKS_TTL_SECONDS = 3600
_MIN_REFETCH_SECONDS = 30
_CLOCK_LEEWAY_SECONDS = 60
_HTTP_TIMEOUT = 10.0
_HTTP_OK = 200
_JWT_SEGMENTS = 3
_MAX_TOKEN_CHARS = 8192
_B64URL_RE = re.compile(r"[A-Za-z0-9_-]*")


class AccessJwtError(Exception):
    """The token was rejected. ``str(exc)`` is a short reason, safe to log."""


class AccessJwtVerifier:
    """Verifies Cloudflare Access application JWTs for one team + application."""

    def __init__(self, team_domain: str, audience: str, allowed_emails: list[str]) -> None:
        self._issuer = f"https://{team_domain}"
        self._certs_url = f"https://{team_domain}/cdn-cgi/access/certs"
        self._audience = audience
        self._allowed_emails = {email.casefold() for email in allowed_emails}
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched_at = 0.0
        self._last_refetch = 0.0

    async def verify(self, token: str) -> dict[str, Any]:
        """Return the token's claims, or raise ``AccessJwtError``."""
        header, claims, signing_input, signature = _decode(token)
        if header.get("alg") != "RS256":
            raise AccessJwtError("unsupported alg")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AccessJwtError("missing kid")
        key = await self._key_for(kid)
        try:
            key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except (InvalidSignature, ValueError):
            raise AccessJwtError("bad signature") from None
        self._check_claims(claims)
        return claims

    def _check_claims(self, claims: dict[str, Any]) -> None:
        now = time.time()
        if claims.get("type") != "app":
            raise AccessJwtError("not an application token")
        if claims.get("iss") != self._issuer:
            raise AccessJwtError("wrong issuer")
        audience = claims.get("aud")
        audiences = [audience] if isinstance(audience, str) else audience
        if not isinstance(audiences, list) or self._audience not in audiences:
            raise AccessJwtError("wrong audience")
        expires = claims.get("exp")
        if not _is_number(expires) or expires <= now - _CLOCK_LEEWAY_SECONDS:
            raise AccessJwtError("expired")
        for name in ("nbf", "iat"):
            value = claims.get(name)
            if value is not None and (not _is_number(value) or value > now + _CLOCK_LEEWAY_SECONDS):
                raise AccessJwtError(f"{name} in the future")
        email = claims.get("email")
        if not isinstance(email, str) or not email:
            raise AccessJwtError("no email claim")
        if self._allowed_emails and email.casefold() not in self._allowed_emails:
            raise AccessJwtError("email not allowed")

    async def _key_for(self, kid: str) -> rsa.RSAPublicKey:
        now = time.time()
        if not self._keys or now - self._fetched_at > _JWKS_TTL_SECONDS:
            await self._refresh()
        if kid not in self._keys and now - self._last_refetch >= _MIN_REFETCH_SECONDS:
            self._last_refetch = now
            await self._refresh()
        key = self._keys.get(kid)
        if key is None:
            raise AccessJwtError("unknown signing key")
        return key

    async def _refresh(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
                response = await client.get(self._certs_url)
        except httpx.HTTPError:
            raise AccessJwtError("signing keys unavailable") from None
        if response.status_code != _HTTP_OK:
            raise AccessJwtError("signing keys unavailable")
        try:
            keys = _parse_jwks(response.json())
        except (ValueError, KeyError, TypeError):
            raise AccessJwtError("signing keys malformed") from None
        self._keys = keys
        self._fetched_at = time.time()


# === HELPERS ===


def _is_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _b64url_decode(segment: str) -> bytes:
    if not _B64URL_RE.fullmatch(segment):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _decode(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    if not isinstance(token, str) or not token or len(token) > _MAX_TOKEN_CHARS:
        raise AccessJwtError("malformed token")
    parts = token.split(".")
    if len(parts) != _JWT_SEGMENTS:
        raise AccessJwtError("malformed token")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
        signature = _b64url_decode(parts[2])
    except (ValueError, UnicodeDecodeError):
        raise AccessJwtError("malformed token") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise AccessJwtError("malformed token")
    return header, claims, f"{parts[0]}.{parts[1]}".encode("ascii"), signature


def _parse_jwks(document: dict[str, Any]) -> dict[str, rsa.RSAPublicKey]:
    keys: dict[str, rsa.RSAPublicKey] = {}
    for jwk in document["keys"]:
        if jwk.get("kty") != "RSA" or not isinstance(jwk.get("kid"), str):
            continue
        modulus = int.from_bytes(_b64url_decode(jwk["n"]), "big")
        exponent = int.from_bytes(_b64url_decode(jwk["e"]), "big")
        keys[jwk["kid"]] = rsa.RSAPublicNumbers(exponent, modulus).public_key()
    if not keys:
        raise ValueError("no RSA keys in JWKS")
    return keys
