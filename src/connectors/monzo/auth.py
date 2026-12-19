"""
Monzo login, tokens and the only code path that talks to the Monzo API.

- Client ID/secret and the refresh token live in GCP Secret Manager, read with the VM
  service account's metadata token. The access token exists only in memory.
- Monzo refresh tokens work once. So refreshes are serialized, and the replacement is
  saved as a new secret version BEFORE older versions are retired. "Retired" means
  Secret Manager's destroy call: with a destroy delay set on the secret (see SETUP.md)
  the version is disabled at once and destroyed when the delay ends.
- Requests are limited to a fixed list: four reads, and moving money between the owner's
  current account and a pot. There is no generic request method to misuse.

No token, code, secret or response body ever reaches a log line or error message.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import secrets
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field

from connectors.monzo import config
from connectors.monzo.config import LoginNeededError, MonzoError, PotId

logger = logging.getLogger(__name__)

# === CONSTANTS ===

_API = "https://api.monzo.com"
_AUTHORIZE_URL = "https://auth.monzo.com/"
_TOKEN_PATH = "/oauth2/token"  # noqa: S105 -- a URL path, not a credential
_ALLOWED_GETS = frozenset({"/accounts", "/balance", "/pots", "/transactions"})

# Link-local address, as in the gcp connector: metadata.google.internal may not
# resolve inside the container.
_METADATA_URL = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
_SM_URL = "https://secretmanager.googleapis.com/v1/projects"
_CLIENT_ID = "monzo-client-id"
_CLIENT_SECRET = "monzo-client-secret"  # noqa: S105 -- a Secret Manager secret name
_REFRESH_TOKEN = "monzo-refresh-token"  # noqa: S105 -- a Secret Manager secret name

_PROJECT_RE = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_HTTP_TIMEOUT = 30.0
_STATE_TTL = timedelta(minutes=10)
_EXPIRY_MARGIN = timedelta(seconds=60)

_OK = 200
_BAD_REQUEST = 400
_UNAUTHORIZED = 401
_FORBIDDEN = 403
_NOT_FOUND = 404
_TOO_MANY = 429
_SERVER_ERROR = 500

_LOGIN_NEEDED = "Monzo needs you to log in again: open /monzo/login on the broker in your browser"


class ForbiddenError(MonzoError):
    """Monzo answered 403."""


class NotApprovedError(ForbiddenError):
    def __init__(self) -> None:
        super().__init__("Monzo is waiting for you to approve access in the Monzo app")


class HistoryLockedError(MonzoError):
    def __init__(self) -> None:
        super().__init__(
            "Monzo only returns transactions older than 90 days in the first 5 minutes after login"
        )


class UnreachableError(MonzoError):
    def __init__(self) -> None:
        super().__init__("Could not reach Monzo. Please try again")


class UnclearMoveError(MonzoError):
    """Monzo may or may not have moved the money."""


class PotMove(BaseModel):
    """One transfer between the owner's current account and one of its pots."""

    pot_id: PotId
    account_id: str
    amount_pence: int = Field(..., gt=0)
    dedupe_id: str = Field(..., min_length=32)
    into_pot: bool

    model_config = ConfigDict(frozen=True, extra="forbid")


# === SECRET MANAGER ===


class _Vault:
    """The three Monzo secrets. Values are returned to callers and never cached."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._headers: dict[str, str] = {}

    async def _call(self, method: str, resource: str, **kwargs: Any) -> httpx.Response:
        project = os.environ.get("GCP_PROJECT", "")
        if not _PROJECT_RE.fullmatch(project):
            raise MonzoError("GCP_PROJECT is not configured on the broker")
        try:
            if not self._headers:
                reply = await self._client.get(_METADATA_URL, headers={"Metadata-Flavor": "Google"})
                self._headers = {"Authorization": f"Bearer {_json(reply)['access_token']}"}
            return await self._client.request(
                method,
                f"{_SM_URL}/{project}/secrets/{resource}",
                headers=self._headers,
                **kwargs,
            )
        except (httpx.HTTPError, KeyError):
            raise MonzoError("Could not reach Secret Manager") from None

    async def read(self, name: str) -> str | None:
        """The newest version's value, or None when the secret has no usable version."""
        reply = await self._call("GET", f"{name}/versions/latest:access")
        if reply.status_code in (_BAD_REQUEST, _NOT_FOUND):  # disabled / no version yet
            return None
        _require_ok(reply, name)
        return base64.b64decode(_json(reply)["payload"]["data"]).decode("utf-8").strip()

    async def replace(self, name: str, value: str) -> None:
        """Add a version, then retire every other enabled one."""
        payload = {"payload": {"data": base64.b64encode(value.encode()).decode()}}
        reply = await self._call("POST", f"{name}:addVersion", json=payload)
        _require_ok(reply, name)
        newest = _json(reply)["name"].rsplit("/", 1)[-1]
        reply = await self._call("GET", f"{name}/versions", params={"filter": "state:ENABLED"})
        _require_ok(reply, name)
        for version in _json(reply).get("versions", []):
            number = version["name"].rsplit("/", 1)[-1]
            if number != newest:
                retired = await self._call("POST", f"{name}/versions/{number}:destroy", json={})
                _require_ok(retired, name)


