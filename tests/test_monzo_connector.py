"""Monzo read tools, end to end: MCP dispatch -> session -> fake Monzo / Secret Manager."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from monzo_fakes import ACCOUNT, JOINT, PROJECT, Clock, FakeMonzo, FakeSecretManager, tx

from broker.connectors.registry import ConnectorRegistry
from connectors.monzo import adapter
from connectors.monzo import config as cfg
from connectors.monzo.service import MonzoService

CALLBACK = "https://broker.example.com/monzo/callback"
MONEY_TOOLS = {"move_to_pot", "move_from_pot", "cover_transaction"}
READ_TOOLS = {
    "list_accounts",
    "get_balance",
    "list_pots",
    "list_transactions",
    "spending_summary",
    "budget_status",
    "list_uncovered_transactions",
}

CONFIG = """
salary: {description_contains: acme payroll, min_amount_pence: 120000}
budget:
  - {name: Bills, monthly_pence: 60000, pot_id: pot_bills, categories: [bills]}
  - {name: Weekly spending, monthly_pence: 40000, weekly_pence: 9000, pot_id: pot_weekly,
     categories: [groceries, eating_out]}
  - {name: Emergency, target_pence: 90000, pot_id: pot_emergency}
  - {name: Holiday, monthly_pence: 10000}
  - {name: Float, monthly_pence: 15000, main_account: true}
moves:
  max_transfer_pence: 20000
  max_daily_pence: 30000
  min_main_balance_pence: 5000
  allowed_pots: [pot_weekly]
  never_withdraw: []
covers:
  never: [streamly]
  pots: [{pot_id: pot_weekly, categories: [groceries]}]
