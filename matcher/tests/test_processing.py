"""Clearing, review, returned cheques, duplicates and atomicity."""

import pytest

from app import db
from app.clearing import process_bank_txn

from conftest import txn

ABL_CD = "1001001001"
HBL_CD = "3003003001"
UBL_CD = "2002002001"


# ------------------------------------------------------------ clearing writes
def test_clear_writes_record_bank_txn_and_audit_together(conn):
    t = txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09", cheque_no="10045871", txn_id="ABL-C1")
    r = process_bank_txn(conn, t)
    assert r.outcome == "CLEARED"
    rec = db.get_collection(conn, "COL-10001")
    assert rec["status"] == "CLEARED"
    assert rec["cleared_by"] == "AUTO"
    assert rec["cleared_at"]
    assert (rec["matched_bank"], rec["matched_txn_id"]) == ("ABL", "ABL-C1")
    assert db.get_bank_txn(conn, "ABL", "ABL-C1")["match_status"] == "CLEARED"
    audit = db.audit_for_txn(conn, "ABL", "ABL-C1")
    assert [a["action"] for a in audit] == ["RECEIVED", "CLEARED"]
    assert all(a["raw_message"] == t.raw_payload for a in audit)   # raw message kept
    assert db.reviews_for_txn(conn, "ABL", "ABL-C1") == []


def test_review_writes_queue_bank_txn_and_audit_and_leaves_records_alone(conn):
    r = process_bank_txn(conn, txn("HBL", HBL_CD, "CD", "500000.00", "2026-12-11", txn_id="HBL-R1"))
    assert r.outcome == "REVIEW"
    rq = db.reviews_for_txn(conn, "HBL", "HBL-R1")
    assert len(rq) == 1 and rq[0]["reason_code"] == "MULTIPLE_MATCHES" and rq[0]["status"] == "OPEN"
    assert rq[0]["reason_detail"]                                   # a readable reason
    assert db.get_bank_txn(conn, "HBL", "HBL-R1")["match_status"] == "REVIEW"
    assert [a["action"] for a in db.audit_for_txn(conn, "HBL", "HBL-R1")] == ["RECEIVED", "REVIEW"]
    assert db.get_collection(conn, "COL-10016")["status"] == "REMITTED"


def test_amount_one_paisa_off_is_not_a_match(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.01", "2026-12-09", cheque_no="10045871"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


def test_unknown_account_goes_to_review(conn):
    r = process_bank_txn(conn, txn("ABL", "9999999999", "CD", "750000.00", "2026-12-09"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


def test_non_pkr_currency_goes_to_review(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09",
                                   cheque_no="10045871", currency="USD"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "CURRENCY_NOT_PKR")


def test_missing_value_date_goes_to_review(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", None, cheque_no="10045871"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "MISSING_VALUE_DATE")


def test_missing_account_type_goes_to_review(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_CD, None, "750000.00", "2026-12-09", cheque_no="10045871"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "MISSING_ACCOUNT_TYPE")


# ------------------------------------------------------------ atomicity
def test_failure_mid_clear_rolls_back_everything(conn, monkeypatch):
    real_add_audit = db.add_audit

    def failing_add_audit(c, **kw):
        if kw.get("action") == "CLEARED":
            raise RuntimeError("simulated crash while writing the audit row")
        return real_add_audit(c, **kw)

    monkeypatch.setattr(db, "add_audit", failing_add_audit)
    before = {t: db.count_rows(conn, t) for t in ("bank_txns", "review_queue", "audit_log")}
    with pytest.raises(RuntimeError, match="simulated crash"):
        process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09",
                                   cheque_no="10045871", txn_id="ABL-CRASH"))
    after = {t: db.count_rows(conn, t) for t in ("bank_txns", "review_queue", "audit_log")}
    assert after == before                                          # nothing half-written
    assert db.get_collection(conn, "COL-10001")["status"] == "REMITTED"
    assert db.get_bank_txn(conn, "ABL", "ABL-CRASH") is None


def test_record_changed_between_read_and_write_goes_to_review(conn, monkeypatch):
    monkeypatch.setattr(db, "clear_collection", lambda *a, **kw: 0)  # someone else got there first
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09", cheque_no="10045871"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "RECORD_CHANGED_DURING_MATCH")


# ------------------------------------------------------------ returned cheques
def test_returned_cheque_for_remitted_record_never_clears(conn):
    r = process_bank_txn(conn, txn("HBL", HBL_CD, "CD", "500000.00", "2026-12-11",
                                   txn_type="CHEQUE_RETURNED", cheque_no="10045880"))
    assert (r.outcome, r.reason_code, r.priority) == ("REVIEW", "CHEQUE_RETURNED", "NORMAL")
    assert r.col_no == "COL-10016"
    assert db.get_collection(conn, "COL-10016")["status"] == "REMITTED"


def test_returned_cheque_after_auto_clearing_is_high_priority_reversal(conn):
    process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09", cheque_no="10045871"))
    assert db.get_collection(conn, "COL-10001")["status"] == "CLEARED"
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-10",
                                   txn_type="CHEQUE_RETURNED", cheque_no="10045871", txn_id="ABL-RET1"))
    assert (r.outcome, r.reason_code, r.priority) == ("REVIEW", "CHEQUE_RETURNED_AFTER_CLEARING", "HIGH")
    assert r.col_no == "COL-10001"
    rq = db.reviews_for_txn(conn, "ABL", "ABL-RET1")[0]
    assert (rq["priority"], rq["col_no"]) == ("HIGH", "COL-10001")
    assert db.get_collection(conn, "COL-10001")["status"] == "CLEARED"  # a person reverses it


