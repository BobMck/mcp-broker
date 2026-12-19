"""The /monzo/* web pages: Cloudflare Access gate, login flow, and what reaches the logs."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from monzo_fakes import PROJECT, Clock, FakeMonzo, FakeSecretManager
from test_consent_access_gate import _KEY, CERTS_URL, KID, _claims, _gate, _jwks, _jwt

from broker import main
from broker.config import BrokerConfig, BrokerSettings, OAuthInboundConfig
from broker.connectors.registry import ConnectorRegistry
from broker.services import log_redaction
from connectors.monzo import adapter
from connectors.monzo import config as cfg
from connectors.monzo.service import MonzoService

PAGES = ["/monzo/login", "/monzo/callback", "/monzo/status"]


def _settings(*, gated: bool = True) -> BrokerSettings:
    return BrokerSettings(
        broker=BrokerConfig(
            admin_key="a" * 32,
            encryption_keys=["unused"],
            state_secret="s" * 32,
            public_url="https://broker.example.com/",
            oauth=OAuthInboundConfig(
                enabled=True, app_key="acme:app", consent_access_gate=_gate() if gated else None
            ),
        ),
        clients={"acme": {"app": {}}},
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock(datetime(2026, 12, 19, 12, 0, tzinfo=UTC))
    monkeypatch.setattr(cfg, "utcnow", fake)
    return fake


@pytest.fixture
def monzo(clock: Clock) -> FakeMonzo:
    return FakeMonzo(clock)


@pytest.fixture(autouse=True)
def network(monzo: FakeMonzo, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GCP_PROJECT", PROJECT)
    with respx.mock(assert_all_called=False) as router:
        FakeSecretManager().install(router)
        monzo.install(router)
        router.get(CERTS_URL).respond(json=_jwks((KID, _KEY)))
        yield router


@pytest.fixture(autouse=True)
def service(tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch) -> MonzoService:
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path / "monzo")
    monkeypatch.setattr(main, "_settings", _settings())
    fresh = MonzoService()
    monkeypatch.setattr(adapter, "SERVICE", fresh)
    if ConnectorRegistry.get("monzo") is None:
        ConnectorRegistry.auto_register(adapter.MonzoConnector)
    return fresh


@pytest.fixture
async def browser():
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://broker.example.com"
    ) as client:
        yield client


@pytest.fixture
def signed_in() -> dict[str, str]:
    return {"cf-access-jwt-assertion": _jwt()}


# === WHO CAN OPEN THE PAGES ===


@pytest.mark.parametrize("page", PAGES)
async def test_pages_refuse_visitors_without_a_cloudflare_login(browser, monzo, page) -> None:
    reply = await browser.get(page)
    assert reply.status_code == 403
    assert monzo.requests == []


@pytest.mark.parametrize("page", PAGES)
async def test_pages_refuse_the_wrong_person(browser, monzo, page) -> None:
    stranger = _jwt(_claims(email="mallory@example.com"))
    reply = await browser.get(page, headers={"cf-access-jwt-assertion": stranger})
    assert reply.status_code == 403
    assert monzo.requests == []


@pytest.mark.parametrize("page", PAGES)
async def test_pages_refuse_everyone_when_the_gate_is_not_configured(
    browser, monzo, signed_in, monkeypatch: pytest.MonkeyPatch, page
) -> None:
    monkeypatch.setattr(main, "_settings", _settings(gated=False))
    reply = await browser.get(page, headers=signed_in)
    assert reply.status_code == 403
    assert "consent_access_gate" in reply.text
    assert monzo.requests == []


async def test_pages_do_not_exist_when_the_connector_is_off(
    browser, signed_in, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ConnectorRegistry, "get", classmethod(lambda cls, name: None))
    assert (await browser.get("/monzo/login", headers=signed_in)).status_code == 404


async def test_other_monzo_paths_still_need_a_broker_key(browser, signed_in) -> None:
    assert (await browser.get("/monzo/other", headers=signed_in)).status_code in (401, 503)


# === LOGIN FLOW ===


async def test_the_whole_login(browser, signed_in, service, monzo) -> None:
    monzo.approved = False
    go = await browser.get("/monzo/login", headers=signed_in)
    assert go.status_code == 302
    target = urlsplit(go.headers["location"])
    query = parse_qs(target.query)
    assert target.netloc == "auth.monzo.com"
    assert query["redirect_uri"] == ["https://broker.example.com/monzo/callback"]

    back = await browser.get(
        "/monzo/callback",
        params={"code": monzo.code, "state": query["state"][0]},
        headers=signed_in,
    )
    assert back.status_code == 303  # the code leaves the address bar
    assert back.headers["location"] == "/monzo/status"

    waiting = await browser.get("/monzo/status", headers=signed_in)
    assert "Open the Monzo app" in waiting.text
    assert 'http-equiv="refresh"' in waiting.text
    assert service.background is not None
    service.background.cancel()


@pytest.mark.parametrize(
    ("stage", "expected", "reloads"),
    [
        ("idle", "/monzo/login", False),
        ("approval", "Open the Monzo app", True),
        ("downloading", "Downloading", True),
        ("ready", "Monzo is connected", False),
        ("failed", "Try again", False),
    ],
)
async def test_status_page_for_each_stage(
    browser, signed_in, service, stage, expected, reloads
) -> None:
    service.stage = stage
    page = await browser.get("/monzo/status", headers=signed_in)
    assert page.status_code == 200
    assert expected in page.text
    assert ('http-equiv="refresh"' in page.text) is reloads


async def test_callback_with_a_made_up_state_is_refused(browser, signed_in, monzo) -> None:
    reply = await browser.get(
        "/monzo/callback", params={"code": monzo.code, "state": "made-up"}, headers=signed_in
    )
    assert reply.status_code == 400
    assert monzo.requests == []


async def test_refusing_at_monzo_gives_a_clean_page(browser, signed_in) -> None:
    reply = await browser.get(
        "/monzo/callback",
        params={"error": "<script>alert(1)</script>", "state": "x"},
        headers=signed_in,
    )
    assert reply.status_code == 400
    assert "<script>" not in reply.text


async def test_problem_text_is_escaped(browser, signed_in, service) -> None:
    service.stage, service.problem = "failed", "<b>bad</b>"
    page = await browser.get("/monzo/status", headers=signed_in)
    assert "<b>bad</b>" not in page.text


async def test_pages_are_never_cached_framed_or_leaked_by_referrer(browser, signed_in) -> None:
    headers = (await browser.get("/monzo/status", headers=signed_in)).headers
    assert headers["cache-control"] == "no-store"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    assert "default-src 'none'" in headers["content-security-policy"]


# === LOGS ===


def _access_line(path: str) -> str:
    """Format one request the way uvicorn's access logger does."""
    logger = logging.getLogger("uvicorn.access")
    record = logger.makeRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "GET", path, "1.1", 303), None,
    )  # fmt: skip
    assert logger.filter(record)
    return record.getMessage()


def test_login_codes_are_kept_out_of_the_access_log() -> None:
    log_redaction.install()
    line = _access_line("/monzo/callback?code=SENTINEL-CODE&state=SENTINEL-STATE")
    assert "SENTINEL" not in line
    assert "/monzo/callback?[redacted]" in line
    assert "SENTINEL" not in _access_line("/oauth/github/callback?code=SENTINEL")


def test_ordinary_access_log_lines_are_unchanged() -> None:
    log_redaction.install()
    assert "/status?x=1 " in _access_line("/status?x=1")


def test_installing_twice_adds_one_filter() -> None:
    log_redaction.install()
    before = len(logging.getLogger("uvicorn.access").filters)
    log_redaction.install()
    assert len(logging.getLogger("uvicorn.access").filters) == before


def test_request_urls_are_not_logged_by_httpx() -> None:
    log_redaction.install()
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
