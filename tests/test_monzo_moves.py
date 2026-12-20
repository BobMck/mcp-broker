"""Money tools, end to end: every rule, the audit log, and never moving money twice."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from monzo_fakes import ACCOUNT, PROJECT, Clock, FakeMonzo, FakeSecretManager, iso, tx

from broker.connectors.registry import ConnectorRegistry
from connectors.monzo import adapter, moves
from connectors.monzo import config as cfg
from connectors.monzo.auth import MonzoSession, PotMove
from connectors.monzo.service import MonzoService

CALLBACK = "https://broker.example.com/monzo/callback"
CONFIG = """
salary: {description_contains: acme payroll, min_amount_pence: 120000}
budget:
  - {name: Weekly, monthly_pence: 40000, weekly_pence: 9000, pot_id: pot_weekly}
"""
RULES = """
moves:
  max_transfer_pence: 20000
  max_daily_pence: 30000
  min_main_balance_pence: 5000
  allowed_pots: [pot_weekly, pot_bills, pot_gone]
  never_withdraw: [pot_bills]
"""


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock(datetime(2026, 12, 16, 12, 0, tzinfo=UTC))
    monkeypatch.setattr(cfg, "utcnow", fake)
    return fake


@pytest.fixture
def monzo(clock: Clock) -> FakeMonzo:
    fake = FakeMonzo(clock)
    fake.pots = [
        {"id": pot_id, "name": name, "balance": 25000, "currency": "GBP", "deleted": deleted}
        for pot_id, name, deleted in [
            ("pot_weekly", "Weekly", False),
            ("pot_bills", "Bills", False),
            ("pot_other", "Other", False),
            ("pot_gone", "Gone", True),
        ]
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
    """Logged in and downloaded, with the move rules in place."""
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path / "monzo")
    monkeypatch.setattr(cfg, "CONFIG_PATH", tmp_path / "monzo.yaml")
    cfg.CONFIG_PATH.write_text(CONFIG + RULES)
    fresh = MonzoService()
    monkeypatch.setattr(adapter, "SERVICE", fresh)
    monkeypatch.setattr(adapter, "MOVER", moves.PotMover(fresh))
    state = parse_qs(urlsplit(await fresh.start_login(CALLBACK)).query)["state"][0]
    await fresh.complete_login(monzo.code, state, CALLBACK)
    assert fresh.background is not None
    await fresh.background
    return fresh


@pytest.fixture
def call(service):
    if ConnectorRegistry.get("monzo") is None:  # another test module cleared the registry
        ConnectorRegistry.auto_register(adapter.MonzoConnector)
    connector: Any = ConnectorRegistry.get("monzo")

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


def _audit() -> list[dict[str, Any]]:
    path = cfg.DATA_DIR / "audit.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _pot(monzo: FakeMonzo, pot_id: str) -> int:
    return next(p["balance"] for p in monzo.pots if p["id"] == pot_id)


# === A NORMAL MOVE ===


async def test_move_to_pot(call, monzo) -> None:
    result = await call("move_to_pot", pot_id="pot_weekly", amount_pence=1500)
    assert result["moved"] == {"pence": 1500, "text": "£15.00"}
    assert (result["from"], result["to"]) == ("Current account", "Weekly")
    assert result["current_account_balance"]["before"]["pence"] == 50000
    assert result["current_account_balance"]["after"]["pence"] == 48500
    assert result["pot_balance"]["before"]["pence"] == 25000
    assert result["pot_balance"]["after"]["pence"] == 26500
    assert result["left_today"]["pence"] == 28500
    [sent] = monzo.moves()
    assert sent["source_account_id"] == ACCOUNT
    assert len(sent["dedupe_id"]) >= 32


async def test_move_from_pot(call, monzo) -> None:
    result = await call("move_from_pot", pot_id="pot_weekly", amount_pence=1500)
    assert (result["from"], result["to"]) == ("Weekly", "Current account")
    assert result["pot_balance"]["after"]["pence"] == 23500
    assert result["current_account_balance"]["after"]["pence"] == 51500
    assert monzo.moves()[0]["destination_account_id"] == ACCOUNT


async def test_money_tools_only_use_the_two_pot_endpoints(call, monzo) -> None:
    monzo.requests.clear()
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)
    await call("move_from_pot", pot_id="pot_weekly", amount_pence=1)
    assert set(monzo.paths()) == {
        "GET /accounts",
        "GET /pots",
        "GET /balance",
        "PUT /pots/pot_weekly/deposit",
        "PUT /pots/pot_weekly/withdraw",
    }


async def test_each_move_gets_its_own_dedupe_id(call, monzo) -> None:
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert len(monzo.moved) == 2
    assert _pot(monzo, "pot_weekly") == 25200


async def test_the_budget_sees_a_move_straight_away(call, monzo, clock) -> None:
    monzo.transactions[ACCOUNT].append(
        tx("tx_pay", "2026-12-01T06:00:00.000Z", 200000, description="ACME PAYROLL")
    )
    clock.advance(minutes=2)
    await call("budget_status")
    await call("move_from_pot", pot_id="pot_weekly", amount_pence=9000)
    monzo.transactions[ACCOUNT].append(tx("tx_move", iso(clock.now), 9000, pot="pot_weekly"))
    clock.advance(seconds=1)
    [line] = (await call("budget_status"))["lines"]
    assert line["weekly"]["this_week_done"] is True


# === RULES ===


@pytest.mark.parametrize(
    ("tool", "arguments", "reason"),
    [
        ("move_to_pot", {"pot_id": "pot_other", "amount_pence": 100}, "allowed_pots"),
        ("move_to_pot", {"pot_id": "Weekly", "amount_pence": 100}, "allowed_pots"),
        ("move_to_pot", {"pot_id": "pot_weekly/../x", "amount_pence": 100}, "allowed_pots"),
        ("move_to_pot", {"pot_id": ["pot_weekly"], "amount_pence": 100}, "allowed_pots"),
        ("move_to_pot", {"pot_id": "pot_gone", "amount_pence": 100}, "open pots"),
        ("move_from_pot", {"pot_id": "pot_bills", "amount_pence": 1}, "never_withdraw"),
        ("move_to_pot", {"pot_id": "pot_weekly", "amount_pence": 20001}, "£200.00"),
        ("move_to_pot", {"pot_id": "pot_weekly", "amount_pence": 0}, "whole number"),
        ("move_to_pot", {"pot_id": "pot_weekly", "amount_pence": -100}, "whole number"),
        ("move_to_pot", {"pot_id": "pot_weekly", "amount_pence": 10.5}, "whole number"),
        ("move_to_pot", {"pot_id": "pot_weekly", "amount_pence": "100"}, "whole number"),
        ("move_to_pot", {"pot_id": "pot_weekly", "amount_pence": True}, "whole number"),
    ],
)
async def test_refused_moves_never_reach_monzo(call, monzo, tool, arguments, reason) -> None:
    result = await call(tool, **arguments)
    assert result.startswith("ERROR")
    assert reason in result
    assert monzo.moves() == []
    [entry] = _audit()
    assert entry["event"] == "refused"
    assert reason in entry["reason"]


async def test_deposits_into_a_never_withdraw_pot_are_fine(call, monzo) -> None:
    await call("move_to_pot", pot_id="pot_bills", amount_pence=100)
    assert _pot(monzo, "pot_bills") == 25100


async def test_exactly_the_transfer_limit_is_allowed(call, monzo) -> None:
    assert "ERROR" not in await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)


async def test_daily_limit_counts_both_directions_to_the_penny(call, monzo) -> None:
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    over = await call("move_from_pot", pot_id="pot_weekly", amount_pence=10001)
    assert "£100.00 left today" in over
    exact = await call("move_from_pot", pot_id="pot_weekly", amount_pence=10000)
    assert exact["left_today"]["pence"] == 0
    assert "ERROR" in await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)
    assert len(monzo.moves()) == 2


async def test_daily_limit_resets_at_uk_midnight(call, clock) -> None:
    clock.now = datetime(2027, 6, 10, 22, 30, tzinfo=UTC)  # 23:30 in London
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    clock.now = datetime(2027, 6, 10, 22, 59, tzinfo=UTC)
    assert "ERROR" in await call("move_from_pot", pot_id="pot_weekly", amount_pence=20000)
    clock.now = datetime(2027, 6, 10, 23, 1, tzinfo=UTC)  # 00:01 in London
    assert "ERROR" not in await call("move_from_pot", pot_id="pot_weekly", amount_pence=20000)
    clock.now = datetime(2027, 6, 11, 8, 0, tzinfo=UTC)  # still the same London day
    assert "ERROR" in await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)


async def test_daily_limit_survives_a_restart(call, service, monkeypatch) -> None:
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    monkeypatch.setattr(adapter, "MOVER", moves.PotMover(service))
    assert "ERROR" in await call("move_to_pot", pot_id="pot_weekly", amount_pence=10001)


async def test_two_moves_at_once_cannot_both_pass_the_daily_limit(
    call, service, monzo, monkeypatch
) -> None:
    real = service.balance

    async def slow_balance(account_id: str) -> dict[str, Any]:
        await asyncio.sleep(0.01)  # lets the other move run between the check and the transfer
        return await real(account_id)

    monkeypatch.setattr(service, "balance", slow_balance)
    results = await asyncio.gather(
        call("move_to_pot", pot_id="pot_weekly", amount_pence=16000),
        call("move_to_pot", pot_id="pot_bills", amount_pence=16000),
    )
    assert sum("ERROR" in str(result) for result in results) == 1
    assert len(monzo.moves()) == 1


async def test_a_deposit_must_leave_the_minimum_in_the_main_account(call, monzo) -> None:
    monzo.balances[ACCOUNT] = 15000
    refused = await call("move_to_pot", pot_id="pot_weekly", amount_pence=10001)
    assert refused.startswith("ERROR")
    assert "less than £50.00" in refused
    assert "at most £100.00" in refused
    assert monzo.moves() == []
    assert [entry["event"] for entry in _audit()] == ["refused"]
    exact = await call("move_to_pot", pot_id="pot_weekly", amount_pence=10000)
    assert exact["current_account_balance"]["after"]["pence"] == 5000


async def test_nothing_goes_into_a_pot_once_below_the_minimum(call, monzo) -> None:
    monzo.balances[ACCOUNT] = 4999
    assert "at most £0.00" in await call("move_to_pot", pot_id="pot_bills", amount_pence=1)
    assert monzo.moves() == []


async def test_money_can_come_back_from_a_pot_below_the_minimum(call, monzo) -> None:
    monzo.balances[ACCOUNT] = 10
    result = await call("move_from_pot", pot_id="pot_weekly", amount_pence=100)
    assert result["current_account_balance"]["after"]["pence"] == 110


async def test_repeating_a_deposit_cannot_go_below_the_minimum(call, monzo) -> None:
    """Monzo doesn't say how long it remembers a repeat, so one could move money again."""
    monzo.balances[ACCOUNT] = 25000
    monzo.lose_replies = 1
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    repeat = await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    assert "less than £50.00" in repeat
    assert "may already have gone through" in repeat
    assert len(monzo.moves()) == 1