"""


def _pot(pot_id: str, name: str, balance: int, **extra: Any) -> dict[str, Any]:
    return {"id": pot_id, "name": name, "balance": balance, "currency": "GBP", "deleted": False,
            **extra}  # fmt: skip


def _history() -> list[dict[str, Any]]:
    """Payday is Fri 27 Nov 2026; "now" is Sat 19 Dec 2026."""
    return [
        tx("tx_oct_shop", "2026-10-30T10:00:00.000Z", -2500, category="groceries",
           merchant_name="Corner Shop"),
        tx("tx_pay", "2026-11-27T06:30:00.000Z", 200000, description="ACME PAYROLL LTD"),
        tx("tx_to_bills", "2026-11-27T08:00:00.000Z", -60000, pot="pot_bills"),
        tx("tx_to_weekly", "2026-11-27T08:01:00.000Z", -40000, pot="pot_weekly"),
        tx("tx_from_weekly", "2026-12-07T08:00:00.000Z", 9000, pot="pot_weekly"),
        tx("tx_expenses", "2026-12-02T09:00:00.000Z", 4210, description="ACME PAYROLL EXPENSES"),
        tx("tx_shop", "2026-12-05T10:00:00.000Z", -3000, category="groceries",
           merchant_name="Corner Shop"),
        tx("tx_refund", "2026-12-06T10:00:00.000Z", 500, category="groceries",
           merchant_name="Corner Shop"),
        tx("tx_cafe", "2026-12-06T12:00:00.000Z", -450, category="eating_out",
           merchant_name="Bean Cafe"),
        tx("tx_declined", "2026-12-06T13:00:00.000Z", -9900, category="shopping",
           merchant_name="Gadgets", decline_reason="INSUFFICIENT_FUNDS"),
        tx("tx_power", "2026-12-08T03:00:00.000Z", -6000, category="bills",
           description="POWER CO DD"),
        tx("tx_hidden", "2026-12-09T09:00:00.000Z", -20000, category="transfers",
           description="TO SAVINGS", include_in_spending=False),
        tx("tx_train", "2026-12-10T09:00:00.000Z", -1200, category="transport",
           merchant_name="Railway", settled=""),
    ]  # fmt: skip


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
    fake = FakeMonzo(clock)
    fake.transactions[ACCOUNT] = _history()
    fake.pots = [
        _pot("pot_bills", "Bills", 40000),
        _pot("pot_weekly", "Weekly spending", 38500, goal_amount=45000, locked=False),
        _pot("pot_emergency", "Emergency", 25000, locked=True),
        _pot("pot_gone", "Old pot", 0, deleted=True),
    ]
    return fake


@pytest.fixture(autouse=True)
def network(vault, monzo, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GCP_PROJECT", PROJECT)
    with respx.mock(assert_all_called=False) as router:
        vault.install(router)
        monzo.install(router)
        yield router


@pytest.fixture
def service(tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch) -> MonzoService:
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path / "monzo")
    monkeypatch.setattr(cfg, "CONFIG_PATH", tmp_path / "monzo.yaml")
    (tmp_path / "monzo.yaml").write_text(CONFIG)
    fresh = MonzoService()
    monkeypatch.setattr(adapter, "SERVICE", fresh)
    return fresh


@pytest.fixture
def connector():
    instance = ConnectorRegistry.get("monzo")
    if instance is None:  # another test module cleared the registry
        ConnectorRegistry.auto_register(adapter.MonzoConnector)
        instance = ConnectorRegistry.get("monzo")
    assert instance is not None
    return instance


async def _log_in(service: MonzoService, monzo: FakeMonzo) -> None:
    url = await service.start_login(CALLBACK)
    state = parse_qs(urlsplit(url).query)["state"][0]
    await service.complete_login(monzo.code, state, CALLBACK)
    assert service.background is not None
    await service.background


@pytest.fixture
async def call(service, monzo, connector):
    await _log_in(service, monzo)

    async def _call(tool: str, **arguments: Any) -> Any:
        reply = await connector.handle_mcp_request(
            method="tools/call",
            params={"name": tool, "arguments": arguments},
            request_id=1,
            access_token="",
        )
        result = reply["result"]
        text = result["content"][0]["text"]
        return f"ERROR {text}" if result.get("isError") else json.loads(text)

    return _call


# === REGISTRATION ===


async def test_exactly_the_agreed_tools_exist(connector) -> None:
    reply = await connector.handle_mcp_request(
        method="tools/list", params={}, request_id=1, access_token=""
    )
    tools = reply["result"]["tools"]
    assert {t["name"] for t in tools} == READ_TOOLS | MONEY_TOOLS
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    assert connector.meta.auth_mode == "none"
    assert connector.meta.is_native


async def test_read_tools_only_ever_read_from_monzo(call, monzo) -> None:
    monzo.requests.clear()
    for tool in READ_TOOLS - {"spending_summary"}:
        assert "ERROR" not in str(await call(tool))
    await call("spending_summary", from_date="2026-12-01", to_date="2026-12-19")
    assert set(monzo.paths()) <= {
        "GET /accounts",
        "GET /balance",
        "GET /pots",
        "GET /transactions",
    }


# === LOGIN LIFECYCLE ===


async def test_login_waits_for_app_approval_then_downloads(
    service, monzo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monzo.approved = False
    waits: list[float] = []

    async def approve_on_third_wait(seconds: float) -> None:
        waits.append(seconds)
        assert service.stage == "approval"
        monzo.approved = len(waits) >= 3

    monkeypatch.setattr("connectors.monzo.service.sleep", approve_on_third_wait)
    await _log_in(service, monzo)
    assert len(waits) == 3
    assert service.stage == "ready"
    assert len(service.store.query("SELECT id FROM tx")) == len(_history())


async def test_any_403_before_approval_means_keep_waiting(
    service, monzo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monzo doesn't document the error code it sends until the owner approves."""
    url = await service.start_login(CALLBACK)
    real = service.session.finish_login

    async def then_forbidden(*args: Any, **kwargs: Any) -> str:
        user = await real(*args, **kwargs)
        monzo.fail_next = [httpx.Response(403, json={"code": "forbidden.something_else"})] * 2
        return user

    async def no_wait(seconds: float) -> None:
        return None

    monkeypatch.setattr(service.session, "finish_login", then_forbidden)
    monkeypatch.setattr("connectors.monzo.service.sleep", no_wait)
    state = parse_qs(urlsplit(url).query)["state"][0]
    await service.complete_login(monzo.code, state, CALLBACK)
    await service.background
    assert service.stage == "ready"


