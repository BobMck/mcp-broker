"""
One Monzo login plus its local history: what the web pages and the tools both use.

After a login the full history download starts here, on the server, the moment access is
approved in the Monzo app. It must not wait for a tool call: Monzo closes the
full-history window five minutes after the login.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from asyncio import sleep
from datetime import timedelta
from typing import Any, Literal

from connectors.monzo import config
from connectors.monzo.auth import ForbiddenError, MonzoSession
from connectors.monzo.config import MonzoError
from connectors.monzo.store import HistorySync, MonzoStore

logger = logging.getLogger(__name__)

Stage = Literal["idle", "approval", "downloading", "ready", "failed"]

PERSONAL = "uk_retail"
_WITH_HISTORY = (PERSONAL, "uk_retail_joint")
_APPROVAL_POLL_SECONDS = 2
_APPROVAL_LIMIT = timedelta(minutes=10)


class MonzoService:
    def __init__(self) -> None:
        self.session = MonzoSession()
        self.store = MonzoStore()
        self.stage: Stage = "idle"
        self.problem = ""
        self.background: asyncio.Task[None] | None = None
        self._sync = HistorySync(self.session, self.store)
        self._sync_lock = asyncio.Lock()
        self._history_changed = False

    # --- login ---

    async def start_login(self, callback_url: str) -> str:
        return await self.session.begin_login(callback_url)

    async def complete_login(self, code: str, state: str, callback_url: str) -> None:
        """Finish the login, then wait for app approval and download in the background."""
        owner = self.store.owner()
        user = await self.session.finish_login(code, state, callback_url, expected_user=owner)
        if owner is None:
            self.store.set_owner(user)
        if self.background is not None:
            self.background.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.background
        self.stage, self.problem = "approval", ""
        self.background = asyncio.create_task(self._after_login())

    async def _after_login(self) -> None:
        try:
            accounts = await self._wait_for_approval()
            self.stage = "downloading"
            async with self._sync_lock:
                for account in accounts:
                    if account.get("type") in _WITH_HISTORY and not account.get("closed"):
                        await self._sync.sync(account["id"], account["created"], full=True)
            self.stage = "ready"
        except MonzoError as problem:
            logger.warning("[monzo] Work after login failed: %s", problem)
            self.stage, self.problem = "failed", str(problem)
        except Exception as error:  # noqa: BLE001 -- a background task has no caller to report to
            logger.error("[monzo] Work after login failed: %s", type(error).__name__)
            self.stage, self.problem = "failed", "Something unexpected went wrong"

    async def _wait_for_approval(self) -> list[dict[str, Any]]:
        deadline = config.utcnow() + _APPROVAL_LIMIT
        while config.utcnow() < deadline:
            try:
                return await self.accounts()
            except ForbiddenError:  # the exact code before approval is undocumented
                await sleep(_APPROVAL_POLL_SECONDS)
        raise MonzoError("You didn't approve access in the Monzo app in time. Please log in again")

    # --- data ---

    async def accounts(self) -> list[dict[str, Any]]:
        return _list(await self.session.get("/accounts"), "accounts")

    async def account(self, account_id: str | None) -> dict[str, Any]:
        """The requested account, or the owner's personal current account."""
        accounts = await self.accounts()
        if account_id is None:
            personal = [a for a in accounts if a.get("type") == PERSONAL and not a.get("closed")]
            if len(personal) == 1:
                return personal[0]
            account_id = config.load_config().current_account_id
            if account_id is None:
                raise MonzoError("Set current_account_id in monzo.yaml: which account is yours?")
        for account in accounts:
            if account["id"] == account_id:
                return account
        raise MonzoError("That is not one of your Monzo accounts")

    async def pots(self, account_id: str) -> list[dict[str, Any]]:
        """Open pots of one account."""
        body = await self.session.get("/pots", {"current_account_id": account_id})
        return [pot for pot in _list(body, "pots") if not pot.get("deleted")]

    async def balance(self, account_id: str) -> dict[str, Any]:
        return await self.session.get("/balance", {"account_id": account_id})

    def history_changed(self) -> None:
        """After a move: sync on the next read, however recent the last sync was."""
        self._history_changed = True

    async def refresh_history(self, account: dict[str, Any]) -> str | None:
        """Sync new transactions. Returns a warning when the history has a hole in it."""
        if self.stage == "approval":
            raise MonzoError("Monzo is waiting for you to approve access in the Monzo app")
        if self.stage == "downloading":
            raise MonzoError("Your history is still downloading. Try again in a minute")
        if account.get("type") not in _WITH_HISTORY:
            raise MonzoError("Monzo does not provide transactions for this type of account")
        account_id = account["id"]
        async with self._sync_lock:
            if self._history_changed or self.store.needs_sync(account_id):
                self._history_changed = False  # first, so a move during the sync sets it again
                await self._sync.sync(account_id, account["created"], full=False)
        gap = self.store.gap_from(account_id)
        if gap is None:
            return None
        return (
            f"Some transactions from {gap[:10]} onwards may be missing. "
            "Log in again at /monzo/login to download them."
        )


def _list(body: dict[str, Any], key: str) -> list[dict[str, Any]]:
    items = body.get(key)
    if not isinstance(items, list) or not all(isinstance(i, dict) and i.get("id") for i in items):
        raise MonzoError(f"Monzo's list of {key} was not in the expected format")
    return items