async def test_a_withdrawal_cannot_empty_a_pot_below_zero(call, monzo) -> None:
    monzo.pots[0]["balance"] = 50
    assert "£0.50" in await call("move_from_pot", pot_id="pot_weekly", amount_pence=51)
    assert monzo.moves() == []


async def test_without_move_rules_nothing_moves(call, monzo) -> None:
    cfg.CONFIG_PATH.write_text(CONFIG)
    assert "switched off" in await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)
    assert monzo.moves() == []


async def test_rule_changes_apply_without_a_restart(call) -> None:
    cfg.CONFIG_PATH.write_text(CONFIG + RULES.replace("pot_weekly, ", ""))
    assert "ERROR" in await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)


# === WHEN MONZO DOESN'T GIVE A CLEAR ANSWER ===


async def test_retrying_after_a_lost_reply_moves_the_money_once(call, monzo, clock) -> None:
    monzo.lose_replies = 1
    first = await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    assert first.startswith("ERROR")
    assert "may or may not" in first
    clock.advance(minutes=3)
    second = await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    assert "12:00" in second["note"]
    assert second["left_today"]["pence"] == 10000  # counted once
    assert len(monzo.moves()) == 2
    assert len(monzo.moved) == 1
    assert _pot(monzo, "pot_weekly") == 45000


