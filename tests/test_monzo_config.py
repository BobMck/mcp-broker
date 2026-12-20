"""Monzo budget config: strict parsing, and errors that never echo file contents."""

from __future__ import annotations

from pathlib import Path

import pytest

from connectors.monzo import config as cfg

VALID = """
salary:
  description_contains: ACME PAYROLL
  min_amount_pence: 120000
budget:
  - name: Bills
    monthly_pence: 60000
    pot_id: pot_bills
    categories: [bills]
  - name: Weekly spending
    monthly_pence: 40000
    weekly_pence: 9000
  - name: Float
    monthly_pence: 15000
    main_account: true
"""


@pytest.fixture
def write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "monzo.yaml"
    monkeypatch.setattr(cfg, "CONFIG_PATH", path)
    return path.write_text


def test_valid_config_loads(write) -> None:
    write(VALID)
    loaded = cfg.load_config()
    assert loaded.salary.description_contains == "ACME PAYROLL"
    assert [line.name for line in loaded.budget] == ["Bills", "Weekly spending", "Float"]
    assert loaded.budget[0].pot_id == "pot_bills"


def test_missing_file_is_a_clear_error(write) -> None:
    with pytest.raises(cfg.MonzoError, match=r"monzo\.yaml is missing"):
        cfg.load_config()


def test_unknown_key_names_the_field_but_not_its_value(write) -> None:
    write(VALID + "salery: SENTINEL-VALUE\n")
    with pytest.raises(cfg.MonzoError) as caught:
        cfg.load_config()
    assert "salery" in str(caught.value)
    assert "SENTINEL-VALUE" not in str(caught.value)


def test_broken_yaml_does_not_echo_the_file(write) -> None:
    write("salary: [SENTINEL-VALUE\n")
    with pytest.raises(cfg.MonzoError) as caught:
        cfg.load_config()
    assert "SENTINEL-VALUE" not in str(caught.value)


@pytest.mark.parametrize(
    "line",
    [
        "{name: Both, monthly_pence: 1, pot_id: pot_x, main_account: true}",
        "{name: Negative, monthly_pence: -1}",
        "{name: Float money, monthly_pence: 1.5}",
    ],
)
def test_invalid_budget_lines_are_refused(write, line: str) -> None:
    write(f"salary: {{description_contains: A, min_amount_pence: 1}}\nbudget: [{line}]\n")
    with pytest.raises(cfg.MonzoError):
        cfg.load_config()


def test_one_category_cannot_count_towards_two_lines(write) -> None:
    write(
        "salary: {description_contains: A, min_amount_pence: 1}\n"
        "budget:\n"
        "  - {name: One, monthly_pence: 1, categories: [bills]}\n"
        "  - {name: Two, monthly_pence: 1, categories: [bills]}\n"
    )
    with pytest.raises(cfg.MonzoError):
        cfg.load_config()


# === MOVE RULES ===

MOVES = """
moves:
  max_transfer_pence: 20000
  max_daily_pence: 30000
  min_main_balance_pence: 5000
  allowed_pots: [pot_bills, pot_holiday]
  never_withdraw: [pot_bills]
"""


def test_move_rules_load(write) -> None:
    write(VALID + MOVES)
    rules = cfg.load_config().moves
    assert rules is not None
    assert rules.max_transfer_pence == 20000
    assert rules.allowed_pots == ("pot_bills", "pot_holiday")


def test_without_move_rules_there_are_none(write) -> None:
    write(VALID)
    assert cfg.load_config().moves is None


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ("  never_withdraw: [pot_bills]\n", "", "moves.never_withdraw"),
        ("  max_daily_pence: 30000\n", "", "moves.max_daily_pence"),
        ("  min_main_balance_pence: 5000\n", "", "moves.min_main_balance_pence"),
        ("balance_pence: 5000", "balance_pence: -1", "moves.min_main_balance_pence"),
        ("max_transfer_pence: 20000", "max_transfer_pence: 0", "moves.max_transfer_pence"),
        ("max_transfer_pence: 20000", "max_transfer_pence: 200.5", "moves.max_transfer_pence"),
        ("pot_holiday]", "../accounts]", "moves.allowed_pots"),
        # A typo here would otherwise leave the real pot open to withdrawals.
        ("never_withdraw: [pot_bills]", "never_withdraw: [pot_bilsl]", "moves"),
    ],
)
def test_unsafe_move_rules_are_refused(write, old, new, field) -> None:
    assert old in MOVES
    write(VALID + MOVES.replace(old, new))
    with pytest.raises(cfg.MonzoError, match=field):
        cfg.load_config()


# === COVER RULES ===

COVERS = """
covers:
  never: [streamly]
  pots:
    - {pot_id: pot_holiday, merchants: [corner shop], merchant_codes: ["5541"], categories: [gifts]}
"""


def test_cover_rules_load(write) -> None:
    write(VALID + MOVES + COVERS)
    rules = cfg.load_config().covers
    assert rules is not None
    assert rules.never == ("streamly",)
    assert rules.pots[0].merchant_codes == ("5541",)


def test_without_cover_rules_there_are_none(write) -> None:
    write(VALID + MOVES)
    assert cfg.load_config().covers is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("pot_id: pot_holiday", "pot_id: pot_holidya"),  # not in allowed_pots
        ("pot_id: pot_holiday", "pot_id: pot_bills"),  # deposit-only, so it can't pay back
        ('["5541"]', '["fuel"]'),
        ('["5541"]', "[5541]"),  # unquoted: a code like 0742 would lose its zero
        ("merchants: [corner shop]", 'merchants: [""]'),
        ("never: [streamly]", "never: [s]"),  # one letter would match far too much
        ("  never: [streamly]\n", ""),
    ],
)
def test_unsafe_cover_rules_are_refused(write, old, new) -> None:
    assert old in COVERS
    write(VALID + MOVES + COVERS.replace(old, new))
    with pytest.raises(cfg.MonzoError, match="covers|file"):
        cfg.load_config()


def test_cover_rules_need_move_rules(write) -> None:
    write(VALID + COVERS)
    with pytest.raises(cfg.MonzoError):
        cfg.load_config()
