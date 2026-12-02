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
  present in the team's key set, and a valid PKCS#1 v1.5 SHA-256 signature;
- ``type == "app"``. Cloudflare's login redirect publicly exposes a signed
  ``type: "meta"`` token for the same application, so audience and signature alone
  are NOT enough;
- ``iss`` equal to the team URL, ``aud`` containing the application's AUD tag;
- finite numeric ``exp`` in the future; ``nbf``/``iat`` (when present) finite and not
  in the future; 60 s of clock leeway. NaN/Infinity literals are rejected outright;
- an ASCII ``email`` claim (service tokens carry none) that, lowercased, is in the
  configured allowlist. Comparison is exact ASCII, not Unicode case folding, so
  ``straße`` can never match ``strasse``.

Key handling: keys are cached for an hour. Refreshes are single-flight (concurrent
requests wait for one fetch and then re-check). An unknown ``kid`` triggers at most
one refetch per 30 s, and after a failed fetch every refresh trigger backs off for
30 s and fails closed meanwhile. If a refresh fails while cached keys exist, the
cached keys keep working for up to 24 h. Cloudflare keeps a rotated-out key valid
for 7 days, so this is safe. Error messages are short reasons, safe to log, and
never include token material.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import time
from typing import Any, TypeGuard

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_JWKS_TTL_SECONDS = 3600
_STALE_MAX_SECONDS = 24 * 3600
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
        self._allowed_emails = {email.lower() for email in allowed_emails}
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched_at = 0.0  # last successful fetch
        self._failed_at = 0.0  # last failed fetch (drives the backoff)
        self._kid_refetch_at = 0.0  # last refetch triggered by an unknown kid
        self._lock = asyncio.Lock()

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
        if not _is_finite_number(expires) or expires <= now - _CLOCK_LEEWAY_SECONDS:
            raise AccessJwtError("expired")
        for name in ("nbf", "iat"):
            value = claims.get(name)
            if value is None:
                continue
            if not _is_finite_number(value) or value > now + _CLOCK_LEEWAY_SECONDS:
                raise AccessJwtError(f"{name} invalid or in the future")
        email = claims.get("email")
        if not isinstance(email, str) or not email or not email.isascii():
            raise AccessJwtError("no usable email claim")
        if email.lower() not in self._allowed_emails:
            raise AccessJwtError("email not allowed")

    # --- keys ---

    def _cache_state(self, kid: str, now: float) -> tuple[bool, bool]:
        """(refresh_needed, refresh_allowed) for this kid at this moment."""
        stale = not self._keys or now - self._fetched_at > _JWKS_TTL_SECONDS
        unknown = kid not in self._keys
        backing_off = now - self._failed_at < _MIN_REFETCH_SECONDS
        if stale:
            return True, not backing_off
        if unknown:
            recently_refetched = now - self._kid_refetch_at < _MIN_REFETCH_SECONDS
            return True, not backing_off and not recently_refetched
        return False, False

    async def _key_for(self, kid: str) -> rsa.RSAPublicKey:
        needed, _ = self._cache_state(kid, time.time())
        if needed:
            async with self._lock:  # single-flight: waiters re-check after the fetch
                now = time.time()
                needed, allowed = self._cache_state(kid, now)
                if needed and allowed:
                    if (
                        self._keys
                        and kid not in self._keys
                        and now - self._fetched_at <= _JWKS_TTL_SECONDS
                    ):
                        self._kid_refetch_at = now
                    await self._refresh()
        if not self._keys or time.time() - self._fetched_at > _STALE_MAX_SECONDS:
            raise AccessJwtError("signing keys unavailable")
        key = self._keys.get(kid)
        if key is None:
            raise AccessJwtError("unknown signing key")
        return key

    async def _refresh(self) -> None:
        """Fetch the team's keys. On any failure, keep the cached keys and back off."""
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
                response = await client.get(self._certs_url)
            if response.status_code != _HTTP_OK:
                raise ValueError("unexpected status")
            keys = _parse_jwks(response.json())
        except Exception:  # noqa: BLE001 -- any fetch/parse failure must fail closed, never escape as a 500
            self._failed_at = time.time()
            return
        self._keys = keys
        self._fetched_at = time.time()
        self._failed_at = 0.0


# === HELPERS ===


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _reject_constant(name: str) -> float:
    raise ValueError(f"non-finite JSON constant {name}")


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
        header = json.loads(_b64url_decode(parts[0]), parse_constant=_reject_constant)
        claims = json.loads(_b64url_decode(parts[1]), parse_constant=_reject_constant)
        signature = _b64url_decode(parts[2])
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise AccessJwtError("malformed token") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise AccessJwtError("malformed token")
    return header, claims, f"{parts[0]}.{parts[1]}".encode("ascii"), signature


def _parse_jwks(document: object) -> dict[str, rsa.RSAPublicKey]:
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise ValueError("JWKS must be an object with a 'keys' list")
    keys: dict[str, rsa.RSAPublicKey] = {}
    for jwk in document["keys"]:
        if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
            continue
        kid, n, e = jwk.get("kid"), jwk.get("n"), jwk.get("e")
        if not (isinstance(kid, str) and kid and isinstance(n, str) and isinstance(e, str)):
            continue
        modulus = int.from_bytes(_b64url_decode(n), "big")
        exponent = int.from_bytes(_b64url_decode(e), "big")
        keys[kid] = rsa.RSAPublicNumbers(exponent, modulus).public_key()
    if not keys:
        raise ValueError("no usable RSA keys in JWKS")
    return keys