def _require_ok(reply: httpx.Response, name: str) -> None:
    if reply.status_code != _OK:
        raise MonzoError(f"Secret Manager refused {name} (HTTP {reply.status_code})")


def _json(reply: httpx.Response) -> dict[str, Any]:
    try:
        body = reply.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise MonzoError("Got an unexpected response (not a JSON object)")
    return body


# === SESSION ===


class MonzoSession:
    """One Monzo login for the whole process."""

    def __init__(self) -> None:
        self._states: dict[str, datetime] = {}
        self._lock = asyncio.Lock()
        self._access = ""
        self._expires_at: datetime | None = None
        self._unsaved_refresh = ""  # newest refresh token while Secret Manager lacks it

    # --- login ---

    async def begin_login(self, callback_url: str) -> str:
        """Return the Monzo URL to send the owner's browser to."""
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as http:
            client_id = await self._required_secret(_Vault(http), _CLIENT_ID)
        now = config.utcnow()
        self._states = {s: at for s, at in self._states.items() if now - at <= _STATE_TTL}
        state = secrets.token_urlsafe(32)
        self._states[state] = now
        query = {
            "client_id": client_id,
            "redirect_uri": callback_url,
            "response_type": "code",
            "state": state,
        }
        return f"{_AUTHORIZE_URL}?{urlencode(query)}"

    async def finish_login(
        self, code: str, state: str, callback_url: str, *, expected_user: str | None
    ) -> str:
        """Check the state, swap the code for tokens and return the Monzo user ID."""
        started = self._states.pop(state, None)
        if started is None or config.utcnow() - started > _STATE_TTL:
            raise MonzoError("This login link was already used or has expired. Please start again")
        async with self._lock, httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as http:
            grant = {
                "grant_type": "authorization_code",
                "redirect_uri": callback_url,
                "code": code,
            }
            body = await self._token_request(http, grant)
            if body is None:
                raise MonzoError("Monzo refused the login. Please start again")
            user = str(body["user_id"])
            if expected_user is not None and user != expected_user:
                await _send(http, "POST", "/oauth2/logout", str(body["access_token"]))
                raise MonzoError("That is a different Monzo user, so the login was refused")
            await self._keep(http, body)
        return user

    # --- API access ---

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET one of the allowed endpoints, refreshing the token when needed."""
        if path not in _ALLOWED_GETS:
            raise MonzoError("That is not an allowed Monzo endpoint")
        return _checked(await self._call("GET", path, params=params))

    async def move(self, move: PotMove) -> dict[str, Any]:
        """Move money and return the pot as it is afterwards.

        Raises ``UnclearMoveError`` when Monzo may have acted on the request. Any other
        error means it did not.
        """
        if move.into_pot:
            action, account_field = "deposit", "source_account_id"
        else:
            action, account_field = "withdraw", "destination_account_id"
        form = {
            account_field: move.account_id,
            "amount": str(move.amount_pence),
            "dedupe_id": move.dedupe_id,
        }
        try:
            reply = await self._call("PUT", f"/pots/{move.pot_id}/{action}", data=form)
        except UnreachableError:
            raise UnclearMoveError("Monzo did not answer") from None
        if reply.status_code >= _SERVER_ERROR:
            raise UnclearMoveError("Monzo had a problem")
        if reply.status_code != _OK:
            return _checked(reply)  # always raises
        try:
            return _json(reply)
        except MonzoError:
            raise UnclearMoveError("Monzo's answer could not be read") from None

    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Send one request with a valid access token. Callers fix the method and path."""
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as http:
            token = await self._token(http)
            reply = await _send(http, method, path, token, **kwargs)
            if reply.status_code == _UNAUTHORIZED:  # ended early, e.g. by another login
                token = await self._token(http, rejected=token)
                reply = await _send(http, method, path, token, **kwargs)
        return reply

    async def _token(self, http: httpx.AsyncClient, rejected: str = "") -> str:
        async with self._lock:
            if self._unsaved_refresh:
                await self._save_refresh(http)
            live = self._expires_at is not None and (
                config.utcnow() < self._expires_at - _EXPIRY_MARGIN
            )
            if self._access and live and self._access != rejected:
                return self._access
            refresh = self._unsaved_refresh or await _Vault(http).read(_REFRESH_TOKEN)
            if not refresh:
                raise LoginNeededError(_LOGIN_NEEDED)
            grant = {"grant_type": "refresh_token", "refresh_token": refresh}
            body = await self._token_request(http, grant)
            if body is None:
                raise LoginNeededError(_LOGIN_NEEDED)
            await self._keep(http, body)
            return self._access

    # --- internals (callers hold the lock) ---

    async def _token_request(
        self, http: httpx.AsyncClient, grant: dict[str, str]
    ) -> dict[str, Any] | None:
        """POST to the token endpoint. None means Monzo rejected the code or refresh token."""
        vault = _Vault(http)
        form = {
            **grant,
            "client_id": await self._required_secret(vault, _CLIENT_ID),
            "client_secret": await self._required_secret(vault, _CLIENT_SECRET),
        }
        reply = await _send(http, "POST", _TOKEN_PATH, data=form)
        if reply.status_code in (_BAD_REQUEST, _UNAUTHORIZED):
            return None
        body = _checked(reply)
        if not all(body.get(k) for k in ("access_token", "refresh_token", "expires_in", "user_id")):
            raise MonzoError("Monzo's login response was unexpected: a field is missing")
        return body

    async def _keep(self, http: httpx.AsyncClient, body: dict[str, Any]) -> None:
        self._access = str(body["access_token"])
        self._expires_at = config.utcnow() + timedelta(seconds=float(body["expires_in"]))
        self._unsaved_refresh = str(body["refresh_token"])
        await self._save_refresh(http)

    async def _save_refresh(self, http: httpx.AsyncClient) -> None:
        """Best effort: on failure the token stays in memory and the next call retries."""
        try:
            await _Vault(http).replace(_REFRESH_TOKEN, self._unsaved_refresh)
        except MonzoError as problem:
            logger.warning("[monzo] The refresh token could not be saved yet: %s", problem)
            return
        self._unsaved_refresh = ""

    @staticmethod
    async def _required_secret(vault: _Vault, name: str) -> str:
        value = await vault.read(name)
        if not value:
            raise MonzoError(f"Secret {name} has no usable version")
        return value


# === HTTP ===


async def _send(
    http: httpx.AsyncClient, method: str, path: str, token: str = "", **kwargs: Any
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        return await http.request(method, f"{_API}{path}", headers=headers, **kwargs)
    except httpx.HTTPError:
        raise UnreachableError from None


def _checked(reply: httpx.Response) -> dict[str, Any]:
    """The JSON body of a successful reply, or a sanitized error."""
    if reply.status_code == _OK:
        return _json(reply)
    if reply.status_code == _UNAUTHORIZED:
        raise LoginNeededError(_LOGIN_NEEDED)
    if reply.status_code == _TOO_MANY:
        raise MonzoError("Monzo's rate limit was hit. Wait a minute and try again")
    if reply.status_code == _FORBIDDEN:
        code = _error_code(reply)
        if "verification_required" in code:
            raise HistoryLockedError
        if "insufficient_permissions" in code:
            raise NotApprovedError
        raise ForbiddenError("Monzo refused the request (HTTP 403)")
    raise MonzoError(f"Monzo refused the request (HTTP {reply.status_code})")


def _error_code(reply: httpx.Response) -> str:
    try:
        return str(_json(reply).get("code", ""))
    except MonzoError:
        return ""