async def test_a_failed_login_leaves_its_reason_in_the_log(
    service, monzo, caplog, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise cfg.MonzoError("Monzo's rate limit was hit. Wait a minute and try again")

    monkeypatch.setattr(service._sync, "sync", broken)
    await _log_in(service, monzo)
    assert service.stage == "failed"
    assert "rate limit" in caplog.text


async def test_login_gives_up_waiting_after_ten_minutes(
    service, monzo, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monzo.approved = False

    async def time_passes(seconds: float) -> None:
        clock.advance(seconds=60)

    monkeypatch.setattr("connectors.monzo.service.sleep", time_passes)
    await _log_in(service, monzo)
    assert service.stage == "failed"
    assert "approve" in service.problem


async def test_second_login_by_another_user_is_refused(service, monzo) -> None:
    await _log_in(service, monzo)
    monzo.user_id = "user_stranger"
    url = await service.start_login(CALLBACK)
    state = parse_qs(urlsplit(url).query)["state"][0]
    with pytest.raises(cfg.MonzoError, match="different Monzo user"):
        await service.complete_login(monzo.code, state, CALLBACK)


async def test_tools_say_when_the_history_is_still_downloading(call, service) -> None:
    service.stage = "downloading"
    assert "still downloading" in await call("list_transactions")


async def test_tools_without_any_login_point_to_the_login_page(service, connector) -> None:
    reply = await connector.handle_mcp_request(
        method="tools/call",
        params={"name": "get_balance", "arguments": {}},
        request_id=1,
        access_token="",
    )
    assert reply["result"]["isError"]
    assert "/monzo/login" in reply["result"]["content"][0]["text"]


# === ACCOUNTS, BALANCE, POTS ===


async def test_list_accounts_leaves_out_the_account_number(call) -> None:
    result = await call("list_accounts")
    assert result["accounts"] == [
        {
            "id": ACCOUNT,
            "type": "uk_retail",
            "description": "Current",
            "created": "2024-01-10T09:00:00.000Z",
            "closed": False,
            "is_current_account": True,
        }
    ]
    assert "12345678" not in json.dumps(result)
    assert "040004" not in json.dumps(result)


async def test_get_balance(call) -> None:
    result = await call("get_balance")
    assert result["balance"] == {"pence": 50000, "text": "£500.00"}
    assert result["total_balance"] == {"pence": 153500, "text": "£1,535.00"}
    assert result["spent_today"] == {"pence": 1250, "text": "£12.50"}


async def test_list_pots_shows_goal_and_lock_only_when_monzo_sends_them(call) -> None:
    pots = {p["name"]: p for p in (await call("list_pots"))["pots"]}
    assert set(pots) == {"Bills", "Weekly spending", "Emergency"}  # not the deleted one
    assert pots["Weekly spending"]["goal"] == {"pence": 45000, "text": "£450.00"}
    assert pots["Weekly spending"]["locked"] is False
    assert pots["Emergency"]["locked"] is True
    assert pots["Bills"]["goal"] == "not provided"
    assert pots["Bills"]["locked"] == "not provided"


async def test_two_personal_accounts_need_a_choice_in_config(call, monzo) -> None:
    monzo.accounts.append(dict(monzo.accounts[0], id="acc_second"))
    assert "current_account_id" in await call("get_balance")


async def test_a_joint_account_is_downloaded_but_is_not_the_current_one(
    service, monzo, connector
) -> None:
    monzo.accounts.append(dict(monzo.accounts[0], id=JOINT, type="uk_retail_joint"))
    monzo.transactions[JOINT] = [tx("tx_joint", "2026-12-01T10:00:00.000Z", -100)]
    await _log_in(service, monzo)
    assert service.stage == "ready"
    assert len(service.store.query("SELECT id FROM tx WHERE account_id = ?", (JOINT,))) == 1
    assert (await service.account(None))["id"] == ACCOUNT


# === TRANSACTIONS ===


async def test_list_transactions_newest_first_with_flags(call) -> None:
    result = await call("list_transactions", from_date="2026-12-06", to_date="2026-12-10")
    ids = [t["id"] for t in result["transactions"]]
    assert ids == [
        "tx_train", "tx_hidden", "tx_power", "tx_from_weekly", "tx_declined", "tx_cafe",
        "tx_refund",
    ]  # fmt: skip
    by_id = {t["id"]: t for t in result["transactions"]}
    assert by_id["tx_train"]["settled"] is False
    assert by_id["tx_declined"]["declined"] is True
    assert by_id["tx_from_weekly"]["pot_transfer"] is True
    assert by_id["tx_cafe"]["amount"] == {"pence": -450, "text": "-£4.50"}


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"category": "eating_out"}, {"tx_cafe"}),
        ({"merchant": "corner"}, {"tx_oct_shop", "tx_shop", "tx_refund"}),
        ({"merchant": "power co"}, {"tx_power"}),
        ({"merchant": "%"}, set()),
        ({"min_amount_pence": 40000}, {"tx_pay", "tx_to_bills", "tx_to_weekly"}),
        ({"max_amount_pence": 500}, {"tx_refund", "tx_cafe"}),
        ({"min_amount_pence": 450, "max_amount_pence": 450}, {"tx_cafe"}),
    ],
)
async def test_transaction_filters(call, filters, expected) -> None:
    result = await call("list_transactions", **filters)
    assert {t["id"] for t in result["transactions"]} == expected
    assert result["matching"] == len(expected)


