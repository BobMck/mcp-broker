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
