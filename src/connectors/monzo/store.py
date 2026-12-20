"""
Local Monzo history: one SQLite file plus the code that keeps it in step with Monzo.

Each transaction is stored as Monzo sent it. The ``tx`` view picks fields out of that
JSON and is rebuilt on start-up, so a better reading of Monzo's undocumented fields
applies to history that can no longer be downloaded.

Monzo serves full history only for the first five minutes after a login, then the last
90 days. So the full download goes oldest first, and remembers how far it got
(``gap_from``) so that the next login can carry on from there.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from connectors.monzo import config
from connectors.monzo.auth import HistoryLockedError
from connectors.monzo.config import MonzoError

_PAGE = 100  # Monzo's documented maximum
_WINDOW = timedelta(days=350)  # ask for under a year at a time
_OVERLAP = timedelta(days=30)  # re-read for settlement and category changes
_RECENT = timedelta(days=89)  # always available, whatever the login age
_FRESH = timedelta(seconds=60)

# decline_reason is documented as "only present on declined transactions". The pot fields
# are undocumented: scheme, metadata.pot_id and a "pot_..." description have all been seen.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, created TEXT NOT NULL, raw TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions (account_id, created);
CREATE TABLE IF NOT EXISTS covers (
    transaction_id TEXT PRIMARY KEY, pot_id TEXT NOT NULL, dedupe_id TEXT NOT NULL,
    claimed TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0
);
DROP VIEW IF EXISTS tx;
CREATE VIEW tx AS
SELECT *, (pot_id IS NOT NULL OR scheme = 'uk_retail_pot') AS is_pot FROM (
    SELECT id, account_id, created,
        json_extract(raw, '$.amount') AS amount,
        COALESCE(json_extract(raw, '$.category'), 'general') AS category,
        COALESCE(json_extract(raw, '$.description'), '') AS description,
        COALESCE(json_extract(raw, '$.notes'), '') AS notes,
        COALESCE(json_extract(raw, '$.settled'), '') != '' AS settled,
        COALESCE(json_extract(raw, '$.decline_reason'), '') != '' AS declined,
        COALESCE(json_extract(raw, '$.scheme'), '') AS scheme,
        CASE json_type(raw, '$.merchant')
            WHEN 'object' THEN json_extract(raw, '$.merchant.name') END AS merchant,
        json_extract(raw, '$.counterparty.name') AS counterparty,
        COALESCE(json_extract(raw, '$.include_in_spending'), 1) AS in_spending,
        json_extract(raw, '$.metadata.mcc') AS merchant_code,
        COALESCE(json_extract(raw, '$.dedupe_id'), '') AS dedupe_id,
        COALESCE(
            json_extract(raw, '$.metadata.pot_id'),
            CASE WHEN json_extract(raw, '$.description') GLOB 'pot_*'
                THEN json_extract(raw, '$.description') END
        ) AS pot_id
    FROM transactions
);
"""