def test_returned_cheque_for_seeded_cleared_record_is_high_priority(conn):
    r = process_bank_txn(conn, txn("UBL", UBL_CD, "CD", "900000.00", "2026-12-09",
                                   txn_type="CHEQUE_RETURNED", cheque_no="10045870"))
    assert (r.reason_code, r.priority, r.col_no) == ("CHEQUE_RETURNED_AFTER_CLEARING", "HIGH", "COL-10052")


def test_returned_cheque_with_no_matching_record_goes_to_review(conn):
    r = process_bank_txn(conn, txn("HBL", HBL_CD, "CD", "500000.00", "2026-12-11",
                                   txn_type="CHEQUE_RETURNED", cheque_no="99999999"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "CHEQUE_RETURNED_NO_MATCH")


# ------------------------------------------------------------ duplicates
def test_same_bank_txn_twice_is_ignored_and_logged_as_duplicate(conn):
    t = txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09", cheque_no="10045871", txn_id="ABL-D1")
    assert process_bank_txn(conn, t).outcome == "CLEARED"
    r = process_bank_txn(conn, t)
    assert (r.outcome, r.reason_code) == ("DUPLICATE", "DUPLICATE")
    assert conn.execute("SELECT COUNT(*) FROM bank_txns WHERE bank = 'ABL' AND txn_id = 'ABL-D1'"
                        ).fetchone()[0] == 1
    audit = db.audit_for_txn(conn, "ABL", "ABL-D1")
    assert [(a["action"], a["decision"]) for a in audit][-1] == ("DUPLICATE", "IGNORED")
    assert db.reviews_for_txn(conn, "ABL", "ABL-D1") == []


def test_same_key_with_different_content_is_a_high_priority_review(conn):
    process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09",
                               cheque_no="10045871", txn_id="ABL-D2"))
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "999.00", "2026-12-09", txn_id="ABL-D2"))
    assert (r.outcome, r.reason_code, r.priority) == ("DUPLICATE", "DUPLICATE_DIFFERENT_CONTENT", "HIGH")
    assert db.reviews_for_txn(conn, "ABL", "ABL-D2")[0]["priority"] == "HIGH"


def test_same_txn_id_from_two_banks_are_different_transactions(conn):
    a = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09",
                                   cheque_no="10045871", txn_id="SAME-ID"))
    b = process_bank_txn(conn, txn("HBL", HBL_CD, "CD", "500000.00", "2026-12-11",
                                   cheque_no="10045880", txn_id="SAME-ID"))
    assert (a.outcome, a.col_no) == ("CLEARED", "COL-10001")
    assert (b.outcome, b.col_no) == ("CLEARED", "COL-10016")
