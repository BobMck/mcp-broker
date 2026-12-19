"""
Spending and budget calculations over the local history.

"Spending" is money that left the account, less refunds from shops. It leaves out pot
transfers, declined payments, other money in, and anything Monzo itself marks as not
spending (that total is reported separately, so nothing disappears silently).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from connectors.monzo.config import LONDON, BudgetLine, SalaryRule
from connectors.monzo.store import MonzoStore, format_time, parse_time

_PAYEE = "COALESCE(merchant, NULLIF(counterparty, ''), description)"
_TEXT = "lower(COALESCE(merchant, '') || ' ' || COALESCE(counterparty, '') || ' ' || description)"
_PERIOD = "account_id = ? AND created >= ? AND created < ?"
_REAL = "NOT declined AND NOT is_pot"
_SPENDING = f"{_REAL} AND in_spending AND (amount < 0 OR merchant IS NOT NULL)"
_MAX_MERCHANTS = 100

Period = tuple[str, str, str]  # account ID, start, end (UTC text, end exclusive)


def money(pence: int) -> dict[str, Any]:
    sign = "-" if pence < 0 else ""
    return {"pence": pence, "text": f"{sign}£{abs(pence) / 100:,.2f}"}


def midnight(day: date) -> str:
    """The start of a UK calendar day, as stored text."""
    return format_time(datetime.combine(day, time.min, tzinfo=LONDON))


def uk_time(created: str) -> datetime:
    return parse_time(created).astimezone(LONDON)


# === TRANSACTIONS ===


def transactions(store: MonzoStore, account_id: str, filters: dict[str, Any]) -> dict[str, Any]:
    """Newest first. ``filters`` holds validated values; missing keys don't filter."""
    conditions = {
        "start": "created >= ?",
        "end": "created < ?",
        "category": "category = ?",
        "merchant": f"instr({_TEXT}, lower(?)) > 0",
        "min_amount_pence": "abs(amount) >= ?",
        "max_amount_pence": "abs(amount) <= ?",
    }
    chosen = [key for key in conditions if filters.get(key) is not None]
    where = " AND ".join(["account_id = ?", *(conditions[key] for key in chosen)])
    params = (account_id, *(filters[key] for key in chosen))
    count = f"SELECT COUNT(*) AS n FROM tx WHERE {where}"  # noqa: S608 -- fixed fragments; values are bound
    rows = f"SELECT * FROM tx WHERE {where} ORDER BY created DESC LIMIT ?"  # noqa: S608 -- as above
    return {
        "matching": store.query(count, params)[0]["n"],
        "transactions": [
            {
                "id": row["id"],
                "time": uk_time(row["created"]).strftime("%Y-%m-%d %H:%M"),
                "amount": money(row["amount"]),
                "merchant": row["merchant"] or row["counterparty"],
                "description": row["description"],
                "category": row["category"],
                "notes": row["notes"],
                "settled": bool(row["settled"]),
                "declined": bool(row["declined"]),
                "pot_transfer": bool(row["is_pot"]),
            }
            for row in store.query(rows, (*params, filters["limit"]))
        ],
    }


# === SPENDING ===


def _totals(store: MonzoStore, group: str, period: Period) -> list[tuple[str, int, int]]:
    sql = (
        f"SELECT {group} AS label, -SUM(amount) AS spent, COUNT(*) AS n FROM tx "  # noqa: S608 -- fixed fragments; values are bound
        f"WHERE {_PERIOD} AND {_SPENDING} GROUP BY label ORDER BY spent DESC, label"
    )
    return [(row["label"], row["spent"], row["n"]) for row in store.query(sql, period)]


def _one(store: MonzoStore, condition: str, params: tuple[Any, ...]) -> int:
    sql = f"SELECT COALESCE(SUM(amount), 0) AS total FROM tx WHERE {condition}"  # noqa: S608 -- fixed fragments; values are bound
    return store.query(sql, params)[0]["total"]


def spending(store: MonzoStore, period: Period) -> dict[str, Any]:
    categories = _totals(store, "category", period)
    merchants = _totals(store, _PAYEE, period)
    hidden = _one(store, f"{_PERIOD} AND {_REAL} AND NOT in_spending AND amount < 0", period)
    result = {
        "total_spent": money(sum(spent for _, spent, _ in categories)),
        "by_category": [
            {"category": label, "spent": money(spent), "transactions": n}
            for label, spent, n in categories
        ],
        "by_merchant": [
            {"merchant": label, "spent": money(spent), "transactions": n}
            for label, spent, n in merchants[:_MAX_MERCHANTS]
        ],
        "left_out_by_monzo": money(-hidden),
    }
    rest = merchants[_MAX_MERCHANTS:]
    if rest:
        result["other_merchants"] = {
            "merchants": len(rest),
            "spent": money(sum(spent for _, spent, _ in rest)),
        }
    return result


