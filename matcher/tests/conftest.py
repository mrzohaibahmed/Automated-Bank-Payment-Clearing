from datetime import date
from decimal import Decimal

import pytest

from app.models import BankTxn, Receipt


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
def client(bank_secrets):
    """The FastAPI app WITHOUT its startup (no Oracle connection is made)."""
    from fastapi.testclient import TestClient

    from app.main import app
    return TestClient(app)


_counter = 0


def txn(account_no, amount, value_date, *, bank="ABL", txn_id=None, txn_type="CREDIT",
        cheque_no=None, currency="PKR", account_type="CD"):
    """Build a bank transaction. amount is a string, never a float."""
    global _counter
    _counter += 1
    return BankTxn(
        bank=bank, txn_id=txn_id or f"{bank}-T{_counter:05d}", account_no=account_no,
        account_type=account_type, amount=Decimal(amount), txn_type=txn_type,
        currency=currency, cheque_no=cheque_no,
        value_date=date.fromisoformat(value_date) if value_date else None,
        raw_payload="{}")


def receipt(rid, amount, *, account="1001001001", status="REMITTED", mode="CASH",
            receipt_date="2026-12-09", maturity=None, cheque_no=None, number=None, account_id=10):
    return Receipt(cash_receipt_id=rid, receipt_number=number or f"R{rid}",
                   amount=Decimal(amount), payment_mode=mode,
                   receipt_date=date.fromisoformat(receipt_date),
                   maturity_date=date.fromisoformat(maturity) if maturity else None,
                   cheque_no=cheque_no, bank_account_num=account, bank_account_id=account_id,
                   status=status, sfdc_id=f"SF{rid}")
