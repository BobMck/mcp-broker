"""
Which payments from the current account a pot should pay back, and from which pot.

The card always pays from the current account. A "cover" moves one payment's exact amount
back from a pot. This module only reads: it finds the payments, matches them to pots with
``covers`` in monzo.yaml, and spots those already paid back. The moving is in moves.py.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from connectors.monzo import config
from connectors.monzo.config import CoverRules, MonzoError
from connectors.monzo.reports import money, uk_time
from connectors.monzo.store import MonzoStore, format_time, parse_time

WINDOW = timedelta(days=7)
# Money moved out of a pot up to this long before a payment of the same amount was for it.
_AHEAD = timedelta(days=1)

# Card payments and Direct Debits. Bank transfers, Flex and Monzo's own charges have other
# schemes, so they can never be covered.
_PAYMENT = "scheme IN ('mastercard', 'bacs') AND amount < 0 AND NOT declined AND NOT is_pot"
# What can pay one back: a pot, Monzo Flex taking the purchase over, or a full card refund.
_MONEY_BACK = "amount > 0 AND NOT declined AND (is_pot OR scheme IN ('monzo_flex', 'mastercard'))"

_READY = "ready"
_NOT_SETTLED = "not settled yet, so the amount can still change"
_UNCLEAR = "an earlier try may have gone through: check the balances"


def cover_rules() -> CoverRules:
    rules = config.load_config().covers
    if rules is None:
        raise MonzoError("Covering payments is switched off: monzo.yaml has no covers section")
    return rules


# === MATCHING ===


def _plain(text: str) -> str:
    """Lower case, single spaces, and no apostrophes (Monzo mixes straight and curly ones)."""
    return " ".join(re.sub(r"['’]", "", text.lower()).split())


def _named(row: sqlite3.Row, names: tuple[str, ...]) -> str | None:
    """The first of ``names`` that appears in the payment as whole words."""
    fields = (row["merchant"], row["counterparty"], row["description"])
    text = " | ".join(_plain(field) for field in fields if field)
    for name in names:
        if re.search(rf"(?<![a-z0-9]){re.escape(_plain(name))}(?![a-z0-9])", text):
            return name
    return None


def _suggest(row: sqlite3.Row, rules: CoverRules) -> tuple[str, str] | None:
    """Pot ID and reason: every pot's merchant rules first, then Monzo's category."""
    for rule in rules.pots:
        if name := _named(row, rule.merchants):
            return rule.pot_id, f"name: {name}"
        if row["merchant_code"] in rule.merchant_codes:
            return rule.pot_id, f"shop type: {row['merchant_code']}"
    for rule in rules.pots:
        if row["category"] in rule.categories:
            return rule.pot_id, f"category: {row['category']}"
    return None


# === PAYMENTS ===


def _rows(store: MonzoStore, account_id: str, since: datetime, condition: str) -> list[sqlite3.Row]:
    sql = f"SELECT * FROM tx WHERE account_id = ? AND created > ? AND {condition} ORDER BY created"  # noqa: S608 -- condition is a constant above
    return store.query(sql, (account_id, format_time(since)))


class RecentPayments:
    """The last 7 days of one account, matched with the money that came back for them."""

    def __init__(self, store: MonzoStore, account_id: str) -> None:
        start = config.utcnow() - WINDOW
        self.payments = _rows(store, account_id, start, _PAYMENT)
        self._claims = store.covers()
        ours = {claim["dedupe_id"]: key for key, claim in self._claims.items()}
        self._arrived: set[str] = set()  # covers that Monzo's own history shows
        self._paid_back: dict[str, sqlite3.Row] = {}
        for back in _rows(store, account_id, start - _AHEAD, _MONEY_BACK):
            # Monzo's ID for a pot transfer ends with the dedupe_id it was asked with.
            cover = ours.get(back["dedupe_id"].rsplit(":", 1)[-1])
            if cover:
                self._arrived.add(cover)
            else:
                self._match(back)

    def _match(self, back: sqlite3.Row) -> None:
        """Money back pays for one payment of the same amount: the nearest in time."""
        moment = parse_time(back["created"])
        latest = moment + _AHEAD if back["is_pot"] else moment
        refund = not back["is_pot"] and back["scheme"] == "mastercard"
        nearest = min(
            (
                row
                for row in self.payments
                if row["amount"] == -back["amount"]
                and parse_time(row["created"]) <= latest
                and row["id"] not in self._paid_back
                and row["id"] not in self._claims
                and (not refund or row["merchant"] == back["merchant"])
            ),
            key=lambda row: abs(parse_time(row["created"]) - moment),
            default=None,
        )
        if nearest is not None:
            self._paid_back[nearest["id"]] = back

    def covered(self, transaction_id: str) -> bool:
        claim = self._claims.get(transaction_id)
        return claim is not None and (bool(claim["done"]) or transaction_id in self._arrived)

    def unclear(self, transaction_id: str) -> sqlite3.Row | None:
        """The claim of a cover whose outcome is still unknown."""
        return None if self.covered(transaction_id) else self._claims.get(transaction_id)

    def paid_back(self, transaction_id: str) -> sqlite3.Row | None:
        return self._paid_back.get(transaction_id)


def describe(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "time": uk_time(row["created"]).strftime("%Y-%m-%d %H:%M"),
        "amount": money(row["amount"]),
        "merchant": row["merchant"] or row["counterparty"],
        "description": row["description"],
        "category": row["category"],
    }


def uncovered(
    store: MonzoStore, account_id: str, rules: CoverRules, pots: list[dict[str, Any]]
) -> dict[str, Any]:
    recent = RecentPayments(store, account_id)
    names = {pot["id"]: pot.get("name") for pot in pots}
    result: dict[str, Any] = {"uncovered": [], "already_paid_back": [], "never_covered": []}
    for row in reversed(recent.payments):  # newest first
        payment = describe(row)
        back = recent.paid_back(row["id"])
        if recent.covered(row["id"]):
            continue
        if _named(row, rules.never):
            result["never_covered"].append(payment)
        elif back is not None:
            when = uk_time(back["created"]).strftime("%Y-%m-%d %H:%M")
            result["already_paid_back"].append({**payment, "paid_back": when})
        else:
            suggestion = _suggest(row, rules)
            if suggestion:
                pot_id, because = suggestion
                name = names.get(pot_id, "not an open pot")
                payment["suggested_pot"] = {"id": pot_id, "name": name, "because": because}
            else:
                payment["suggested_pot"] = "unmapped"
            waiting = _READY if row["settled"] else _NOT_SETTLED
            payment["status"] = _UNCLEAR if recent.unclear(row["id"]) else waiting
            result["uncovered"].append(payment)
    return result


def check_payment(
    store: MonzoStore, account_id: str, transaction_id: str, rules: CoverRules
) -> sqlite3.Row:
    """The payment, if it may be covered. What the pot and the limits allow is checked later."""
    found = store.query(
        f"SELECT *, ({_PAYMENT}) AS is_payment FROM tx WHERE account_id = ? AND id = ?",  # noqa: S608 -- _PAYMENT is a constant
        (account_id, transaction_id),
    )
    if not found:
        raise MonzoError("That transaction is not in your current account's history")
    [row] = found
    recent = RecentPayments(store, account_id)
    if recent.covered(transaction_id):
        raise MonzoError("That payment is already covered")
    if not row["is_payment"]:
        raise MonzoError("That is not a card or Direct Debit payment out of the current account")
    if never := _named(row, rules.never):
        raise MonzoError(f"Payments to '{never}' are never covered: see covers in monzo.yaml")
    if parse_time(row["created"]) <= config.utcnow() - WINDOW:
        raise MonzoError("That payment is more than 7 days old")
    if not row["settled"]:
        raise MonzoError("That payment has not settled yet, so its amount can still change")
    if recent.paid_back(transaction_id):
        raise MonzoError(
            "That payment looks already paid back: the same amount came back from a pot, Flex "
            "or a refund. If that was for something else, use move_from_pot"
        )
    return row
