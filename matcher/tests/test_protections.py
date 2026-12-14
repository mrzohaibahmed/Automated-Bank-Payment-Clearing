"""The database itself enforces the safety rules, even if the code is wrong.

These tests write raw SQL on purpose, to prove the schema refuses bad data.
"""

import sqlite3

import pytest

from app import db
from app.models import BankTxn

TXN_SQL = ("INSERT INTO bank_txns (txn_id, bank, account_no, account_type, amount_paisa, txn_type, "
           "raw_payload) VALUES (:t, :b, '1001001001', 'CD', 100, 'CREDIT', '{}')")


def add_txn(conn, bank, txn_id):
    conn.execute(TXN_SQL, {"t": txn_id, "b": bank})


def test_same_bank_and_txn_id_is_rejected(conn):
    add_txn(conn, "ABL", "K1")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        add_txn(conn, "ABL", "K1")


def test_same_txn_id_from_another_bank_is_accepted(conn):
    add_txn(conn, "ABL", "K1")
    add_txn(conn, "HBL", "K1")


@pytest.mark.parametrize("missing", ["cleared_at", "cleared_by", "matched_txn_id", "matched_bank"])
def test_cleared_without_required_field_is_rejected(conn, missing):
    add_txn(conn, "ABL", "K1")
    values = {"cleared_at": "'2026-12-14T10:00:00Z'", "cleared_by": "'AUTO'",
              "matched_bank": "'ABL'", "matched_txn_id": "'K1'"}
    values[missing] = "NULL"
    sets = ", ".join(f"{k} = {v}" for k, v in values.items())
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute(f"UPDATE collections SET status = 'CLEARED', {sets} WHERE col_no = 'COL-10001'")


def test_one_bank_txn_cannot_clear_two_collections(conn):
    add_txn(conn, "ABL", "K1")
    sql = ("UPDATE collections SET status = 'CLEARED', cleared_at = 'x', cleared_by = 'AUTO', "
           "matched_bank = 'ABL', matched_txn_id = 'K1' WHERE col_no = :c")
    conn.execute(sql, {"c": "COL-10001"})
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute(sql, {"c": "COL-10002"})


def test_clearing_against_a_bank_txn_that_does_not_exist_is_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("UPDATE collections SET status = 'CLEARED', cleared_at = 'x', cleared_by = 'AUTO', "
                     "matched_bank = 'ABL', matched_txn_id = 'NOPE' WHERE col_no = 'COL-10001'")


def test_audit_log_cannot_be_updated(conn):
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit_log SET reason = 'changed'")


def test_audit_log_cannot_be_deleted(conn):
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit_log")


def test_audit_log_can_be_appended(conn):
    db.add_audit(conn, actor="test", action="RECEIVED", bank="ABL", txn_id="X", decision="NONE")


def test_fractional_amount_is_rejected_by_strict_table(conn):
    with pytest.raises(sqlite3.IntegrityError, match="cannot store REAL"):
        conn.execute("UPDATE collections SET amount_paisa = 1250.5 WHERE col_no = 'COL-10001'")


def test_text_amount_is_rejected_by_strict_table(conn):
    # SQLite reads '1250.50' as a number first, then refuses it as non-integer
    with pytest.raises(sqlite3.IntegrityError, match="cannot store (TEXT|REAL)"):
        conn.execute("UPDATE collections SET amount_paisa = '1250.50' WHERE col_no = 'COL-10001'")


def test_amounts_come_back_as_decimal(conn):
    from decimal import Decimal
    rec = db.get_collection(conn, "COL-10035")
    assert isinstance(rec["amount"], Decimal) and rec["amount"] == Decimal("333333.33")


def test_bank_txn_refuses_a_float_amount():
    with pytest.raises(TypeError, match="float"):
        BankTxn(bank="ABL", txn_id="F1", account_no="1", account_type="CD",
                amount=750000.10, txn_type="CREDIT")
