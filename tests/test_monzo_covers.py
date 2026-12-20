"""Paying the current account back from pots: which payments, which pot, and never twice."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from monzo_fakes import ACCOUNT, JOINT, PROJECT, Clock, FakeMonzo, FakeSecretManager, iso, tx

from broker.connectors.registry import ConnectorRegistry
from connectors.monzo import adapter, moves
from connectors.monzo import config as cfg
from connectors.monzo.service import MonzoService

CALLBACK = "https://broker.example.com/monzo/callback"
CONFIG = """
salary: {description_contains: acme payroll, min_amount_pence: 120000}
budget: []
moves:
  max_transfer_pence: 20000
  max_daily_pence: 30000
  min_main_balance_pence: 5000
  allowed_pots: [pot_food, pot_fun, pot_fuel, pot_rainy]
  never_withdraw: [pot_rainy]
"""
COVERS = """
covers:
  never: [streamly]
  pots:
    - {pot_id: pot_fuel, merchants: [shopco pay at pump], merchant_codes: ["5541"]}
    - {pot_id: pot_food, merchants: [shopco, "farmer's"], categories: [groceries]}
    - {pot_id: pot_fun, merchants: [bean cafe], merchant_codes: ["5651"], categories: [eating_out]}
"""
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def card(tx_id: str, amount: int = -1250, *, hours_ago: float = 24, **extra: Any) -> dict[str, Any]:
    """A settled card payment at a shop that the food pot pays for."""
    if "pot" not in extra:
        extra = {"scheme": "mastercard", "merchant_name": "Shopco", **extra}
    if "code" in extra:
        extra["metadata"] = {"mcc": extra.pop("code")}
    return tx(tx_id, iso(NOW - timedelta(hours=hours_ago)), amount, **extra)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock(NOW)
    monkeypatch.setattr(cfg, "utcnow", fake)
    return fake


@pytest.fixture
def monzo(clock: Clock) -> FakeMonzo:
    fake = FakeMonzo(clock)
    fake.pots = [
        {"id": f"pot_{name.lower()}", "name": name, "balance": 25000, "deleted": False}
        for name in ("Food", "Fun", "Fuel", "Rainy", "Other")
    ]
    return fake


@pytest.fixture(autouse=True)
def network(monzo: FakeMonzo, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GCP_PROJECT", PROJECT)
    with respx.mock(assert_all_called=False) as router:
        FakeSecretManager().install(router)
        monzo.install(router)
        yield router


@pytest.fixture
async def service(tmp_path: Path, monzo, monkeypatch: pytest.MonkeyPatch) -> MonzoService:
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path / "monzo")
    monkeypatch.setattr(cfg, "CONFIG_PATH", tmp_path / "monzo.yaml")
    cfg.CONFIG_PATH.write_text(CONFIG + COVERS)
    fresh = MonzoService()
    monkeypatch.setattr(adapter, "SERVICE", fresh)
    monkeypatch.setattr(adapter, "MOVER", moves.PotMover(fresh))
    state = parse_qs(urlsplit(await fresh.start_login(CALLBACK)).query)["state"][0]
    await fresh.complete_login(monzo.code, state, CALLBACK)
    assert fresh.background is not None
    await fresh.background
    return fresh


@pytest.fixture
def call(service, clock):
    if ConnectorRegistry.get("monzo") is None:  # another test module cleared the registry
        ConnectorRegistry.auto_register(adapter.MonzoConnector)
    connector: Any = ConnectorRegistry.get("monzo")

    async def _call(tool: str, **arguments: Any) -> Any:
        clock.advance(seconds=1)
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


@pytest.fixture
def listed(call, monzo, clock):
    """Put these transactions in the account, then list what is uncovered."""

    async def _listed(*transactions: dict[str, Any]) -> dict[str, Any]:
        monzo.transactions[ACCOUNT].extend(transactions)
        clock.advance(minutes=2)
        return await call("list_uncovered_transactions")

    return _listed


def _audit() -> list[dict[str, Any]]:
    path = cfg.DATA_DIR / "audit.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _pot(monzo: FakeMonzo, pot_id: str) -> int:
    return next(p["balance"] for p in monzo.pots if p["id"] == pot_id)


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return [row["id"] for row in rows]


# === WHICH POT ===


@pytest.mark.parametrize(
    ("payment", "pot"),
    [
        ({"merchant_name": "Shopco"}, "Food"),
        ({"merchant_name": "Shopco", "description": "SHOPCO  PAY AT PUMP 12"}, "Fuel"),
        ({"merchant_name": "Shopco", "code": "5541"}, "Fuel"),
        ({"merchant_name": "Any Garage", "code": "5541"}, "Fuel"),
        ({"merchant_name": "Smart Clothes", "code": "5651", "category": "shopping"}, "Fun"),
        ({"merchant_name": None, "description": "CARD*SHOPCO_77 LONDON"}, "Food"),
        ({"merchant_name": "Farmer’s"}, "Food"),  # Monzo uses curly apostrophes
        ({"merchant_name": "FARMERS MARKET"}, "Food"),
        ({"merchant_name": "Bean Cafe", "category": "groceries"}, "Fun"),  # name beats category
        ({"merchant_name": "Anything", "category": "groceries"}, "Food"),
        ({"merchant_name": "Anything", "category": "eating_out"}, "Fun"),
        ({"merchant_name": "Shopcorner"}, "unmapped"),  # whole words only
        ({"merchant_name": "Megashopco"}, "unmapped"),
        ({"merchant_name": "Anything", "category": "shopping"}, "unmapped"),
    ],
)
async def test_suggested_pot(listed, payment, pot) -> None:
    [row] = (await listed(card("tx_1", **payment)))["uncovered"]
    suggested = row["suggested_pot"]
    assert (suggested if pot == "unmapped" else suggested["name"]) == pot


async def test_the_suggestion_says_why_and_gives_the_pot_id(listed) -> None:
    [row] = (await listed(card("tx_1")))["uncovered"]
    assert row["suggested_pot"] == {"id": "pot_food", "name": "Food", "because": "name: shopco"}
    assert row["amount"]["text"] == "-£12.50"
    assert row["status"] == "ready"


# === WHICH PAYMENTS ===


async def test_only_payments_out_of_the_current_account_are_listed(listed, monzo) -> None:
    monzo.accounts.append(
        {"id": JOINT, "type": "uk_retail_joint", "closed": False,
         "created": "2024-01-10T09:00:00.000Z"}
    )  # fmt: skip
    monzo.transactions[JOINT] = [card("tx_joint")]
    result = await listed(
        card("tx_card"),
        card("tx_debit", scheme="bacs", merchant_name=None, description="SHOPCO DD"),
        card("tx_refund", 700),
        card("tx_declined", decline_reason="INSUFFICIENT_FUNDS"),
        card("tx_check", 0),
        card("tx_friend", scheme="payport_faster_payments"),
        card("tx_flex", scheme="monzo_flex"),
        card("tx_plan", scheme="monzo_paid"),
        card("tx_pot", pot="pot_food"),
        card("tx_salary", 200000, scheme="bacs"),
    )
    assert sorted(_ids(result["uncovered"])) == ["tx_card", "tx_debit"]


async def test_never_covered_payments_are_kept_apart(listed) -> None:
    result = await listed(card("tx_1", merchant_name="Streamly", category="groceries"))
    assert result["uncovered"] == []
    assert _ids(result["never_covered"]) == ["tx_1"]


async def test_seven_days_and_no_more(listed) -> None:
    # The list is made 2 minutes and 1 second after NOW.
    result = await listed(card("tx_old", hours_ago=168), card("tx_new", hours_ago=167.9))
    assert _ids(result["uncovered"]) == ["tx_new"]


async def test_an_unsettled_payment_is_marked(listed) -> None:
    [row] = (await listed(card("tx_1", settled="")))["uncovered"]
    assert "not settled" in row["status"]


# === ALREADY PAID BACK ===


@pytest.mark.parametrize(
    "money_back",
    [
        card("tx_back", 1250, hours_ago=23, pot="pot_food"),  # by hand, in the Monzo app
        card("tx_back", 1250, hours_ago=24.5, pot="pot_food"),  # moved just before paying
        card("tx_back", 1250, hours_ago=23, scheme="monzo_flex", merchant_name=None),
        card("tx_back", 1250, hours_ago=23),  # refunded in full
    ],
)
async def test_a_payment_that_was_already_paid_back(listed, call, monzo, money_back) -> None:
    result = await listed(card("tx_1"), money_back)
    assert result["uncovered"] == []
    assert _ids(result["already_paid_back"]) == ["tx_1"]
    refused = await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    assert "already" in refused
    assert monzo.moves() == []


@pytest.mark.parametrize(
    "unrelated",
    [
        card("tx_other", 1249, hours_ago=23, pot="pot_food"),
        card("tx_other", 1250, hours_ago=60, pot="pot_food"),
        card("tx_other", 1250, hours_ago=23, merchant_name="Another Shop"),
        card("tx_other", 1250, hours_ago=25),  # a refund can't come before the payment
        card("tx_other", 1250, hours_ago=23, scheme="payport_faster_payments"),
    ],
)
async def test_other_money_in_does_not_pay_a_payment_back(listed, unrelated) -> None:
    assert _ids((await listed(card("tx_1"), unrelated))["uncovered"]) == ["tx_1"]


async def test_money_back_once_only_pays_for_one_of_two_equal_payments(listed) -> None:
    result = await listed(
        card("tx_first", hours_ago=48),
        card("tx_second", hours_ago=24),
        card("tx_back", 1250, hours_ago=23, pot="pot_food"),
    )
    assert _ids(result["uncovered"]) == ["tx_first"]
    assert _ids(result["already_paid_back"]) == ["tx_second"]


async def test_a_cover_is_not_mistaken_for_paying_back_another_payment(listed, call) -> None:
    await listed(card("tx_first", hours_ago=3), card("tx_second", hours_ago=2))
    await call("cover_transaction", transaction_id="tx_first", pot_id="pot_food")
    result = await listed()
    assert _ids(result["uncovered"]) == ["tx_second"]
    assert result["already_paid_back"] == []


# === COVERING ===


async def test_cover_moves_exactly_the_payment_amount(listed, call, monzo) -> None:
    await listed(card("tx_1"))
    result = await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    assert result["covered"]["id"] == "tx_1"
    assert result["moved"] == {"pence": 1250, "text": "£12.50"}
    assert (result["from"], result["to"]) == ("Food", "Current account")
    assert _pot(monzo, "pot_food") == 23750
    assert monzo.balances[ACCOUNT] == 51250
    assert (await listed())["uncovered"] == []
    assert [entry["event"] for entry in _audit()] == ["attempt", "done"]
    assert {entry["transaction_id"] for entry in _audit()} == {"tx_1"}


async def test_any_allowed_pot_can_be_chosen(listed, call, monzo) -> None:
    await listed(card("tx_1", merchant_name="Unknown"))
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_fun")
    assert _pot(monzo, "pot_fun") == 23750


@pytest.mark.parametrize("pot_id", ["pot_food", "pot_fun"])
async def test_a_second_cover_is_refused_even_after_a_restart(
    listed, call, monzo, monkeypatch, pot_id
) -> None:
    await listed(card("tx_1"))
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    restarted = MonzoService()
    monkeypatch.setattr(adapter, "SERVICE", restarted)
    monkeypatch.setattr(adapter, "MOVER", moves.PotMover(restarted))
    refused = await call("cover_transaction", transaction_id="tx_1", pot_id=pot_id)
    assert "already covered" in refused
    assert len(monzo.moves()) == 1
    assert _audit()[-1]["event"] == "refused"
    assert _audit()[-1]["transaction_id"] == "tx_1"


async def test_two_covers_at_once_move_the_money_once(listed, call, monzo) -> None:
    await listed(card("tx_1"))
    results = await asyncio.gather(
        *(call("cover_transaction", transaction_id="tx_1", pot_id="pot_food") for _ in range(2))
    )
    assert sum(isinstance(result, dict) for result in results) == 1
    assert _pot(monzo, "pot_food") == 23750


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("payment", "arguments", "reason"),
    [
        (card("tx_1"), {"transaction_id": "tx_2"}, "not in your current account"),
        (card("tx_1"), {"transaction_id": "../tx_1"}, "transaction_id"),
        (card("tx_1"), {"transaction_id": ["tx_1"]}, "transaction_id"),
        (card("tx_1", 1250), {}, "not a card or Direct Debit payment"),
        (card("tx_1", pot="pot_food"), {}, "not a card or Direct Debit payment"),
        (card("tx_1", scheme="payport_faster_payments"), {}, "not a card or Direct Debit payment"),
        (card("tx_1", scheme="monzo_flex"), {}, "not a card or Direct Debit payment"),
        (card("tx_1", decline_reason="LOST"), {}, "not a card or Direct Debit payment"),
        (card("tx_1", merchant_name="Streamly"), {}, "never"),
        (card("tx_1", hours_ago=168), {}, "7 days"),
        (card("tx_1", settled=""), {}, "not settled"),
        (card("tx_1"), {"pot_id": "pot_other"}, "allowed_pots"),
        (card("tx_1"), {"pot_id": "pot_rainy"}, "never_withdraw"),
        (card("tx_1", -20001), {}, "£200.00"),
    ],
)
async def test_refused_covers_never_reach_monzo(  # noqa: PLR0913 -- parametrized
    listed, call, monzo, payment, arguments, reason, dry_run
) -> None:
    await listed(payment)
    wanted = {"transaction_id": "tx_1", "pot_id": "pot_food", "dry_run": dry_run, **arguments}
    refused = await call("cover_transaction", **wanted)
    assert refused.startswith("ERROR")
    assert reason in refused
    assert monzo.moves() == []
    [entry] = _audit()
    assert entry["event"] == ("dry_run" if dry_run else "refused")
    assert reason in entry["reason"]


async def test_a_pot_without_enough_money_is_refused(listed, call, monzo) -> None:
    monzo.pots[0]["balance"] = 1249
    await listed(card("tx_1"))
    assert "Not enough money" in await call(
        "cover_transaction", transaction_id="tx_1", pot_id="pot_food"
    )
    assert monzo.moves() == []


async def test_covers_count_towards_the_daily_limit(listed, call, monzo) -> None:
    await listed(card("tx_1", -15000), card("tx_2", -15001))
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    refused = await call("cover_transaction", transaction_id="tx_2", pot_id="pot_fun")
    assert "£150.00 left today" in refused
    assert len(monzo.moves()) == 1


async def test_without_cover_rules_nothing_is_covered(listed, call, monzo) -> None:
    await listed(card("tx_1"))
    cfg.CONFIG_PATH.write_text(CONFIG)
    assert "switched off" in await call("list_uncovered_transactions")
    assert "switched off" in await call(
        "cover_transaction", transaction_id="tx_1", pot_id="pot_food"
    )
    assert monzo.moves() == []


# === DRY RUNS ===


async def test_a_dry_run_reports_and_moves_nothing(listed, call, monzo) -> None:
    await listed(card("tx_1"))
    result = await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food", dry_run=True)
    assert result["dry_run"] is True
    assert result["would_move"]["pence"] == 1250
    assert result["pot_balance"]["after"]["pence"] == 23750
    assert result["current_account_balance"]["after"]["pence"] == 51250
    assert "moved" not in result
    assert monzo.moves() == []
    [entry] = _audit()
    assert (entry["event"], entry["transaction_id"], entry["amount_pence"]) == (
        "dry_run", "tx_1", 1250,
    )  # fmt: skip


async def test_dry_runs_use_no_allowance_and_cover_nothing(listed, call, monzo) -> None:
    await listed(card("tx_1", -20000))
    for _ in range(3):
        await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food", dry_run=True)
    result = await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    assert result["left_today"]["pence"] == 10000


@pytest.mark.parametrize("dry_run", ["true", "false", 1, 0, None])
async def test_an_unclear_dry_run_flag_moves_nothing(listed, call, monzo, dry_run) -> None:
    await listed(card("tx_1"))
    refused = await call(
        "cover_transaction", transaction_id="tx_1", pot_id="pot_food", dry_run=dry_run
    )
    assert "dry_run" in refused
    assert monzo.moves() == []


# === WHEN MONZO'S ANSWER IS LOST OR A REFUSAL ===


async def test_repeating_an_unclear_cover_moves_the_money_once(listed, call, monzo) -> None:
    monzo.fail_moves = [httpx.ReadTimeout("SENTINEL")]  # it never arrived
    await listed(card("tx_1"))
    assert "may or may not" in await call(
        "cover_transaction", transaction_id="tx_1", pot_id="pot_food"
    )
    [row] = (await listed())["uncovered"]
    assert "earlier try" in row["status"]
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    assert len({move["dedupe_id"] for move in monzo.moves()}) == 1
    assert _pot(monzo, "pot_food") == 23750


async def test_a_lost_reply_is_settled_from_the_history(listed, call, monzo) -> None:
    monzo.lose_replies = 1  # the money moved, but the broker never heard
    await listed(card("tx_1"))
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    assert (await listed())["uncovered"] == []
    assert "already covered" in await call(
        "cover_transaction", transaction_id="tx_1", pot_id="pot_food"
    )
    assert len(monzo.moves()) == 1


async def test_an_unclear_cover_cannot_switch_pots(listed, call, monzo) -> None:
    monzo.fail_moves = [httpx.ReadTimeout("SENTINEL")]
    await listed(card("tx_1"))
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    refused = await call("cover_transaction", transaction_id="tx_1", pot_id="pot_fun")
    assert "may have gone through" in refused
    assert len(monzo.moves()) == 1


async def test_an_old_unclear_cover_is_not_started_again(listed, call, monzo, clock) -> None:
    monzo.fail_moves = [httpx.ReadTimeout("SENTINEL")]
    await listed(card("tx_1"))
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    clock.advance(hours=25)
    refused = await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    assert "may have gone through" in refused
    assert len(monzo.moves()) == 1


async def test_a_plain_move_never_stands_in_for_an_unclear_cover(listed, call, monzo) -> None:
    monzo.fail_moves = [httpx.ReadTimeout("SENTINEL")]
    await listed(card("tx_1"))
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    await call("move_from_pot", pot_id="pot_food", amount_pence=1250)
    assert len({move["dedupe_id"] for move in monzo.moves()}) == 2


async def test_a_cover_monzo_refused_can_be_tried_again(listed, call, monzo) -> None:
    monzo.fail_moves = [httpx.Response(400, json={"code": "bad_request"})]
    await listed(card("tx_1"))
    assert "did not move" in await call(
        "cover_transaction", transaction_id="tx_1", pot_id="pot_food"
    )
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_fun")
    assert _pot(monzo, "pot_fun") == 23750


async def test_the_claim_is_on_disk_before_monzo_is_asked(
    listed, call, service, monkeypatch
) -> None:
    await listed(card("tx_1"))
    seen = []

    async def look_then_stop(move: Any) -> dict[str, Any]:
        seen.extend(MonzoService().store.covers())
        raise RuntimeError("the broker stopped here")

    monkeypatch.setattr(service.session, "move", look_then_stop)
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    assert seen == ["tx_1"]


async def test_a_move_made_in_the_app_a_moment_ago_counts(listed, call, monzo, clock) -> None:
    await listed(card("tx_1"))
    back = tx("tx_back", iso(clock.now), 1250, pot="pot_food")
    monzo.transactions[ACCOUNT].append(back)
    assert "already paid back" in await call(
        "cover_transaction", transaction_id="tx_1", pot_id="pot_food"
    )
    assert monzo.moves() == []


async def test_a_cover_counts_before_monzo_shows_it_in_the_history(listed, call, monzo) -> None:
    await listed(card("tx_1"))
    await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    monzo.transactions[ACCOUNT].pop()
    assert (await listed())["uncovered"] == []
    assert "already covered" in await call(
        "cover_transaction", transaction_id="tx_1", pot_id="pot_food"
    )


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_refusal_without_an_amount_does_not_block_later_moves(
    listed, call, monzo, dry_run
) -> None:
    await listed(card("tx_1"), card("tx_2", settled=""))
    for refused in ("tx_2", "tx_unknown"):
        await call("cover_transaction", transaction_id=refused, pot_id="pot_food", dry_run=dry_run)
    result = await call("cover_transaction", transaction_id="tx_1", pot_id="pot_food")
    assert result["moved"]["pence"] == 1250
