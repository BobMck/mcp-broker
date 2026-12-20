"""
Monzo connector configuration, shared error type and clock.

The budget is personal data, so it lives in its own ``monzo.yaml`` mounted next to
``settings.yaml`` by the operator, never in this repository. It is read on every tool
call rather than at startup: a typo then breaks only the Monzo tools, not the broker.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

CONFIG_PATH = Path("./monzo.yaml")
DATA_DIR = Path("./data/monzo")

# Budget months, Mondays and daily totals all follow UK time, not the server's clock.
LONDON = ZoneInfo("Europe/London")


class MonzoError(ValueError):
    """A sanitized error: its message is safe for tool results, web pages and logs."""


class LoginNeededError(MonzoError):
    """There is no working Monzo login; only the owner signing in again fixes it."""


def utcnow() -> datetime:
    return datetime.now(UTC)


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SalaryRule(_Strict):
    """Which incoming payment starts a new budget month."""

    description_contains: str = Field(..., min_length=3)
    # Keeps smaller payments from the same employer (expenses) from starting a month.
    min_amount_pence: int = Field(..., gt=0)


class BudgetLine(_Strict):
    name: str = Field(..., min_length=1)
    monthly_pence: int = Field(default=0, ge=0)
    target_pence: int | None = Field(default=None, gt=0, description="Savings target")
    weekly_pence: int | None = Field(
        default=None, gt=0, description="Moved from this pot to the main account each Monday"
    )
    pot_id: str | None = None
    main_account: bool = Field(default=False, description="Held in the main account, not a pot")
    categories: tuple[str, ...] = Field(
        default=(), description="Monzo categories whose spending counts towards this line"
    )

    @model_validator(mode="after")
    def _one_home(self) -> BudgetLine:
        if self.main_account and self.pot_id:
            raise ValueError("a line is held in a pot or the main account, not both")
        return self


# Also keeps anything that isn't a pot ID out of request URLs.
PotId = Annotated[str, Field(pattern=r"^pot_[A-Za-z0-9_]+$")]


class MoveRules(_Strict):
    """What the money tools may do. Every field is required, so none can be forgotten."""

    max_transfer_pence: int = Field(..., gt=0)
    max_daily_pence: int = Field(..., gt=0, description="Both directions added up, UK day")
    min_main_balance_pence: int = Field(
        ..., ge=0, description="A move into a pot must leave at least this much behind"
    )
    allowed_pots: tuple[PotId, ...]
    never_withdraw: tuple[PotId, ...]

    @model_validator(mode="after")
    def _never_withdraw_is_spelled_right(self) -> MoveRules:
        # A mistyped ID would protect nothing and leave the real pot open to withdrawals.
        if not set(self.never_withdraw) <= set(self.allowed_pots):
            raise ValueError("never_withdraw has a pot that is not in allowed_pots")
        return self


# Two letters at least: shorter names would match far too much.
ShopName = Annotated[str, Field(min_length=2)]


class CoverRule(_Strict):
    """The payments one pot pays back."""

    pot_id: PotId
    merchants: tuple[ShopName, ...] = Field(default=(), description="Matched as whole words")
    merchant_codes: tuple[Annotated[str, Field(pattern=r"^\d{4}$")], ...] = Field(
        default=(), description="Card networks' shop types (MCC), e.g. petrol stations"
    )
    categories: tuple[str, ...] = Field(
        default=(), description="Monzo categories, used when no merchant rule matches"
    )


class CoverRules(_Strict):
    """Which pot pays the current account back for what. The first matching pot wins."""

    never: tuple[ShopName, ...] = Field(..., description="Payments no pot ever pays back")
    pots: tuple[CoverRule, ...]


class MonzoConfig(_Strict):
    salary: SalaryRule
    budget: tuple[BudgetLine, ...]
    moves: MoveRules | None = Field(default=None, description="Unset: no money can be moved")
    covers: CoverRules | None = Field(default=None, description="Unset: no payment is covered")
    current_account_id: str | None = Field(
        default=None, description="Only needed when there is more than one personal account"
    )

    @model_validator(mode="after")
    def _categories_count_once(self) -> MonzoConfig:
        used = Counter(category for line in self.budget for category in line.categories)
        if any(count > 1 for count in used.values()):
            raise ValueError("a category may count towards only one budget line")
        return self

    @model_validator(mode="after")
    def _covers_use_pots_that_allow_withdrawals(self) -> MonzoConfig:
        if self.covers is None:
            return self
        usable = set(self.moves.allowed_pots) - set(self.moves.never_withdraw) if self.moves else ()
        if not {rule.pot_id for rule in self.covers.pots} <= set(usable):
            raise ValueError("covers has a pot that moves does not allow withdrawals from")
        return self


def load_config() -> MonzoConfig:
    """Read and validate ``monzo.yaml``. Errors name fields, never values."""
    try:
        raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MonzoError("monzo.yaml is missing on the broker") from None
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise MonzoError("monzo.yaml could not be read (check its YAML syntax)") from None
    try:
        return MonzoConfig.model_validate(raw)
    except ValidationError as invalid:
        fields = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'file'}: {error['type']}"
            for error in invalid.errors()
        )
    raise MonzoError(f"monzo.yaml is invalid: {fields}")