class MonzoStore:
    """Open-per-call SQLite, like the broker's other stores."""

    def __init__(self) -> None:
        self._ready = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        path = config.DATA_DIR / "monzo.db"
        if not self._ready:
            config.DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        try:
            if not self._ready:
                connection.executescript(_SCHEMA)
                self._ready = True
            with connection:
                yield connection
        finally:
            connection.close()

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._connect() as connection:
            return connection.execute(sql, params).fetchall()

    def save(self, account_id: str, transactions: list[dict[str, Any]]) -> None:
        rows = [(t["id"], account_id, t["created"], json.dumps(t)) for t in transactions]
        with self._connect() as connection:
            connection.executemany("INSERT OR REPLACE INTO transactions VALUES (?, ?, ?, ?)", rows)

    # --- payments covered from a pot ---

    def covers(self) -> dict[str, sqlite3.Row]:
        """Claimed payments by transaction ID. Not ``done``: Monzo's answer never arrived."""
        return {row["transaction_id"]: row for row in self.query("SELECT * FROM covers")}

    def claim_cover(self, transaction_id: str, pot_id: str, dedupe_id: str) -> None:
        """Before Monzo is asked, so that nothing can cover the payment a second time."""
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO covers VALUES (?, ?, ?, ?, 0)",
                (transaction_id, pot_id, dedupe_id, format_time(config.utcnow())),
            )

    def finish_cover(self, transaction_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE covers SET done = 1 WHERE transaction_id = ?", (transaction_id,)
            )

    def release_cover(self, transaction_id: str) -> None:
        """Only when Monzo said no, so the money certainly did not move."""
        with self._connect() as connection:
            connection.execute("DELETE FROM covers WHERE transaction_id = ?", (transaction_id,))

    # --- bookkeeping ---

    def _get(self, key: str) -> str | None:
        rows = self.query("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def _set(self, key: str, value: str) -> None:
        with self._connect() as connection:
            connection.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def owner(self) -> str | None:
        """The only Monzo user allowed to log in (set by the first login)."""
        return self._get("owner")

    def set_owner(self, user_id: str) -> None:
        self._set("owner", user_id)

    def gap_from(self, account_id: str) -> str | None:
        """Where the downloaded history stops being complete, or None when it has no gap."""
        return self._get(f"gap_from:{account_id}")

    def set_gap(self, account_id: str, moment: str) -> None:
        self._set(f"gap_from:{account_id}", moment)

    def clear_gap(self, account_id: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM meta WHERE key = ?", (f"gap_from:{account_id}",))

    def synced_to(self, account_id: str) -> datetime | None:
        value = self._get(f"synced_to:{account_id}")
        return parse_time(value) if value else None

    def set_synced(self, account_id: str, moment: datetime) -> None:
        self._set(f"synced_to:{account_id}", format_time(moment))

    def needs_sync(self, account_id: str) -> bool:
        synced = self.synced_to(account_id)
        return synced is None or config.utcnow() - synced > _FRESH


# === SYNC ===


class Api(Protocol):
    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]: ...


class HistorySync:
    """Copies transactions from Monzo into the store."""

    def __init__(self, api: Api, store: MonzoStore) -> None:
        self._api = api
        self._store = store

    async def sync(self, account_id: str, opened: str, *, full: bool) -> None:
        """Bring one account up to date.

        ``full`` (straight after a login) starts from the gap, or from the day the
        account opened. Otherwise, and when Monzo has already closed the full-history
        window, only the last 89 days at most are read and any older hole is recorded
        as a gap.
        """
        store, now = self._store, config.utcnow()
        synced = store.synced_to(account_id)
        overlap = format_time(synced - _OVERLAP) if synced else None
        if full:
            start = store.gap_from(account_id) or overlap or opened
            try:
                await self._download(
                    account_id, start, now, lambda at: store.set_gap(account_id, at)
                )
            except HistoryLockedError:
                pass
            else:
                store.clear_gap(account_id)
                store.set_synced(account_id, now)
                return
        floor = now - _RECENT
        if store.gap_from(account_id) is None and (synced is None or synced < floor):
            store.set_gap(account_id, format_time(synced) if synced else opened)
        start = max(overlap or "", format_time(floor))
        await self._download(account_id, start, now, lambda _: None)
        gap = store.gap_from(account_id)
        if gap is not None and parse_time(gap) >= parse_time(start):
            store.clear_gap(account_id)  # this sync covered it
        store.set_synced(account_id, now)

    async def _download(
        self, account_id: str, start: str, end: datetime, on_progress: Callable[[str], None]
    ) -> None:
        """Fetch [start, end) oldest first, saving every page before asking for the next."""
        window = start
        end = parse_time(format_time(end))  # drop microseconds, or ``window`` never reaches it
        while parse_time(window) < end:
            window_end = format_time(min(parse_time(window) + _WINDOW, end))
            since = window
            while page := await self._page(account_id, since, window_end):
                self._store.save(account_id, page)
                on_progress(page[-1]["created"])
                if len(page) < _PAGE or page[-1]["id"] == since:
                    break
                since = page[-1]["id"]
            window = window_end
            on_progress(window)

    async def _page(self, account_id: str, since: str, before: str) -> list[dict[str, Any]]:
        params = {
            "account_id": account_id,
            "since": since,
            "before": before,
            "limit": _PAGE,
            "expand[]": "merchant",
        }
        page = (await self._api.get("/transactions", params)).get("transactions")
        if not isinstance(page, list):
            raise MonzoError("Monzo's transaction list was not in the expected format")
        if page and page[0]["created"] > page[-1]["created"]:
            # Paging relies on oldest-first; carrying on would silently skip history.
            raise MonzoError("Monzo returned transactions in an unexpected order")
        return page


# === TIME ===


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def format_time(moment: datetime) -> str:
    """UTC with milliseconds, the format Monzo uses, so stored times sort as text."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