async def test_limit_is_reported_not_silent(call) -> None:
    result = await call("list_transactions", limit=2)
    assert len(result["transactions"]) == 2
    assert result["matching"] == len(_history())


async def test_dates_follow_uk_time(call, monzo, clock) -> None:
    # 23:30 UTC on 30 June is 00:30 on 1 July in London.
    monzo.transactions[ACCOUNT].append(tx("tx_bst", "2026-06-30T23:30:00.000Z", -100))
    monzo.logged_in_at = clock.now
    adapter.SERVICE.store.save(ACCOUNT, monzo.transactions[ACCOUNT])
    july = await call("list_transactions", from_date="2026-07-01", to_date="2026-07-01")
    assert [t["id"] for t in july["transactions"]] == ["tx_bst"]
    assert july["transactions"][0]["time"] == "2026-07-01 00:30"


@pytest.mark.parametrize(
    "arguments",
    [
        {"from_date": "19/12/2026"},
        {"from_date": "2026-13-01"},
        {"from_date": "2026-12-02", "to_date": "2026-12-01"},
        {"limit": 0},
        {"limit": 501},
        {"limit": True},
        {"min_amount_pence": -5},
        {"min_amount_pence": 1.5},
        {"category": ""},
        {"merchant": "x" * 101},
        {"account_id": "acc_someone_else"},
    ],
)
async def test_bad_arguments_are_refused(call, arguments) -> None:
    assert str(await call("list_transactions", **arguments)).startswith("ERROR")


async def test_new_transactions_appear_without_logging_in_again(call, monzo, clock) -> None:
    clock.advance(minutes=30)
    monzo.transactions[ACCOUNT].append(tx("tx_fresh", "2026-12-19T12:10:00.000Z", -100))
    result = await call("list_transactions", limit=1)
    assert result["transactions"][0]["id"] == "tx_fresh"


async def test_missing_history_is_reported(call, service) -> None:
    service.store.set_gap(ACCOUNT, "2024-01-10T09:00:00.000Z")
    result = await call("list_transactions", limit=1)
    assert "2024-01-10" in result["warning"]
    assert "/monzo/login" in result["warning"]


# === SPENDING ===


async def test_spending_summary_nets_refunds_and_skips_non_spending(call) -> None:
    result = await call("spending_summary", from_date="2026-12-01", to_date="2026-12-19")
    # 3000 - 500 + 450 + 6000 + 1200; not pots, declined, hidden or money in
    assert result["total_spent"]["pence"] == 10150
    assert {c["category"]: c["spent"]["pence"] for c in result["by_category"]} == {
        "bills": 6000,
        "groceries": 2500,
        "transport": 1200,
        "eating_out": 450,
    }
    assert {m["merchant"]: m["spent"]["pence"] for m in result["by_merchant"]} == {
        "POWER CO DD": 6000,
        "Corner Shop": 2500,
        "Railway": 1200,
        "Bean Cafe": 450,
    }
    assert result["left_out_by_monzo"]["pence"] == 20000


async def test_spending_summary_needs_both_dates(call) -> None:
    assert str(await call("spending_summary", from_date="2026-12-01")).startswith("ERROR")


