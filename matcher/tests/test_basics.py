"""Money and working days."""

from datetime import date
from decimal import Decimal

import pytest

from app.money import from_paisa, to_decimal, to_paisa
from app.workdays import add_working_days, within_working_days


# ------------------------------------------------------------ money
def test_money_round_trip_is_exact():
    for s in ["0.01", "333333.33", "410000.01", "9999999.99", "48764084.07"]:
        assert from_paisa(to_paisa(s)) == Decimal(s)


def test_money_refuses_floats():
    with pytest.raises(TypeError):
        to_paisa(0.1)


def test_money_refuses_sub_paisa_amounts():
    with pytest.raises(ValueError, match="sub-paisa"):
        to_decimal("410000.005")


# ------------------------------------------------------------ working days
def test_three_working_days_from_friday_is_wednesday():
    assert add_working_days(date(2026, 12, 11), 3) == date(2026, 12, 16)


def test_window_from_a_sunday_starts_counting_on_monday():
    assert add_working_days(date(2026, 12, 20), 3) == date(2026, 12, 23)


def test_holiday_is_skipped():
    assert add_working_days(date(2026, 12, 22), 3) == date(2026, 12, 28)   # 25 Dec skipped


def test_value_date_before_base_is_outside_window():
    assert not within_working_days(date(2026, 12, 9), date(2026, 12, 10), 3)


def test_log_file_is_written_to_log_dir(tmp_path, monkeypatch):
    import logging

    from app import main
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        path = main.log_to_file()
        assert main.log_to_file() == path and len(root.handlers) == len(before) + 1   # added once
        logging.getLogger("matcher.test").warning("hello log file")
        for h in root.handlers:
            h.flush()
        assert path == tmp_path / "matcher.log" and "hello log file" in path.read_text(encoding="utf-8")
    finally:
        for h in root.handlers[len(before):]:
            root.removeHandler(h)
            h.close()
