"""
eBay app token, daily call cap and the only code path that talks to the eBay API.

- The App ID and Cert ID live in GCP Secret Manager and are read with the VM service
  account's metadata token, only when a new app token is needed. The app token (about two
  hours) exists only in memory. It can read public listings and nothing else: there is no
  eBay sign-in, so no account data is reachable.
- Requests are limited to a fixed list of read paths. There is no general request method.
- Every attempt counts towards a daily cap. The count is kept on disk so that a restart
  does not reset it: one date and one number, never anything from eBay.

No key, token, search term or response body ever reaches a log line or error message.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

# === CONSTANTS ===

DATA_DIR = Path("./data/ebay")
DAILY_CALLS = 4000  # eBay allows 5,000 a day for each of these APIs

_API = "https://api.ebay.com"
_TOKEN_PATH = "/identity/v1/oauth2/token"  # noqa: S105 -- a URL path, not a credential
_SCOPE = "https://api.ebay.com/oauth/api_scope"
_ALLOWED_PATHS = re.compile(
    r"/buy/browse/v1/item_summary/search"
    r"|/buy/browse/v1/item/get_item_by_legacy_id"
    r"|/buy/browse/v1/item/get_items_by_item_group"
    r"|/commerce/taxonomy/v1/get_default_category_tree_id"
    r"|/commerce/taxonomy/v1/category_tree/[0-9]{1,6}/get_category_suggestions"
    r"|/commerce/taxonomy/v1/category_tree/[0-9]{1,6}/get_item_aspects_for_category"
    r"|/sell/metadata/v1/marketplace/EBAY_GB/get_item_condition_policies"
)

# Link-local address, as in the gcp connector: metadata.google.internal may not
# resolve inside the container.
_METADATA_URL = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
_SM_ACCESS_URL = "https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}/versions/latest:access"
_APP_ID_SECRET = "ebay-client-id"  # noqa: S105 -- a Secret Manager secret name, not a credential
_CERT_ID_SECRET = "ebay-client-secret"  # noqa: S105 -- a Secret Manager secret name, not a credential
_PROJECT_RE = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")

_TIMEOUT = 20.0
_ATTEMPTS = 2
_EXPIRY_MARGIN = timedelta(minutes=5)

_OK = 200
_NO_CONTENT = 204
_UNAUTHORIZED = 401
_FORBIDDEN = 403
_TOO_MANY = 429
_SERVER_ERROR = 500


def utcnow() -> datetime:
    return datetime.now(UTC)


class EbayError(ValueError):
    """A sanitized error: its message is safe for tool results and logs."""

    def __init__(self, message: str, error_ids: frozenset[int] = frozenset()) -> None:
        super().__init__(message)
        self.error_ids = error_ids


# === DAILY CAP ===


def _count_call() -> None:
    """Record one call to eBay, or refuse it once today's cap is used up."""
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = DATA_DIR / "usage.db"
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    today = utcnow().date().isoformat()
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute("CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, calls INT)")
            connection.execute("DELETE FROM usage WHERE day != ?", (today,))
            allowed = connection.execute(
                "INSERT INTO usage VALUES (?, 1) "
                "ON CONFLICT (day) DO UPDATE SET calls = calls + 1 WHERE calls < ? RETURNING calls",
                (today, DAILY_CALLS),
            ).fetchone()
    finally:
        connection.close()
    if allowed is None:
        raise EbayError(
            f"The broker's daily limit of {DAILY_CALLS} eBay calls is used up. "
            "It resets at midnight UTC"
        )


# === RESPONSES ===


def _json(reply: httpx.Response) -> dict[str, Any]:
    try:
        body = reply.json()
    except ValueError:  # includes undecodable text
        body = None
    if not isinstance(body, dict):
        raise EbayError("eBay sent a reply the broker could not read")
    return body


def _error_ids(reply: httpx.Response) -> frozenset[int]:
    try:
        return frozenset(int(error["errorId"]) for error in reply.json()["errors"])
    except (ValueError, KeyError, TypeError):
        return frozenset()


def _refusal(reply: httpx.Response) -> EbayError:
    """Numbers only: eBay's own message can repeat the search."""
    ids = _error_ids(reply)
    detail = f"HTTP {reply.status_code}"
    if ids:
        detail += f", eBay error {', '.join(str(i) for i in sorted(ids))}"
    if reply.status_code == _TOO_MANY:
        return EbayError(f"eBay's own call limit is used up ({detail}). Try again tomorrow", ids)
    if reply.status_code == _FORBIDDEN:
        return EbayError(
            f"eBay refused access ({detail}). The keys lack this permission, "
            "or this API needs eBay's approval",
            ids,
        )
    return EbayError(f"eBay refused the request ({detail})", ids)