async def test_after_a_retry_succeeds_the_next_move_is_a_new_one(call, monzo) -> None:
    monzo.lose_replies = 1
    for _ in range(3):
        await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert len(monzo.moved) == 2
    assert _pot(monzo, "pot_weekly") == 25200


async def test_a_different_move_does_not_reuse_the_unclear_one(call, monzo) -> None:
    monzo.lose_replies = 1
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    await call("move_from_pot", pot_id="pot_weekly", amount_pence=100)
    await call("move_to_pot", pot_id="pot_bills", amount_pence=100)
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=101)
    assert len(monzo.moved) == 4


async def test_an_unclear_move_counts_towards_the_daily_limit(call, monzo) -> None:
    monzo.lose_replies = 1
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    assert "ERROR" in await call("move_to_pot", pot_id="pot_bills", amount_pence=10001)


async def test_an_old_unclear_move_is_not_mistaken_for_a_new_one(call, monzo, clock) -> None:
    """Next week's identical transfer must move money, not repeat last week's."""
    monzo.lose_replies = 1
    await call("move_from_pot", pot_id="pot_weekly", amount_pence=9000)
    clock.advance(days=7)
    await call("move_from_pot", pot_id="pot_weekly", amount_pence=9000)
    assert len(monzo.moved) == 2


