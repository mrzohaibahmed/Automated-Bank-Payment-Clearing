"""Money, working days, seed self-check and /health."""

from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app import db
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


# ------------------------------------------------------------ seed self-check
def test_seed_self_check_passes(tmp_path):
    stats = db.reset_database(tmp_path / "s.sqlite")
    assert stats["remitted_count"] == 50
    assert stats["remitted_total"] == Decimal("48764084.07")


def test_seed_self_check_failure_deletes_the_database(tmp_path, monkeypatch):
    monkeypatch.setitem(db.SEED_EXPECTED, "remitted_count", 49)
    path = tmp_path / "s.sqlite"
    with pytest.raises(db.SeedCheckError, match="remitted_count"):
        db.reset_database(path)
    assert not path.exists()


# ------------------------------------------------------------ /health
def test_health_reports_seed_totals(db_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(db_path))
    from app.main import app
    body = TestClient(app).get("/health").json()
    assert body == {"status": "ok", "database": "ok", "backend": "sqlite", "shadow_mode": False,
                    "remitted_count": 50, "remitted_total": "48764084.07"}


def test_health_without_database_is_503(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "missing.sqlite"))
    from app.main import app
    r = TestClient(app).get("/health")
    assert r.status_code == 503 and r.json()["database"] == "unreachable"
