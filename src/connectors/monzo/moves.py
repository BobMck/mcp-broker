"""
Moving money between the owner's current account and their own pots.

Every move is checked against ``moves`` in monzo.yaml and against live data from Monzo,
one move at a time. An append-only audit log (``data/monzo/audit.jsonl``) gets a line
before Monzo is asked and another with the outcome. The log is also the memory: today's
total and unfinished moves are read back from it, so a restart resets nothing.

Not twice: if Monzo's answer is lost, the attempt stays "unclear". Asking for the same move
again within 24 hours of the last try reuses its ``dedupe_id``. Monzo's docs say a repeated
ID is carried out once, but not for how long, so the owner is told to check balances first.

A cover is a withdrawal of one payment's exact amount, under the same rules. The payment is
claimed in the database before Monzo is asked, and only a clear refusal releases the claim.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import uuid
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from connectors.monzo import config, covers
from connectors.monzo.auth import PotMove, UnclearMoveError
from connectors.monzo.config import MonzoError, MoveRules
from connectors.monzo.reports import money, uk_time
from connectors.monzo.service import MonzoService
from connectors.monzo.store import format_time, parse_time

logger = logging.getLogger(__name__)

_RETRY_WINDOW = timedelta(hours=24)
_POT_ID_RE = re.compile(r"pot_[A-Za-z0-9_]{1,64}")
_TX_ID_RE = re.compile(r"tx_[A-Za-z0-9_]{1,64}")
_NOT_AVAILABLE = "not available"


# === AUDIT LOG ===


class AuditEntry(BaseModel):
    time: str
    event: Literal["refused", "attempt", "done", "failed", "unclear", "dry_run"]
    dedupe_id: str | None = None
    direction: Literal["to_pot", "from_pot"]
    pot_id: str
    pot_name: str | None = None
    amount_pence: int | None = None  # left out when a refusal came before it was known
    pot_balance_pence: int | None = None
    transaction_id: str | None = None  # only for a cover
    reason: str | None = None  # for a dry run: why the real thing would be refused

    model_config = ConfigDict(frozen=True, extra="forbid")


def _read_log() -> list[AuditEntry]:
    try:
        lines = (config.DATA_DIR / "audit.jsonl").read_bytes().split(b"\n")
    except FileNotFoundError:
        return []
    except OSError:
        raise MonzoError("The audit log can't be read, so nothing was moved") from None
    entries = []
    for number, line in enumerate(lines, 1):
        if not line:  # after the final newline
            continue
        try:
            entries.append(AuditEntry.model_validate_json(line))
        except ValidationError:
            raise MonzoError(
                f"The audit log is damaged at line {number}, so nothing was moved"
            ) from None
    return entries


def _write_log(entry: AuditEntry) -> None:
    line = (entry.model_dump_json(exclude_none=True) + "\n").encode()
    try:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        log = os.open(config.DATA_DIR / "audit.jsonl", flags, 0o600)
        try:
            complete = os.write(log, line) == len(line)
            os.fsync(log)
        finally:
            os.close(log)
    except OSError:
        complete = False
    if not complete:
        raise MonzoError("The audit log can't be written, so nothing was moved")


def _unfinished(entries: list[AuditEntry], wanted: dict[str, Any]) -> AuditEntry | None:
    """The first recent attempt at this same move whose outcome is still unknown."""
    settled = {entry.dedupe_id for entry in entries if entry.event in ("done", "failed")}
    oldest = config.utcnow() - _RETRY_WINDOW
    for entry in entries:
        same = all(getattr(entry, field) == value for field, value in wanted.items())
        open_attempt = entry.event == "attempt" and entry.dedupe_id not in settled
        if same and open_attempt and parse_time(entry.time) > oldest:
            return entry
    return None


def _moved_on(entries: list[AuditEntry], day: date, leave_out: str | None) -> int:
    """Pence moved on a UK day. Unclear attempts count; definite failures don't."""
    ignored = {entry.dedupe_id for entry in entries if entry.event == "failed"} | {leave_out}
    amounts = {
        entry.dedupe_id: entry.amount_pence or 0
        for entry in entries
        if entry.event == "attempt"
        and entry.dedupe_id not in ignored
        and uk_time(entry.time).date() == day
    }
    return sum(amounts.values())


# === MOVES ===


class _Plan(BaseModel):
    """A move that passed every check."""

    move: PotMove
    pot_name: str
    pot_before: int
    main_before: int
    left_today: int
    earlier: AuditEntry | None

    model_config = ConfigDict(frozen=True, extra="forbid")