async def test_the_retry_window_runs_from_the_last_try(call, monzo, clock) -> None:
    """Reusing the ID is the safe choice while the owner is still trying to settle a move."""
    monzo.lose_replies = 2
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    clock.advance(hours=23)
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    clock.advance(hours=7)
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert len(monzo.moves()) == 3
    assert len(monzo.moved) == 1


async def test_an_unclear_answer_says_to_check_before_repeating(call, monzo) -> None:
    monzo.lose_replies = 1
    unclear = await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert "Check the balances first" in unclear


async def test_a_server_error_is_treated_as_unclear(call, monzo) -> None:
    monzo.fail_moves = [httpx.Response(502, text="LEAKY BODY")]
    first = await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert "may or may not" in first
    assert "LEAKY" not in first
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert len({sent["dedupe_id"] for sent in monzo.moves()}) == 1


async def test_an_unreadable_success_is_treated_as_unclear(call, monzo) -> None:
    monzo.fail_moves = [httpx.Response(200, text="not json")]
    assert "may or may not" in await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)


async def test_a_crash_before_the_result_is_treated_as_unclear(
    call, service, monzo, monkeypatch
) -> None:
    monzo.fail_moves = [RuntimeError("process died")]
    with pytest.raises(RuntimeError):
        await adapter.MOVER.move("pot_weekly", 100, into_pot=True)
    monkeypatch.setattr(adapter, "MOVER", moves.PotMover(service))
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert len({sent["dedupe_id"] for sent in monzo.moves()}) == 1


async def test_a_clear_refusal_is_final_and_uses_no_allowance(call, monzo) -> None:
    monzo.fail_moves = [httpx.Response(400, json={"code": "bad_request", "message": "LEAKY"})]
    refused = await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    assert "did not move" in refused
    assert "LEAKY" not in refused
    again = await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    assert again["left_today"]["pence"] == 10000
    assert len({sent["dedupe_id"] for sent in monzo.moves()}) == 2
    assert [entry["event"] for entry in _audit()] == ["attempt", "failed", "attempt", "done"]


async def test_an_expired_token_is_refreshed_and_the_same_move_resent(call, monzo) -> None:
    monzo.fail_moves = [httpx.Response(401, json={})]
    assert "ERROR" not in await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert len(monzo.moves()) == 2
    assert len(monzo.moved) == 1


async def test_a_failed_balance_check_afterwards_is_not_a_failed_move(
    call, service, monkeypatch
) -> None:
    real, checks = service.balance, []

    async def second_check_fails(account_id: str) -> dict[str, Any]:
        checks.append(account_id)
        if len(checks) > 1:
            raise cfg.MonzoError("Could not reach Monzo. Please try again")
        return await real(account_id)

    monkeypatch.setattr(service, "balance", second_check_fails)
    result = await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert result["moved"]["pence"] == 100
    assert result["current_account_balance"]["after"] == "not available"
    assert _audit()[-1]["event"] == "done"


async def test_refusing_a_repeat_does_not_mean_the_first_attempt_failed(call, monzo) -> None:
    monzo.lose_replies = 1
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    monzo.fail_moves = [httpx.Response(400, json={})]
    repeat = await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    assert "may or may not" in repeat
    assert "ERROR" in await call("move_to_pot", pot_id="pot_bills", amount_pence=10001)
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=20000)
    assert len(monzo.moved) == 1


async def test_a_repeat_is_allowed_when_the_first_attempt_took_the_money(call, monzo) -> None:
    monzo.pots[0]["balance"] = 20000
    monzo.lose_replies = 1
    await call("move_from_pot", pot_id="pot_weekly", amount_pence=20000)
    assert _pot(monzo, "pot_weekly") == 0
    settled = await call("move_from_pot", pot_id="pot_weekly", amount_pence=20000)
    assert "settled" in settled["note"]
    assert _pot(monzo, "pot_weekly") == 0


