"""Monzo history download, incremental sync and the local SQLite database."""

from __future__ import annotations

import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from monzo_fakes import ACCOUNT, Clock, FakeMonzo, iso, tx

from connectors.monzo import config as cfg
from connectors.monzo import store as st
from connectors.monzo.auth import HistoryLockedError

NOW = datetime(2026, 12, 19, 12, 0, 0, 123456, tzinfo=UTC)  # microseconds, as in real life
OPENED = "2024-01-10T09:00:00.000Z"
DAY = timedelta(days=1)


class Api:
    """The session's ``get``, wired straight to the fake Monzo (auth has its own tests)."""

    def __init__(self, monzo: FakeMonzo) -> None:
        self.monzo = monzo
        self.fail_after: int | None = None

    async def get(self, path: str, params: dict | None = None) -> dict:
        if self.fail_after is not None:
            if self.fail_after == 0:
                raise cfg.MonzoError("Could not reach Monzo. Please try again")
            self.fail_after -= 1
        params = params or {}
        self.monzo.requests.append(("GET", path, params))
        reply = self.monzo._data(httpx.Request("GET", f"https://api.monzo.com{path}"), params)
        if reply.status_code == 403:
            raise HistoryLockedError
        assert reply.status_code == 200, reply.text
        return reply.json()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock(NOW)
    monkeypatch.setattr(cfg, "utcnow", fake)
    return fake


@pytest.fixture
def monzo(clock: Clock) -> FakeMonzo:
    fake = FakeMonzo(clock)
    # One payment every 3 days since the account opened: ~360 rows, ~3 years.
    moment, n = datetime(2024, 1, 11, 9, 0, tzinfo=UTC), 0
    while moment < NOW:
        fake.transactions[ACCOUNT].append(tx(f"tx_{n:05d}", iso(moment), -100 - n))
        moment, n = moment + 3 * DAY, n + 1
    return fake


@pytest.fixture
def api(monzo: FakeMonzo) -> Api:
    return Api(monzo)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> st.MonzoStore:
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path / "monzo")
    return st.MonzoStore()


def _ids(db: st.MonzoStore) -> set[str]:
    return {row["id"] for row in db.query("SELECT id FROM tx")}


def _all_ids(monzo: FakeMonzo) -> set[str]:
    return {t["id"] for t in monzo.transactions[ACCOUNT]}


async def _sync(api: Api, db: st.MonzoStore, *, full: bool) -> None:
    await st.HistorySync(api, db).sync(ACCOUNT, OPENED, full=full)


# === FULL DOWNLOAD ===


async def test_full_download_gets_every_transaction_since_the_account_opened(
    api, db, monzo
) -> None:
    await _sync(api, db, full=True)
    assert len(_ids(db)) > 300
    assert _ids(db) == _all_ids(monzo)
    assert db.gap_from(ACCOUNT) is None


async def test_oldest_history_is_fetched_first(api, db, monzo) -> None:
    api.fail_after = 1
    with pytest.raises(cfg.MonzoError):
        await _sync(api, db, full=True)
    oldest = sorted(_all_ids(monzo))[: len(_ids(db))]
    assert _ids(db) == set(oldest)
    assert oldest


async def test_an_interrupted_download_resumes_where_it_stopped(api, db, monzo) -> None:
    api.fail_after = 2
    with pytest.raises(cfg.MonzoError):
        await _sync(api, db, full=True)
    stopped_at = db.gap_from(ACCOUNT)
    assert stopped_at is not None
    assert stopped_at > OPENED
    monzo.requests.clear()
    api.fail_after = None
    await _sync(api, db, full=True)
    assert monzo.requests[0][2]["since"] == stopped_at
    assert _ids(db) == _all_ids(monzo)
    assert db.gap_from(ACCOUNT) is None


async def test_when_the_five_minute_window_closes_recent_history_still_arrives(
    api, db, monzo, clock
) -> None:
    clock.advance(minutes=6)
    await _sync(api, db, full=True)
    recent = {t["id"] for t in monzo.transactions[ACCOUNT] if t["created"] > iso(NOW - 88 * DAY)}
    assert recent <= _ids(db)
    assert db.gap_from(ACCOUNT) == OPENED  # and the missing part is remembered


async def test_logging_in_again_fills_the_gap(api, db, monzo, clock) -> None:
    clock.advance(minutes=6)
    await _sync(api, db, full=True)
    monzo.logged_in_at = clock.now
    await _sync(api, db, full=True)
    assert _ids(db) == _all_ids(monzo)
    assert db.gap_from(ACCOUNT) is None


async def test_many_transactions_in_one_window_are_all_paged(api, db, monzo) -> None:
    start = NOW - 10 * DAY
    monzo.transactions[ACCOUNT] = [
        tx(f"tx_{n:05d}", iso(start + timedelta(minutes=n)), -1) for n in range(250)
    ]
    await _sync(api, db, full=True)
    assert len(_ids(db)) == 250


async def test_a_full_page_sharing_one_timestamp_does_not_loop_forever(api, db, monzo) -> None:
    monzo.transactions[ACCOUNT] = [tx(f"tx_{n:05d}", iso(NOW - DAY), -1) for n in range(100)]
    await _sync(api, db, full=True)
    assert len(_ids(db)) == 100