def _apply_rules(wanted: dict[str, Any]) -> MoveRules:
    """Everything that can be refused from monzo.yaml alone."""
    rules = config.load_config().moves
    pot_id, amount = wanted["pot_id"], wanted["amount_pence"]
    if rules is None:
        raise MonzoError("Moving money is switched off: monzo.yaml has no moves section")
    if pot_id not in rules.allowed_pots:
        raise MonzoError("That pot is not in allowed_pots in monzo.yaml")
    if wanted["direction"] == "from_pot" and pot_id in rules.never_withdraw:
        raise MonzoError("That pot is deposit-only: it is in never_withdraw in monzo.yaml")
    if type(amount) is not int or amount < 1:  # bool is an int subclass
        raise MonzoError("amount_pence must be a whole number, 1 or more")
    if amount > rules.max_transfer_pence:
        raise MonzoError(f"The most per transfer is {_pounds(rules.max_transfer_pence)}")
    return rules


class PotMover:
    def __init__(self, service: MonzoService) -> None:
        self._service = service
        self._lock = asyncio.Lock()  # one at a time, or two moves could share an allowance

    async def move(self, pot_id: Any, amount_pence: Any, *, into_pot: bool) -> dict[str, Any]:
        """Check and make one move. Arguments come straight from the client."""
        wanted = {
            "direction": "to_pot" if into_pot else "from_pot",
            "pot_id": pot_id,
            "amount_pence": amount_pence,
            "transaction_id": None,  # so that it never repeats an unclear cover
        }
        async with self._lock:
            try:
                plan = await self._check(wanted)
            except MonzoError as refusal:
                _record_refusal("refused", wanted, refusal)
                raise
            details = {**wanted, "pot_name": plan.pot_name, "dedupe_id": plan.move.dedupe_id}
            _record("attempt", details)
            return await self._carry_out(plan, details)

    async def cover(self, transaction_id: Any, pot_id: Any, *, dry_run: Any) -> dict[str, Any]:
        """Pay the current account back for one payment. Arguments come from the client."""
        wanted = {
            "direction": "from_pot",
            "pot_id": pot_id,
            "amount_pence": None,
            "transaction_id": transaction_id,
        }
        async with self._lock:
            try:
                if type(dry_run) is not bool:
                    raise MonzoError("dry_run must be true or false")
                payment = await self._payment(transaction_id)
                wanted["amount_pence"] = -payment["amount"]
                plan = await self._check(wanted)
                claim = self._service.store.covers().get(transaction_id)
                if claim and plan.earlier is None:  # another pot, or more than 24 hours ago
                    raise MonzoError(
                        "An earlier try at covering that payment may have gone through. Check the "
                        "balances. Only the same cover, within 24 hours, can be repeated"
                    )
            except MonzoError as refusal:
                _record_refusal("dry_run" if dry_run is True else "refused", wanted, refusal)
                raise
            details = {**wanted, "pot_name": plan.pot_name}
            covered = {"covered": covers.describe(payment)}
            if dry_run:
                _record("dry_run", details)
                return {"dry_run": True, **covered, **_preview(plan)}
            details["dedupe_id"] = plan.move.dedupe_id
            _record("attempt", details)
            self._service.store.claim_cover(transaction_id, plan.move.pot_id, plan.move.dedupe_id)
            return {**covered, **await self._carry_out(plan, details)}

    async def _payment(self, transaction_id: Any) -> sqlite3.Row:
        if not isinstance(transaction_id, str) or not _TX_ID_RE.fullmatch(transaction_id):
            raise MonzoError("Invalid transaction_id (copy it from list_uncovered_transactions)")
        rules = covers.cover_rules()
        account = await self._service.account(None)
        self._service.history_changed()  # a move made in the app a moment ago must count
        await self._service.refresh_history(account)
        return covers.check_payment(self._service.store, account["id"], transaction_id, rules)

    async def _check(self, wanted: dict[str, Any]) -> _Plan:
        rules = _apply_rules(wanted)
        pot_id, amount = wanted["pot_id"], wanted["amount_pence"]
        into_pot = wanted["direction"] == "to_pot"
        entries = _read_log()
        earlier = _unfinished(entries, wanted)
        dedupe_id = earlier.dedupe_id if earlier and earlier.dedupe_id else uuid.uuid4().hex
        today = config.utcnow().astimezone(config.LONDON).date()
        left = rules.max_daily_pence - _moved_on(entries, today, dedupe_id)
        if amount > left:
            raise MonzoError(f"That is over the daily limit: {_pounds(max(left, 0))} left today")

        account_id = (await self._service.account(None))["id"]
        pots = {pot["id"]: pot for pot in await self._service.pots(account_id)}
        if pot_id not in pots:
            raise MonzoError("That pot is not one of the open pots on your current account")
        pot, main = pots[pot_id], (await self._service.balance(account_id))["balance"]
        if into_pot and main - amount < rules.min_main_balance_pence:
            raise MonzoError(_too_low(main, rules.min_main_balance_pence, repeat=bool(earlier)))
        # An earlier attempt may already have taken this money, so let Monzo decide.
        if not into_pot and amount > pot["balance"] and earlier is None:
            raise MonzoError(f"Not enough money: only {_pounds(pot['balance'])} is available")
        return _Plan(
            move=PotMove(
                pot_id=pot_id,
                account_id=account_id,
                amount_pence=amount,
                dedupe_id=dedupe_id,
                into_pot=into_pot,
            ),
            pot_name=str(pot.get("name", "")),
            pot_before=pot["balance"],
            main_before=main,
            left_today=left - amount,
            earlier=earlier,
        )

    async def _carry_out(self, plan: _Plan, details: dict[str, Any]) -> dict[str, Any]:
        notes = []
        started = uk_time(plan.earlier.time).strftime("%H:%M") if plan.earlier else None
        try:
            pot = await self._service.session.move(plan.move)
        except MonzoError as problem:
            # Refusing a repeat says nothing about whether the first attempt went through.
            if isinstance(problem, UnclearMoveError) or started:
                _record_outcome("unclear", {**details, "reason": str(problem)})
                raise MonzoError(
                    f"{problem}. The money may or may not have moved. Check the balances first. "
                    "If it hasn't moved, ask for exactly the same move again: within 24 hours "
                    "that repeats this one instead of starting a second"
                ) from None
            _record_outcome("failed", {**details, "reason": str(problem)})
            if details["transaction_id"]:
                self._service.store.release_cover(details["transaction_id"])
            raise MonzoError(f"{problem}. The money did not move") from None
        self._service.history_changed()
        balance = pot.get("balance")
        pot_after = balance if isinstance(balance, int) else None  # never fail a finished move
        if not _record_outcome("done", {**details, "pot_balance_pence": pot_after}):
            notes.append("The outcome could not be written to the audit log.")
        if details["transaction_id"]:
            self._finish_cover(details["transaction_id"])
        if started:
            notes.append(
                f"This settled an unclear attempt from {started}. Monzo treats both as one move, so "
                "the balances won't change again if the first attempt went through."
            )
        sides = ("Current account", plan.pot_name)
        source, target = sides if plan.move.into_pot else sides[::-1]
        result: dict[str, Any] = {
            "moved": money(plan.move.amount_pence),
            "from": source,
            "to": target,
            "current_account_balance": {
                "before": money(plan.main_before),
                "after": await self._main_balance(plan.move.account_id),
            },
            "pot_balance": {
                "before": money(plan.pot_before),
                "after": money(pot_after) if pot_after is not None else _NOT_AVAILABLE,
            },
            "left_today": money(plan.left_today),
        }
        return {**result, "note": " ".join(notes)} if notes else result

    def _finish_cover(self, transaction_id: str) -> None:
        """The claim already blocks a second cover, so a problem here must not look like one."""
        try:
            self._service.store.finish_cover(transaction_id)
        except sqlite3.Error:
            logger.error("[monzo] A finished cover could not be marked as done")

    async def _main_balance(self, account_id: str) -> Any:
        """For display only: the move is already done, so a problem here must not look like one."""
        try:
            return money((await self._service.balance(account_id))["balance"])
        except (MonzoError, KeyError):
            return _NOT_AVAILABLE