# === BUDGET ===


async def test_budget_month_starts_on_payday_not_on_the_expenses_payment(call) -> None:
    result = await call("budget_status")
    assert result["month_started"] == "2026-11-27"


async def test_the_month_carries_on_until_the_next_salary_lands(call, clock, monzo) -> None:
    clock.advance(days=9)  # 28 December, salary late
    assert (await call("budget_status"))["month_started"] == "2026-11-27"
    monzo.transactions[ACCOUNT].append(
        tx("tx_pay2", "2026-12-28T13:00:00.000Z", 200000, description="ACME PAYROLL LTD")
    )
    clock.advance(hours=2)
    assert (await call("budget_status"))["month_started"] == "2026-12-28"


async def test_an_early_salary_starts_the_month_early(call, clock, monzo) -> None:
    monzo.transactions[ACCOUNT].append(
        tx("tx_early", "2026-12-18T06:00:00.000Z", 200000, description="Acme Payroll Ltd")
    )
    clock.advance(minutes=5)
    assert (await call("budget_status"))["month_started"] == "2026-12-18"


async def test_budget_lines_compare_pots_and_spending(call) -> None:
    result = await call("budget_status")
    lines = {line["name"]: line for line in result["lines"]}
    bills = lines["Bills"]
    assert bills["budget"]["pence"] == 60000
    assert bills["pot_balance"]["pence"] == 40000
    assert bills["paid_in"]["pence"] == 60000
    assert bills["spent"]["pence"] == 6000
    assert bills["left_to_spend"]["pence"] == 54000
    assert lines["Emergency"]["still_to_save"]["pence"] == 65000
    assert lines["Float"]["main_account_balance"]["pence"] == 50000
    assert lines["Holiday"]["note"] == "No pot_id set in monzo.yaml"


async def test_weekly_money_counts_mondays_in_the_budget_month(call) -> None:
    lines = {line["name"]: line for line in (await call("budget_status"))["lines"]}
    weekly = lines["Weekly spending"]["weekly"]
    # Mondays from 27 Nov to 19 Dec: 30 Nov, 7 Dec, 14 Dec
    assert weekly["amount"]["pence"] == 9000
    assert weekly["due_so_far"]["pence"] == 27000
    assert weekly["moved_so_far"]["pence"] == 9000
    assert weekly["moved_since_monday"]["pence"] == 0
    assert weekly["this_week_done"] is False


async def test_spending_outside_every_budget_line_is_shown(call) -> None:
    result = await call("budget_status")
    assert [(c["category"], c["spent"]["pence"]) for c in result["spending_outside_budget"]] == [
        ("transport", 1200)
    ]


async def test_without_a_salary_payment_it_says_so_but_still_shows_pots(call, service) -> None:
    (cfg.CONFIG_PATH).write_text(CONFIG.replace("acme payroll", "someone else"))
    result = await call("budget_status")
    assert result["month_started"] is None
    assert "salary" in result["warning"]
    assert result["lines"][0]["pot_balance"]["pence"] == 40000
    assert "spent" not in result["lines"][0]


async def test_a_pot_id_that_no_longer_exists_is_flagged(call) -> None:
    cfg.CONFIG_PATH.write_text(CONFIG.replace("pot_id: pot_bills", "pot_id: pot_gone"))
    result = await call("budget_status")
    assert result["lines"][0]["note"] == "pot_id does not match an open pot"


async def test_a_broken_config_only_breaks_the_tool_that_needs_it(call) -> None:
    cfg.CONFIG_PATH.write_text("nonsense: true")
    assert str(await call("budget_status")).startswith("ERROR monzo.yaml is invalid")
    assert (await call("list_accounts"))["accounts"]


# === LEAKS ===


async def test_unexpected_failures_do_not_leak_data(call, monzo, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    monzo.fail_next = [httpx.Response(200, json={"pots": [{"name": "SENTINEL-POT"}]})]
    result = str(await call("list_pots"))
    assert result.startswith("ERROR")
    assert "SENTINEL" not in result
    for text in (caplog.text, result):
        assert "SENTINEL-ACCESS" not in text
        assert "SENTINEL-REFRESH" not in text
