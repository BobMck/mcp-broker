"""Monzo login and token handling, against stateful fakes of Monzo and Secret Manager."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from monzo_fakes import ACCOUNT, CLIENT_ID, PROJECT, Clock, FakeMonzo, FakeSecretManager

from connectors.monzo import auth
from connectors.monzo import config as cfg

CALLBACK = "https://broker.example.com/monzo/callback"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock(datetime(2026, 12, 19, 12, 0, tzinfo=UTC))
    monkeypatch.setattr(cfg, "utcnow", fake)
    return fake


@pytest.fixture
def vault() -> FakeSecretManager:
    return FakeSecretManager()


@pytest.fixture
def monzo(clock: Clock) -> FakeMonzo:
    return FakeMonzo(clock)


@pytest.fixture(autouse=True)
def network(vault: FakeSecretManager, monzo: FakeMonzo, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GCP_PROJECT", PROJECT)
    with respx.mock(assert_all_called=False) as router:
        vault.install(router)
        monzo.install(router)
        yield router


@pytest.fixture
def session(clock: Clock) -> auth.MonzoSession:
    return auth.MonzoSession()


async def _log_in(session: auth.MonzoSession, monzo: FakeMonzo) -> str:
    url = await session.begin_login(CALLBACK)
    state = parse_qs(urlsplit(url).query)["state"][0]
    return await session.finish_login(monzo.code, state, CALLBACK, expected_user=None)


# === LOGIN ===


async def test_login_url_has_exactly_monzos_documented_parameters(session) -> None:
    url = urlsplit(await session.begin_login(CALLBACK))
    query = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://auth.monzo.com/"
    assert set(query) == {"client_id", "redirect_uri", "response_type", "state"}
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [CALLBACK]
    assert query["response_type"] == ["code"]
    assert len(query["state"][0]) >= 43  # 256 bits, base64url


async def test_login_returns_the_user_and_stores_the_refresh_token(session, monzo, vault) -> None:
    assert await _log_in(session, monzo) == "user_owner"
    assert vault.secrets["monzo-refresh-token"] == [["SENTINEL-REFRESH-1", "ENABLED"]]


async def test_unknown_state_is_refused_without_calling_monzo(session, monzo) -> None:
    await session.begin_login(CALLBACK)
    with pytest.raises(cfg.MonzoError, match="start again"):
        await session.finish_login(monzo.code, "not-the-state", CALLBACK, expected_user=None)
    assert monzo.requests == []


async def test_state_works_only_once(session, monzo) -> None:
    url = await session.begin_login(CALLBACK)
    state = parse_qs(urlsplit(url).query)["state"][0]
    await session.finish_login(monzo.code, state, CALLBACK, expected_user=None)
    with pytest.raises(cfg.MonzoError, match="start again"):
        await session.finish_login(monzo.code, state, CALLBACK, expected_user=None)


async def test_state_expires_after_ten_minutes(session, monzo, clock) -> None:
    url = await session.begin_login(CALLBACK)
    state = parse_qs(urlsplit(url).query)["state"][0]
    clock.advance(minutes=10, seconds=1)
    with pytest.raises(cfg.MonzoError, match="start again"):
        await session.finish_login(monzo.code, state, CALLBACK, expected_user=None)


async def test_a_different_monzo_user_is_refused_and_logged_out(session, monzo, vault) -> None:
    monzo.user_id = "user_stranger"
    url = await session.begin_login(CALLBACK)
    state = parse_qs(urlsplit(url).query)["state"][0]
    with pytest.raises(cfg.MonzoError, match="different Monzo user"):
        await session.finish_login(monzo.code, state, CALLBACK, expected_user="user_owner")
    assert vault.secrets["monzo-refresh-token"] == []
    assert monzo.logouts == 1
    with pytest.raises(cfg.LoginNeededError):
        await session.get("/accounts")


async def test_rejected_code_is_a_clean_error(session, monzo) -> None:
    url = await session.begin_login(CALLBACK)
    state = parse_qs(urlsplit(url).query)["state"][0]
    with pytest.raises(cfg.MonzoError) as caught:
        await session.finish_login("WRONG-CODE", state, CALLBACK, expected_user=None)
    assert "LEAKY BODY" not in str(caught.value)
    assert "WRONG-CODE" not in str(caught.value)


# === TOKEN USE AND REFRESH ===


async def test_without_a_login_the_tools_say_so(session, monzo) -> None:
    with pytest.raises(cfg.LoginNeededError, match="/monzo/login"):
        await session.get("/accounts")
    assert monzo.requests == []


async def test_a_restart_recovers_from_the_stored_refresh_token(session, monzo, vault) -> None:
    await _log_in(session, monzo)
    restarted = auth.MonzoSession()
    body = await restarted.get("/accounts")
    assert body["accounts"][0]["id"] == ACCOUNT
    assert vault.secrets["monzo-refresh-token"][-1] == ["SENTINEL-REFRESH-2", "ENABLED"]


async def test_refresh_adds_a_version_and_disables_every_older_one(
    session, monzo, vault, clock
) -> None:
    await _log_in(session, monzo)
    for _ in range(2):
        clock.advance(hours=7)
        await session.get("/accounts")
    assert vault.states() == ["DISABLED", "DISABLED", "ENABLED"]


async def test_the_new_token_is_saved_before_the_old_one_is_disabled(
    session, monzo, vault, clock
) -> None:
    await _log_in(session, monzo)
    vault.calls.clear()
    clock.advance(hours=7)
    await session.get("/accounts")
    writes = [call for call in vault.calls if call.startswith("POST")]
    assert writes == [
        "POST monzo-refresh-token:addVersion",
        "POST monzo-refresh-token/versions/1:destroy",
    ]


async def test_a_live_token_is_reused(session, monzo, clock) -> None:
    await _log_in(session, monzo)
    clock.advance(hours=5)
    await session.get("/accounts")
    assert monzo.issued == 1


async def test_simultaneous_calls_refresh_once(session, monzo, clock) -> None:
    await _log_in(session, monzo)
    clock.advance(hours=7)
    await asyncio.gather(*(session.get("/accounts") for _ in range(5)))
    assert monzo.issued == 2


async def test_failed_save_keeps_the_old_version_and_is_retried(
    session, monzo, vault, clock
) -> None:
    await _log_in(session, monzo)
    clock.advance(hours=7)
    vault.fail_add = True
    await session.get("/accounts")  # still works: the new token is in memory
    assert vault.secrets["monzo-refresh-token"] == [["SENTINEL-REFRESH-1", "ENABLED"]]
    vault.fail_add = False
    await session.get("/accounts")
    assert vault.secrets["monzo-refresh-token"] == [
        ["SENTINEL-REFRESH-1", "DISABLED"],
        ["SENTINEL-REFRESH-2", "ENABLED"],
    ]
    assert monzo.issued == 2


async def test_refresh_uses_the_unsaved_token_when_saving_keeps_failing(
    session, monzo, vault, clock
) -> None:
    await _log_in(session, monzo)
    vault.fail_add = True
    for _ in range(2):
        clock.advance(hours=7)
        await session.get("/accounts")
    assert monzo.issued == 3


async def test_a_dead_refresh_token_asks_for_a_new_login(session, monzo, clock) -> None:
    await _log_in(session, monzo)
    monzo.refresh = "replaced-elsewhere"
    clock.advance(hours=7)
    with pytest.raises(cfg.LoginNeededError, match="/monzo/login"):
        await session.get("/accounts")


async def test_an_early_401_refreshes_once_and_retries(session, monzo) -> None:
    await _log_in(session, monzo)
    monzo.access = "invalidated-early"
    body = await session.get("/accounts")
    assert body["accounts"]
    assert monzo.issued == 2


# === REQUEST GUARD + ERRORS ===


@pytest.mark.parametrize(
    "path", ["/feed", "/webhooks", "/accounts/../feed", "/pots/pot_1/withdraw"]
)
async def test_only_listed_endpoints_can_be_called(session, monzo, path: str) -> None:
    await _log_in(session, monzo)
    monzo.requests.clear()
    with pytest.raises(cfg.MonzoError, match="not an allowed"):
        await session.get(path)
    assert monzo.requests == []


async def test_unapproved_access_has_its_own_error(session, monzo) -> None:
    monzo.approved = False
    await _log_in(session, monzo)
    with pytest.raises(auth.NotApprovedError, match="Monzo app"):
        await session.get("/accounts")


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (httpx.Response(429, json={"code": "too_many"}), "rate limit"),
        (httpx.Response(500, text="LEAKY BODY"), "HTTP 500"),
        (httpx.Response(200, text="LEAKY not json"), "unexpected"),
        (httpx.ConnectError("LEAKY host"), "reach Monzo"),
        (httpx.ReadTimeout("LEAKY host"), "reach Monzo"),
    ],
)
async def test_failures_are_sanitized(session, monzo, failure, message: str) -> None:
    await _log_in(session, monzo)
    monzo.fail_next = [failure]
    with pytest.raises(cfg.MonzoError, match=message) as caught:
        await session.get("/accounts")
    assert "LEAKY" not in str(caught.value)
    assert caught.value.__cause__ is None


async def test_nothing_secret_is_logged(session, monzo, vault, clock, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="connectors")
    await _log_in(session, monzo)
    clock.advance(hours=7)
    vault.fail_add = True
    await session.get("/accounts")
    assert "SENTINEL" not in caplog.text
    assert "could not be saved" in caplog.text