def _record(event: str, details: dict[str, Any]) -> None:
    entry = {"time": format_time(config.utcnow()), "event": event, **details}
    _write_log(AuditEntry.model_validate(entry))


def _record_refusal(event: str, wanted: dict[str, Any], refusal: MonzoError) -> None:
    """Log what was asked, without repeating text that isn't the ID or number it should be."""
    pot_id, amount, transaction_id = (
        wanted[field] for field in ("pot_id", "amount_pence", "transaction_id")
    )
    shown = {
        "pot_id": pot_id if _is_id(_POT_ID_RE, pot_id) else "(not a pot ID)",
        "amount_pence": amount if type(amount) is int else None,
        "transaction_id": transaction_id,
        "reason": str(refusal),
    }
    if transaction_id is not None and not _is_id(_TX_ID_RE, transaction_id):
        shown["transaction_id"] = "(not a transaction ID)"
    _record(event, {**wanted, **shown})


def _is_id(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _preview(plan: _Plan) -> dict[str, Any]:
    amount = plan.move.amount_pence
    return {
        "would_move": money(amount),
        "from": plan.pot_name,
        "to": "Current account",
        "pot_balance": {
            "now": money(plan.pot_before),
            "after": money(plan.pot_before - amount),
        },
        "current_account_balance": {
            "now": money(plan.main_before),
            "after": money(plan.main_before + amount),
        },
        "left_today_after": money(plan.left_today),
    }


def _record_outcome(event: str, details: dict[str, Any]) -> bool:
    """Without its outcome an attempt reads as unclear, which is safe: it can only repeat."""
    try:
        _record(event, details)
    except MonzoError:
        logger.error("[monzo] The outcome of a move could not be written to the audit log")
        return False
    return True


def _too_low(main: int, minimum: int, *, repeat: bool) -> str:
    """Applies to repeats too: Monzo might carry one out again."""
    text = (
        f"That would leave less than {_pounds(minimum)} in the main account: at most "
        f"{_pounds(max(main - minimum, 0))} can go into a pot now"
    )
    if repeat:
        text += (
            ". The earlier try at this move may already have gone through, so check the balances"
        )
    return text


def _pounds(pence: int) -> str:
    return money(pence)["text"]