@pytest.mark.parametrize("body", [{}, {"balance": None}, {"balance": "SENTINEL"}])
async def test_a_success_without_a_usable_balance_is_still_a_success(call, monzo, body) -> None:
    monzo.fail_moves = [httpx.Response(200, json=body)]
    result = await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert result["pot_balance"]["after"] == "not available"
    assert _audit()[-1]["event"] == "done"


async def test_a_move_that_worked_is_reported_even_if_its_outcome_cannot_be_logged(
    call, monzo, monkeypatch
) -> None:
    real, writes = moves._write_log, []

    def disk_fills_up(entry: moves.AuditEntry) -> None:
        writes.append(entry.event)
        if len(writes) == 2:
            raise cfg.MonzoError("The audit log can't be written, so nothing was moved")
        real(entry)

    monkeypatch.setattr(moves, "_write_log", disk_fills_up)
    result = await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert result["moved"]["pence"] == 100
    assert "could not be written" in result["note"]


# === AUDIT LOG ===


async def test_the_audit_log_records_a_move_before_and_after(call, monzo, clock) -> None:
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=1500)
    attempt, done = _audit()
    common = {
        "dedupe_id": monzo.moves()[0]["dedupe_id"],
        "direction": "to_pot",
        "pot_id": "pot_weekly",
        "pot_name": "Weekly",
        "amount_pence": 1500,
    }
    assert attempt == {"time": iso(clock.now), "event": "attempt", **common}
    assert done == {"time": iso(clock.now), "event": "done", **common, "pot_balance_pence": 26500}


async def test_the_attempt_is_on_disk_before_monzo_is_asked(call, monzo, monkeypatch) -> None:
    seen: list[list[str]] = []
    real = monzo._move

    def spy(path: str, form: dict[str, Any]) -> httpx.Response:
        seen.append([entry["event"] for entry in _audit()])
        return real(path, form)

    monkeypatch.setattr(monzo, "_move", spy)
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)
    assert seen == [["attempt"]]


async def test_no_audit_log_no_move(call, monzo) -> None:
    (cfg.DATA_DIR / "audit.jsonl").mkdir()
    result = await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)
    assert "audit log" in result
    assert monzo.moves() == []


async def test_a_damaged_audit_log_stops_moves(call, monzo) -> None:
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)
    with (cfg.DATA_DIR / "audit.jsonl").open("a") as log:
        log.write('{"event": "att\n')
    result = await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)
    assert "line 3" in result
    assert len(monzo.moves()) == 1


async def test_a_refusal_without_an_amount_does_not_block_later_moves(call, monzo) -> None:
    await call("move_to_pot", pot_id="pot_weekly", amount_pence="100")
    result = await call("move_to_pot", pot_id="pot_weekly", amount_pence=100)
    assert result["moved"]["pence"] == 100


async def test_the_audit_log_is_private_and_only_ever_grows(call) -> None:
    await call("move_to_pot", pot_id="pot_weekly", amount_pence=1)
    path = cfg.DATA_DIR / "audit.jsonl"
    before = path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
    await call("move_from_pot", pot_id="pot_bills", amount_pence=1)
    assert path.read_bytes().startswith(before)
    assert len(path.read_bytes()) > len(before)


async def test_no_tokens_in_the_audit_log_or_the_logs(call, monzo, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    monzo.lose_replies = 1
    results = [await call("move_to_pot", pot_id="pot_weekly", amount_pence=1) for _ in range(2)]
    for text in (caplog.text, str(results), (cfg.DATA_DIR / "audit.jsonl").read_text()):
        assert "SENTINEL" not in text


# === THE ENDPOINT ITSELF ===


async def test_the_session_cannot_be_pointed_at_another_endpoint() -> None:
    for pot_id in ("../accounts", "pot_x/../../y", "pot_x?a=b", ""):
        with pytest.raises(ValueError, match="pot_id"):
            PotMove(
                pot_id=pot_id, account_id=ACCOUNT, amount_pence=1, dedupe_id="d" * 32, into_pot=True
            )
    with pytest.raises(cfg.MonzoError, match="not an allowed"):
        await MonzoSession().get("/pots/pot_x/deposit")