# === BUDGET ===


def payday(store: MonzoStore, account_id: str, rule: SalaryRule) -> date | None:
    """UK date of the latest salary payment: the first day of the current budget month."""
    rows = store.query(
        f"SELECT created FROM tx WHERE account_id = ? AND {_REAL} AND amount >= ? "  # noqa: S608 -- fixed fragments; values are bound
        f"AND instr({_TEXT}, lower(?)) > 0 ORDER BY created DESC LIMIT 1",
        (account_id, rule.min_amount_pence, rule.description_contains),
    )
    return uk_time(rows[0]["created"]).date() if rows else None


class BudgetReport:
    """Budget lines against live pot balances and spending since payday."""

    def __init__(
        self, store: MonzoStore, account_id: str, month_start: date | None, now: datetime
    ) -> None:
        self._store = store
        self._account_id = account_id
        self._today = now.astimezone(LONDON).date()
        self._start = month_start
        self._end = format_time(now + timedelta(seconds=1))
        self._spent: dict[str, int] = {}
        if month_start is not None:
            rows = _totals(store, "category", self._since(month_start))
            self._spent = {label: spent for label, spent, _ in rows}

    def _since(self, day: date) -> Period:
        return (self._account_id, midnight(day), self._end)

    def _pot_moves(self, pot_id: str, day: date, *, into_pot: bool) -> int:
        """Pot transfers seen from the main account: negative went into the pot."""
        direction = "amount < 0" if into_pot else "amount > 0"
        condition = f"{_PERIOD} AND NOT declined AND pot_id = ? AND {direction}"
        return abs(_one(self._store, condition, (*self._since(day), pot_id)))

    def line(
        self, line: BudgetLine, pots: dict[str, dict[str, Any]], main_balance: int
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"name": line.name}
        if line.monthly_pence:
            result["budget"] = money(line.monthly_pence)
        if line.main_account:
            result["main_account_balance"] = money(main_balance)
        elif line.pot_id is None:
            result["note"] = "No pot_id set in monzo.yaml"
        elif line.pot_id not in pots:
            result["note"] = "pot_id does not match an open pot"
        else:
            result.update(self._pot(line, pots[line.pot_id]["balance"]))
        if line.categories and self._start is not None:
            spent = sum(self._spent.get(category, 0) for category in line.categories)
            result["spent"] = money(spent)
            result["left_to_spend"] = money(line.monthly_pence - spent)
        return result

    def _pot(self, line: BudgetLine, balance: int) -> dict[str, Any]:
        result: dict[str, Any] = {"pot_balance": money(balance)}
        if line.target_pence:
            result["target"] = money(line.target_pence)
            result["still_to_save"] = money(max(line.target_pence - balance, 0))
        if self._start is not None and line.pot_id is not None:
            result["paid_in"] = money(self._pot_moves(line.pot_id, self._start, into_pot=True))
            result["taken_out"] = money(self._pot_moves(line.pot_id, self._start, into_pot=False))
            if line.weekly_pence:
                result["weekly"] = self._weekly(line.pot_id, line.weekly_pence, self._start)
        return result

    def _weekly(self, pot_id: str, weekly: int, start: date) -> dict[str, Any]:
        monday = self._today - timedelta(days=self._today.weekday())
        first_monday = start + timedelta(days=-start.weekday() % 7)
        mondays = max((monday - first_monday).days // 7 + 1, 0)
        this_week = self._pot_moves(pot_id, monday, into_pot=False)
        return {
            "amount": money(weekly),
            "due_so_far": money(mondays * weekly),
            "moved_so_far": money(self._pot_moves(pot_id, start, into_pot=False)),
            "moved_since_monday": money(this_week),
            "this_week_done": this_week >= weekly,
        }

    def outside(self, lines: tuple[BudgetLine, ...]) -> list[dict[str, Any]]:
        """Spending in categories that no budget line covers."""
        covered = {category for line in lines for category in line.categories}
        return [
            {"category": category, "spent": money(spent)}
            for category, spent in self._spent.items()
            if category not in covered
        ]
