from datetime import date
from decimal import Decimal

import pytest

from app import db
from app.models import BankTxn


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.sqlite"
    db.reset_database(path)
    return path


@pytest.fixture
def conn(db_path):
    c = db.connect(db_path)
    yield c
    c.close()


@pytest.fixture
def bank_secrets(monkeypatch):
    """A random secret per bank for this test only (never the real .env)."""
    import secrets as _s

    from app.config import BANK_SLUGS, secret_env_name
    values = {}
    for code in BANK_SLUGS.values():
        v = _s.token_hex(32)
        monkeypatch.setenv(secret_env_name(code), v)
        values[code] = v.encode()
    return values


@pytest.fixture
def client(db_path, bank_secrets, monkeypatch):
    """The FastAPI app, wired to this test's database."""
    from fastapi.testclient import TestClient

    from app.main import app
    monkeypatch.setenv("SQLITE_PATH", str(db_path))
    return TestClient(app)


_counter = 0


def txn(bank, account_no, account_type, amount, value_date, *, txn_id=None,
        txn_type="CREDIT", cheque_no=None, currency="PKR", drawee_bank=None):
    """Build a bank transaction. amount is a string, never a float."""
    global _counter
    _counter += 1
    return BankTxn(
        bank=bank, txn_id=txn_id or f"{bank}-T{_counter:05d}", account_no=account_no,
        account_type=account_type, amount=Decimal(amount), txn_type=txn_type,
        currency=currency, cheque_no=cheque_no, drawee_bank=drawee_bank,
        value_date=date.fromisoformat(value_date) if value_date else None,
        raw_payload=f'{{"test":true,"n":{_counter}}}')