def _token_refusal(reply: httpx.Response) -> EbayError:
    try:
        reason = reply.json().get("error")
    except (ValueError, AttributeError):
        reason = None
    if reason == "invalid_client":
        return EbayError(
            "eBay refused the keys. Either they are wrong, or eBay has them switched off until "
            "the account deletion exemption is on (developer site, Alerts & Notifications)"
        )
    if reason == "invalid_scope":
        return EbayError("eBay refused the keys: they lack eBay's basic scope")
    return EbayError(f"eBay did not issue an app token (HTTP {reply.status_code})")


# === CREDENTIALS (metadata token -> Secret Manager) ===


async def _read_keys(http: httpx.AsyncClient) -> tuple[str, str]:
    project = os.environ.get("GCP_PROJECT", "")
    if not _PROJECT_RE.fullmatch(project):
        raise EbayError("GCP_PROJECT is not configured on the broker")
    try:
        reply = await http.get(_METADATA_URL, headers={"Metadata-Flavor": "Google"})
        if reply.status_code != _OK:
            raise EbayError(f"Metadata server refused a token (HTTP {reply.status_code})")
        try:
            headers = {"Authorization": f"Bearer {reply.json()['access_token']}"}
        except (ValueError, KeyError, TypeError):
            raise EbayError("Metadata server sent a token the broker could not read") from None
        app_id = await _read_secret(http, project, _APP_ID_SECRET, headers)
        cert_id = await _read_secret(http, project, _CERT_ID_SECRET, headers)
    except httpx.HTTPError:
        raise EbayError("Could not reach Secret Manager for the eBay keys") from None
    return app_id, cert_id


async def _read_secret(
    http: httpx.AsyncClient, project: str, name: str, headers: dict[str, str]
) -> str:
    reply = await http.get(_SM_ACCESS_URL.format(project=project, name=name), headers=headers)
    if reply.status_code != _OK:
        raise EbayError(f"Secret Manager refused {name} (HTTP {reply.status_code})")
    try:
        return base64.b64decode(reply.json()["payload"]["data"]).decode("ascii").strip()
    except (ValueError, KeyError, TypeError):  # their messages can quote part of the key
        raise EbayError(f"Secret Manager sent {name} in a form the broker could not read") from None


# === CLIENT ===


class EbayClient:
    """Reads public eBay UK data. The app token is process-local, like other connectors'."""

    def __init__(self) -> None:
        self._token = ""
        self._renew_at = datetime.min.replace(tzinfo=UTC)
        self._renewing = asyncio.Lock()  # so that calls at the same time share one new token

    async def get(self, path: str, params: dict[str, str], postcode: str = "") -> dict[str, Any]:
        if not _ALLOWED_PATHS.fullmatch(path):
            raise EbayError("That eBay address is not on the broker's list")
        location = f"country=GB,zip={postcode}" if postcode else "country=GB"
        headers = {
            "X-EBAY-C-MARKETPLACE-ID": "EBAY_GB",
            "X-EBAY-C-ENDUSERCTX": f"contextualLocation={quote(location, safe='')}",
        }
        async with httpx.AsyncClient(timeout=_TIMEOUT) as http:
            reply = await self._send(http, path, params, headers)
        if reply is None:
            raise EbayError("Could not reach eBay. Please try again")
        if reply.status_code == _NO_CONTENT:  # eBay has nothing for this category
            return {}
        if reply.status_code != _OK:
            raise _refusal(reply)
        return _json(reply)

    async def _send(
        self, http: httpx.AsyncClient, path: str, params: dict[str, str], headers: dict[str, str]
    ) -> httpx.Response | None:
        """Try twice: only a lost connection, a server error or an expired token is repeated."""
        reply = None
        for _ in range(_ATTEMPTS):
            token = await self._app_token(http)
            _count_call()
            try:
                reply = await http.get(
                    f"{_API}{path}",
                    params=params,
                    headers={**headers, "Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError:
                reply = None
                continue
            if reply.status_code == _UNAUTHORIZED:
                if self._token == token:  # another call may have renewed it already
                    self._token = ""
            elif reply.status_code < _SERVER_ERROR:
                break
        return reply

    async def _app_token(self, http: httpx.AsyncClient) -> str:
        async with self._renewing:
            if not self._token or utcnow() >= self._renew_at:
                await self._renew_token(http)
            return self._token

    async def _renew_token(self, http: httpx.AsyncClient) -> None:
        keys = await _read_keys(http)
        _count_call()
        try:
            reply = await http.post(
                f"{_API}{_TOKEN_PATH}",
                auth=keys,
                data={"grant_type": "client_credentials", "scope": _SCOPE},
            )
        except httpx.HTTPError:
            raise EbayError("Could not reach eBay. Please try again") from None
        if reply.status_code != _OK:
            raise _token_refusal(reply)
        body = _json(reply)
        try:
            token = body["access_token"].encode("ascii").decode()  # it goes in a header
            lifetime = timedelta(seconds=int(body["expires_in"]))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise EbayError("eBay sent an app token the broker could not read") from None
        self._token = token
        self._renew_at = utcnow() + lifetime - _EXPIRY_MARGIN
