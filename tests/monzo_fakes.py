"""Stateful fakes for the two services the Monzo connector talks to (respx-mocked HTTP only).

``FakeMonzo`` models the behaviours the connector depends on: one-time refresh tokens,
no permissions until the owner approves in the app, full history only for the first five
minutes after that, and pot moves that happen once per dedupe_id. ``FakeSecretManager`` models version states, including the
delayed-destruction policy (destroy disables straight away).
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import respx

PROJECT = "test-project-1"
METADATA_URL = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
SM = f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/secrets"
MONZO = "https://api.monzo.com"

CLIENT_ID = "oauth2client_TESTCLIENTID"
CLIENT_SECRET = "mnzconf.SENTINEL-CLIENT-SECRET"
USER_ID = "user_owner"
ACCOUNT = "acc_current"
JOINT = "acc_joint"


class Clock:
    """A controllable clock; patched over ``config.utcnow``.

    Starts with microseconds, as real clocks do: stored times only have milliseconds.
    """

    def __init__(self, start: datetime) -> None:
        self.now = start.replace(microsecond=123456)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def tx(tx_id: str, created: str, amount: int, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": tx_id,
        "account_id": ACCOUNT,
        "created": created,
        "amount": amount,
        "currency": "GBP",
        "description": extra.pop("description", "CARD PAYMENT"),
        "category": extra.pop("category", "general"),
        "merchant": None,
        "metadata": {},
        "notes": "",
        "settled": created,
    }
    merchant = extra.pop("merchant_name", None)
    if merchant:
        base["merchant"] = {"id": f"merch_{merchant}", "name": merchant, "category": "general"}
    pot = extra.pop("pot", None)
    if pot:
        base.update(scheme="uk_retail_pot", description=pot, metadata={"pot_id": pot})
    base.update(extra)
    return base


def _slowly(handle: Callable[[httpx.Request], httpx.Response]) -> Any:
    """Answer after giving way once, so calls made at the same time really do overlap."""

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        return handle(request)

    return handler


class FakeSecretManager:
    def __init__(self) -> None:
        # name -> list of [value, state]; version number is index + 1
        self.secrets: dict[str, list[list[str]]] = {
            "monzo-client-id": [[CLIENT_ID, "ENABLED"]],
            "monzo-client-secret": [[CLIENT_SECRET, "ENABLED"]],
            "monzo-refresh-token": [],
        }
        self.fail_add = False
        self.calls: list[str] = []

    def states(self, name: str = "monzo-refresh-token") -> list[str]:
        return [state for _, state in self.secrets[name]]

    def install(self, router: respx.Router) -> None:
        router.get(METADATA_URL).respond(
            json={"access_token": "ya29.SENTINEL-GCP-TOKEN", "expires_in": 3600}
        )
        router.route(url__startswith=SM).mock(side_effect=_slowly(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer ya29.SENTINEL-GCP-TOKEN"
        path = request.url.path.split("/secrets/", 1)[1]
        self.calls.append(f"{request.method} {path}")
        if path.endswith(":addVersion"):
            return self._add(path.removesuffix(":addVersion"), json.loads(request.content))
        name, _, rest = path.partition("/versions")
        versions = self.secrets[name]
        if rest == "" and request.method == "GET":
            assert request.url.params["filter"] == "state:ENABLED"
            return httpx.Response(
                200,
                json={
                    "versions": [
                        {"name": f"projects/1/secrets/{name}/versions/{i}", "state": state}
                        for i, (_, state) in enumerate(versions, 1)
                        if state == "ENABLED"
                    ]
                },
            )
        number, _, action = rest.removeprefix("/").partition(":")
        if action == "access" and number == "latest":
            if not versions or versions[-1][1] != "ENABLED":
                return httpx.Response(404, json={"error": {"message": "not found"}})
            data = base64.b64encode(versions[-1][0].encode()).decode()
            return httpx.Response(200, json={"payload": {"data": data}})
        if action == "destroy" and request.method == "POST":
            versions[int(number) - 1][1] = "DISABLED"
            return httpx.Response(200, json={"state": "DISABLED"})
        raise AssertionError(f"unexpected Secret Manager call {request.method} {path}")

    def _add(self, name: str, body: dict[str, Any]) -> httpx.Response:
        if self.fail_add:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        self.secrets[name].append([base64.b64decode(body["payload"]["data"]).decode(), "ENABLED"])
        number = len(self.secrets[name])
        return httpx.Response(200, json={"name": f"projects/1/secrets/{name}/versions/{number}"})


class FakeMonzo:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.user_id = USER_ID
        self.approved = True
        self.logged_in_at = clock.now
        self.code = "SENTINEL-AUTH-CODE"
        self.access = ""
        self.refresh = ""
        self.issued = 0
        self.logouts = 0
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.accounts = [
            {"id": ACCOUNT, "type": "uk_retail", "description": "Current", "closed": False,
             "created": "2024-01-10T09:00:00.000Z", "account_number": "12345678", "sort_code": "040004"},
        ]  # fmt: skip
        self.transactions: dict[str, list[dict[str, Any]]] = {ACCOUNT: []}
        self.balances: dict[str, int] = {ACCOUNT: 50000}
        self.pots: list[dict[str, Any]] = []
        self.moved: dict[str, int] = {}  # dedupe_id -> amount
        self.fail_moves: list[httpx.Response | Exception] = []  # nothing moves
        self.lose_replies = 0  # the money moves, but the caller never hears back

    def moves(self) -> list[dict[str, Any]]:
        return [params for method, _, params in self.requests if method == "PUT"]

    def install(self, router: respx.Router) -> None:
        router.route(url__startswith=MONZO).mock(side_effect=_slowly(self._handle))

    def paths(self) -> list[str]:
        return [f"{method} {path}" for method, path, _ in self.requests]

    def issue(self) -> dict[str, Any]:
        self.issued += 1
        self.access = f"SENTINEL-ACCESS-{self.issued}"
        self.refresh = f"SENTINEL-REFRESH-{self.issued}"
        return {
            "access_token": self.access, "refresh_token": self.refresh, "expires_in": 21600,
            "token_type": "Bearer", "user_id": self.user_id, "client_id": CLIENT_ID,
        }  # fmt: skip

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        params = dict(request.url.params) | body
        self.requests.append((request.method, request.url.path, params))
        if self.fail_next:
            failure = self.fail_next.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        if request.url.path == "/oauth2/token":
            return self._token(body)
        if request.headers.get("Authorization") != f"Bearer {self.access}" or not self.access:
            return httpx.Response(401, json={"code": "unauthorized.bad_access_token"})
        if request.url.path == "/oauth2/logout":
            self.logouts += 1
            self.access = self.refresh = ""
            return httpx.Response(200, json={})
        if not self.approved:
            return httpx.Response(403, json={"code": "forbidden.insufficient_permissions"})
        return self._data(request, params)

    def _token(self, body: dict[str, str]) -> httpx.Response:
        assert body["client_id"] == CLIENT_ID
        assert body["client_secret"] == CLIENT_SECRET
        if body["grant_type"] == "authorization_code" and body["code"] == self.code:
            self.logged_in_at = self.clock.now
            return httpx.Response(200, json=self.issue())
        if body["grant_type"] == "refresh_token" and body["refresh_token"] == self.refresh:
            return httpx.Response(200, json=self.issue())
        return httpx.Response(400, json={"code": "bad_request.bad_param", "message": "LEAKY BODY"})

    def _data(self, request: httpx.Request, params: dict[str, Any]) -> httpx.Response:
        path = request.url.path
        if path == "/accounts":
            return httpx.Response(200, json={"accounts": self.accounts})
        if path == "/balance":
            main = self.balances[params["account_id"]]
            return httpx.Response(200, json={
                "balance": main, "total_balance": main + sum(p["balance"] for p in self.pots),
                "currency": "GBP", "spend_today": -1250,
            })  # fmt: skip
        if path == "/pots":
            assert params["current_account_id"] == ACCOUNT
            return httpx.Response(200, json={"pots": self.pots})
        if path == "/transactions":
            return self._transactions(params)
        if request.method == "PUT":
            return self._move(path, params)
        raise AssertionError(f"unexpected Monzo call {request.method} {path}")

    def _transactions(self, params: dict[str, Any]) -> httpx.Response:
        assert params["expand[]"] == "merchant"
        rows = sorted(self.transactions.get(params["account_id"], []), key=lambda t: t["created"])
        since, before = params["since"], params["before"]
        by_id = {t["id"]: t for t in rows}
        start = by_id[since]["created"] if since in by_id else since
        start_at = datetime.fromisoformat(start.replace("Z", "+00:00"))
        end_at = datetime.fromisoformat(before.replace("Z", "+00:00"))
        if end_at - start_at > timedelta(hours=8760):
            return httpx.Response(400, json={"code": "bad_request.invalid_time_range"})
        fresh_login = self.clock.now - self.logged_in_at <= timedelta(minutes=5)
        if not fresh_login and self.clock.now - start_at > timedelta(days=90):
            return httpx.Response(403, json={"code": "forbidden.verification_required"})
        page = [
            t for t in rows
            if (t["created"] > start if since in by_id else t["created"] >= start)
            and t["created"] < before
        ]  # fmt: skip
        return httpx.Response(200, json={"transactions": page[: int(params["limit"])]})

    def _move(self, path: str, form: dict[str, Any]) -> httpx.Response:
        if self.fail_moves:
            failure = self.fail_moves.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        _, _, pot_id, action = path.split("/")
        account_field = {"deposit": "source_account_id", "withdraw": "destination_account_id"}
        assert set(form) == {account_field[action], "amount", "dedupe_id"}
        account, amount = form[account_field[action]], int(form["amount"])
        pot = next(p for p in self.pots if p["id"] == pot_id)
        if form["dedupe_id"] not in self.moved:
            self.moved[form["dedupe_id"]] = amount
            into_pot = amount if action == "deposit" else -amount
            pot["balance"] += into_pot
            self.balances[account] -= into_pot
            # Monzo's own ID for a pot transfer ends with the caller's dedupe_id.
            shown_id = f"{pot_id}:{account}:{action}:{self.user_id}:{form['dedupe_id']}"
            self.transactions[account].append(
                tx(f"tx_move{len(self.moved)}", iso(self.clock.now), -into_pot, pot=pot_id,
                   dedupe_id=shown_id)
            )  # fmt: skip
        if self.lose_replies:
            self.lose_replies -= 1
            raise httpx.ReadTimeout("SENTINEL-TIMEOUT")
        return httpx.Response(200, json=pot)