@pytest.mark.parametrize("full", [True, False])
async def test_a_sync_ends_when_the_clock_has_microseconds(api, db, full) -> None:
    """Real clocks do; stored times only have milliseconds, so "now" was never reached."""
    api.fail_after = 20  # plenty for a real sync; an endless one hits it
    await st.HistorySync(api, db).sync(ACCOUNT, OPENED, full=full)
    assert db.synced_to(ACCOUNT) is not None


async def test_an_ordinary_sync_closes_a_recent_gap(api, db, monzo, clock) -> None:
    """After a download that failed at the very end, nobody should have to log in again."""
    db.save(ACCOUNT, monzo.transactions[ACCOUNT])
    db.set_gap(ACCOUNT, iso(clock.now))
    clock.advance(days=2)
    monzo.transactions[ACCOUNT].append(tx("tx_new", iso(clock.now - DAY), -100))
    await st.HistorySync(api, db).sync(ACCOUNT, OPENED, full=False)
    assert "tx_new" in _ids(db)
    assert db.gap_from(ACCOUNT) is None


async def test_newest_first_pages_stop_the_download_instead_of_losing_history(
    api, db, monkeypatch
) -> None:
    async def newest_first(path: str, params: dict | None = None) -> dict:
        return {
            "transactions": [tx("tx_b", iso(NOW - DAY), -1), tx("tx_a", iso(NOW - 2 * DAY), -1)]
        }

    monkeypatch.setattr(api, "get", newest_first)
    with pytest.raises(cfg.MonzoError, match="unexpected order"):
        await _sync(api, db, full=True)
    assert _ids(db) == set()


# === INCREMENTAL SYNC ===


async def test_incremental_sync_adds_new_and_updates_recent_transactions(
    api, db, monzo, clock
) -> None:
    await _sync(api, db, full=True)
    clock.advance(hours=2)
    monzo.transactions[ACCOUNT].append(tx("tx_new", iso(NOW + timedelta(hours=1)), -999))
    changed = monzo.transactions[ACCOUNT][-5]
    changed.update(category="groceries", amount=-4321)
    await _sync(api, db, full=False)
    assert "tx_new" in _ids(db)
    row = db.query("SELECT amount, category FROM tx WHERE id = ?", (changed["id"],))[0]
    assert (row["amount"], row["category"]) == (-4321, "groceries")


async def test_incremental_sync_only_asks_for_the_last_30_days(api, db, monzo, clock) -> None:
    await _sync(api, db, full=True)
    monzo.requests.clear()
    clock.advance(hours=1)
    await _sync(api, db, full=False)
    assert monzo.requests[0][2]["since"] == iso(NOW - 30 * DAY)


async def test_a_long_break_is_reported_as_a_gap(api, db, monzo, clock) -> None:
    await _sync(api, db, full=True)
    clock.advance(days=120)
    await _sync(api, db, full=False)
    assert db.gap_from(ACCOUNT) == iso(NOW)


async def test_needs_sync_is_false_for_a_minute_after_syncing(api, db, clock) -> None:
    assert db.needs_sync(ACCOUNT)
    await _sync(api, db, full=True)
    assert not db.needs_sync(ACCOUNT)
    clock.advance(seconds=61)
    assert db.needs_sync(ACCOUNT)


# === DATABASE ===


async def test_files_are_private_to_the_broker_user(api, db) -> None:
    await _sync(api, db, full=True)
    path = cfg.DATA_DIR / "monzo.db"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(cfg.DATA_DIR.stat().st_mode) == 0o700


def test_the_monzo_user_is_remembered_across_restarts(db) -> None:
    assert db.owner() is None
    db.set_owner("user_owner")
    assert st.MonzoStore().owner() == "user_owner"


def test_view_marks_pot_transfers_declines_and_merchants(db) -> None:
    db.save(
        ACCOUNT,
        [
            tx("tx_pot", iso(NOW), -5000, pot="pot_bills"),
            tx("tx_old_pot", iso(NOW), -5000, description="pot_legacy"),
            tx("tx_declined", iso(NOW), -700, decline_reason="INSUFFICIENT_FUNDS"),
            tx("tx_empty_reason", iso(NOW), -700, decline_reason=""),
            tx("tx_shop", iso(NOW), -800, merchant_name="Corner Shop"),
            tx("tx_unexpanded", iso(NOW), -800, merchant="merch_id_only"),
        ],
    )
    rows = {r["id"]: dict(r) for r in db.query("SELECT * FROM tx")}
    assert rows["tx_pot"]["pot_id"] == "pot_bills"
    assert rows["tx_old_pot"]["pot_id"] == "pot_legacy"
    assert [i for i, r in rows.items() if r["is_pot"]] == ["tx_pot", "tx_old_pot"]
    assert [i for i, r in rows.items() if r["declined"]] == ["tx_declined"]
    assert rows["tx_shop"]["merchant"] == "Corner Shop"
    assert rows["tx_unexpanded"]["merchant"] is None
