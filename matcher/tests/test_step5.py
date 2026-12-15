"""Step 5: reversal split, Test Bank page (dev only), daily statement reconciliation."""

import os
import re
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, db, fakebank, recon
from app.clearing import process_bank_txn

from conftest import txn

PASSWORD = "correct horse battery"
MATCHER_DIR = Path(__file__).resolve().parents[1]
DAY = "2026-12-09"
HEADER = "statement_date,bank,account_no,txn_ref,value_date,type,amount,cheque_no,description\n"


# ---------------------------------------------------------------- fixtures + helpers
@pytest.fixture
def env(db_path, bank_secrets, monkeypatch):
    """Two users; ABL-OK auto-clears COL-10001 (750,000.00 on ABL 1001001001, value date 9 Dec);
    ABL-RET returns that cheque (HIGH); HBL-RET returns a cheque for REMITTED COL-10016;
    MZN-A is an ambiguous credit."""
    monkeypatch.setenv("SQLITE_PATH", str(db_path))
    monkeypatch.setenv("APP_ENV", "dev")
    conn = db.connect(db_path)
    try:
        with db.transaction(conn):
            for u, role in (("ali", "APPROVER"), ("sara", "VIEWER")):
                db.create_user(conn, username=u, full_name=u.title() + " Khan",
                               password_hash=auth.hash_password(PASSWORD), role=role,
                               created_at=db.now_utc())
        assert process_bank_txn(conn, txn("ABL", "1001001001", "CD", "750000.00", DAY,
                                          cheque_no="10045871", txn_id="ABL-OK")).outcome == "CLEARED"
        process_bank_txn(conn, txn("ABL", "1001001001", "CD", "750000.00", "2026-12-10",
                                   txn_type="CHEQUE_RETURNED", cheque_no="10045871", txn_id="ABL-RET"))
        process_bank_txn(conn, txn("HBL", "3003003001", "CD", "500000.00", "2026-12-11",
                                   txn_type="CHEQUE_RETURNED", cheque_no="10045880", txn_id="HBL-RET"))
        process_bank_txn(conn, txn("MEEZAN", "5005005002", "PLS", "250000.00", "2026-12-14", txn_id="MZN-A"))
        ids = {r["txn_id"]: r["review_id"] for r in db.list_reviews(conn, None)}
    finally:
        conn.close()
    return ids


def client_for(username: str | None) -> TestClient:
    from app.main import app
    c = TestClient(app, follow_redirects=False)
    if username:
        page = c.get("/login")
        token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        r = c.post("/login", data={"username": username, "password": PASSWORD, "csrf": token})
        assert r.status_code == 303, r.text
    return c


def csrf(c: TestClient, path: str = "/dashboard") -> str:
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


def q(db_path, sql, **params):
    conn = db.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def using(db_path, fn, *args):
    """Call a db function on a connection that is closed afterwards (a leaked connection
    can hold a read lock and make a later write fail with 'database is locked')."""
    conn = db.connect(db_path)
    try:
        return fn(conn, *args)
    finally:
        conn.close()


def col(db_path, col_no):
    return dict(q(db_path, "SELECT * FROM collections WHERE col_no = :c", c=col_no)[0])


def actions(db_path, action):
    return q(db_path, "SELECT * FROM audit_log WHERE action = :a", a=action)


def statement(*lines, day=DAY, bank="ABL", account="1001001001") -> bytes:
    """lines: (ref, type, amount, cheque_no)"""
    rows = [f"{day},{bank},{account},{ref},{day},{t},{amt},{chq or ''},test" for ref, t, amt, chq in lines]
    return (HEADER + "\n".join(rows) + "\n").encode()


OK_LINE = ("ABL-OK", "CREDIT", "750000.00", "10045871")


def unique_remitted(db_path, account="1001001001"):
    """A REMITTED record on this account whose amount no other REMITTED record there has."""
    rows = q(db_path, "SELECT col_no, amount_paisa FROM collections WHERE status = 'REMITTED' "
                      "AND remit_account = :a ORDER BY col_no", a=account)
    amounts = [r["amount_paisa"] for r in rows]
    for r in rows:
        if amounts.count(r["amount_paisa"]) == 1:
            return r["col_no"], db.from_paisa(r["amount_paisa"])
    raise AssertionError("no unique record")


def summary_row(db_path, bank="ABL", account="1001001001", day=DAY):
    from datetime import date
    conn = db.connect(db_path)
    try:
        rows = recon.day_summary(conn, date.fromisoformat(day))
    finally:
        conn.close()
    return next(r for r in rows if r["bank"] == bank and r["account_no"] == account)


def recon_item(db_path, txn_id, code):
    rows = q(db_path, "SELECT review_id FROM review_queue WHERE txn_id = :t AND reason_code = :c",
             t=txn_id, c=code)
    assert len(rows) == 1, rows
    return rows[0][0]


# ================================================================ 1. reversal split
def test_mark_reversal_handled_does_not_change_the_record(env, db_path):
    c, rid = client_for("ali"), env["ABL-RET"]
    r = c.post(f"/review/{rid}/reversal", data={"csrf": csrf(c), "comment": "Dealer informed"})
    assert r.status_code == 303
    assert col(db_path, "COL-10001")["status"] == "CLEARED"          # unchanged
    assert q(db_path, "SELECT resolution FROM review_queue WHERE review_id = :r", r=rid)[0][0] == "REVERSAL_HANDLED"
    assert len(actions(db_path, "REVERSAL_HANDLED")) == 1
    assert not actions(db_path, "RECORD_REVERSED")


def test_record_reversed_in_oracle_sets_reversed_with_reference(env, db_path):
    c, rid = client_for("ali"), env["ABL-RET"]
    r = c.post(f"/review/{rid}/reversed-in-oracle",
               data={"csrf": csrf(c), "reversal_ref": "EBS-REV-0099", "comment": "Reversed by AR team"})
    assert r.status_code == 303, r.text
    rec = col(db_path, "COL-10001")
    assert rec["status"] == "REVERSED" and rec["reversal_ref"] == "EBS-REV-0099"
    assert rec["reversed_by"] == "ali" and rec["reversed_at"]
    assert rec["matched_txn_id"] == "ABL-OK"                       # clearing history kept
    a = actions(db_path, "RECORD_REVERSED")
    assert len(a) == 1 and "EBS-REV-0099" in a[0]["details"]
    # The review item itself is not resolved by this action
    assert q(db_path, "SELECT status FROM review_queue WHERE review_id = :r", r=rid)[0][0] == "OPEN"


def test_record_reversed_works_after_the_item_is_resolved(env, db_path):
    c, rid = client_for("ali"), env["ABL-RET"]
    c.post(f"/review/{rid}/reversal", data={"csrf": csrf(c), "comment": "Handled"})
    page = c.get(f"/review/{rid}").text
    assert "Record reversed in Oracle" in page
    r = c.post(f"/review/{rid}/reversed-in-oracle",
               data={"csrf": csrf(c), "reversal_ref": "R-1", "comment": "Done later"})
    assert r.status_code == 303 and col(db_path, "COL-10001")["status"] == "REVERSED"


def test_record_reversed_for_a_remitted_record(env, db_path):
    c, rid = client_for("ali"), env["HBL-RET"]
    r = c.post(f"/review/{rid}/reversed-in-oracle",
               data={"csrf": csrf(c), "reversal_ref": "R-2", "comment": "Cheque bounced"})
    assert r.status_code == 303 and col(db_path, "COL-10016")["status"] == "REVERSED"


@pytest.mark.parametrize("ref, comment", [("", "comment"), ("   ", "comment"), ("R-1", ""),
                                          ("bad;ref", "c"), ("x" * 61, "c")])
def test_record_reversed_needs_reference_and_comment(env, db_path, ref, comment):
    c, rid = client_for("ali"), env["ABL-RET"]
    r = c.post(f"/review/{rid}/reversed-in-oracle",
               data={"csrf": csrf(c), "reversal_ref": ref, "comment": comment})
    assert r.status_code == 400
    assert col(db_path, "COL-10001")["status"] == "CLEARED" and not actions(db_path, "RECORD_REVERSED")


def test_record_reversed_double_submit_reverses_once(env, db_path):
    c, rid = client_for("ali"), env["ABL-RET"]
    token = csrf(c)
    data = {"csrf": token, "reversal_ref": "R-3", "comment": "x"}
    assert c.post(f"/review/{rid}/reversed-in-oracle", data=data).status_code == 303
    r = c.post(f"/review/{rid}/reversed-in-oracle", data={**data, "reversal_ref": "R-4"})
    assert r.status_code == 409 and "already REVERSED" in r.text
    assert col(db_path, "COL-10001")["reversal_ref"] == "R-3"
    assert len(actions(db_path, "RECORD_REVERSED")) == 1


def test_record_reversed_refused_for_viewer_bad_csrf_and_credit_items(env, db_path):
    v = client_for("sara")
    r = v.post(f"/review/{env['ABL-RET']}/reversed-in-oracle",
               data={"csrf": csrf(v), "reversal_ref": "R", "comment": "x"})
    assert r.status_code == 403
    a = client_for("ali")
    r = a.post(f"/review/{env['ABL-RET']}/reversed-in-oracle",
               data={"csrf": "wrong", "reversal_ref": "R", "comment": "x"})
    assert r.status_code == 403
    r = a.post(f"/review/{env['MZN-A']}/reversed-in-oracle",
               data={"csrf": csrf(a), "reversal_ref": "R", "comment": "x"})
    assert r.status_code == 409
    assert col(db_path, "COL-10001")["status"] == "CLEARED" and not actions(db_path, "RECORD_REVERSED")


def test_database_refuses_reversed_without_reference(env, db_path):
    conn = db.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="col_reversed_ck"):
            conn.execute("UPDATE collections SET status = 'REVERSED' WHERE col_no = 'COL-10001'")
        with pytest.raises(sqlite3.IntegrityError, match="col_reversed_ck"):
            conn.execute("UPDATE collections SET status = 'REVERSED', reversed_at = 'x', "
                         "reversed_by = 'y', reversal_ref = '  ' WHERE col_no = 'COL-10001'")
    finally:
        conn.rollback()
        conn.close()


def test_seed_reversed_record_has_its_oracle_reference(db_path):
    rec = col(db_path, "COL-10051")
    assert rec["status"] == "REVERSED" and rec["reversal_ref"] == "EBS-REV-2026-0412"


# ================================================================ 2. test bank page
@pytest.fixture
def via_app(monkeypatch):
    """Send the Test Bank page's HTTP calls into the app itself (no real network)."""
    from app.main import app
    inner = TestClient(app)
    monkeypatch.setattr(fakebank, "_post",
                        lambda url, **kw: inner.post(url, content=kw["content"], headers=kw["headers"]))


@pytest.mark.parametrize("app_env", [None, "", "production", "prod", "DEV-ish"])
def test_test_bank_is_404_outside_dev(env, monkeypatch, app_env):
    if app_env is None:
        monkeypatch.delenv("APP_ENV", raising=False)
    else:
        monkeypatch.setenv("APP_ENV", app_env)
    c = client_for("ali")
    assert c.get("/testbank").status_code == 404
    assert c.post("/testbank/send", data={"csrf": csrf(c), "mode": "record", "col_no": "COL-10009"}).status_code == 404
    assert c.post("/testbank/reset", data={"csrf": csrf(c), "confirm": "yes"}).status_code == 404
    assert "/testbank" not in c.get("/dashboard").text
    assert "DEVELOPMENT MODE" not in c.get("/dashboard").text


def test_test_bank_needs_login_in_dev(env):
    r = client_for(None).get("/testbank")
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_test_bank_page_in_dev(env):
    c = client_for("sara")
    page = c.get("/testbank")
    assert page.status_code == 200
    assert "Send payment" in page.text and "COL-10009" in page.text and "Two identical cash records" in page.text
    assert 'href="/testbank"' in c.get("/dashboard").text and "DEVELOPMENT MODE" in page.text


def test_send_seed_record_goes_through_the_real_webhook(env, db_path, via_app):
    c = client_for("sara")                     # any logged-in user may send test payments
    r = c.post("/testbank/send", data={"csrf": csrf(c, "/testbank"), "mode": "record", "col_no": "COL-10009"})
    assert r.status_code == 200 and "200 CLEARED COL-10009" in r.text
    assert col(db_path, "COL-10009")["status"] == "CLEARED"
    assert q(db_path, "SELECT COUNT(*) FROM audit_log WHERE action = 'RECEIVED' AND col_no IS NULL "
                      "AND bank = 'UBL'")[0][0] == 1


def test_send_manual_payment(env, db_path, via_app):
    c = client_for("ali")
    r = c.post("/testbank/send", data={"csrf": csrf(c, "/testbank"), "mode": "manual",
                                       "account": "HBL|3003003001", "amount": "123.45",
                                       "cheque_no": "", "value_date": "2026-12-14", "txn_type": "CREDIT"})
    assert r.status_code == 200 and "200 REVIEW NO_MATCH" in r.text
    rows = q(db_path, "SELECT amount_paisa, account_type, source FROM bank_txns WHERE narration = 'Test bank page'")
    assert [tuple(x) for x in rows] == [(12345, "CD", "WEBHOOK")]


def test_send_tricky_cases(env, db_path, via_app):
    c = client_for("ali")
    r = c.post("/testbank/send", data={"csrf": csrf(c, "/testbank"), "mode": "case", "case": "bad_signature"})
    assert "401 BAD_SIGNATURE" in r.text and "as expected" in r.text
    assert len(actions(db_path, "REJECTED")) == 1
    r = c.post("/testbank/send", data={"csrf": csrf(c, "/testbank"), "mode": "case", "case": "ambiguous"})
    assert "200 REVIEW MULTIPLE_MATCHES" in r.text


@pytest.mark.parametrize("fields, message", [
    ({"account": "MCB|123", "amount": "1.00"}, "company accounts"),
    ({"account": "ABL|1001001001", "amount": "12.345"}, "Amount"),
    ({"account": "ABL|1001001001", "amount": "abc"}, "Amount"),
    ({"account": "ABL|1001001001", "amount": "-5"}, "positive"),
    ({"account": "ABL|1001001001", "amount": "5", "value_date": "14/12/2026"}, "Date"),
])
def test_send_manual_payment_validation(env, db_path, via_app, fields, message):
    c = client_for("ali")
    data = {"csrf": csrf(c, "/testbank"), "mode": "manual", "value_date": "2026-12-14",
            "txn_type": "CREDIT", "cheque_no": "", **fields}
    r = c.post("/testbank/send", data=data)
    assert r.status_code == 400 and message in r.text
    assert q(db_path, "SELECT COUNT(*) FROM bank_txns WHERE narration = 'Test bank page'")[0][0] == 0


def test_send_needs_csrf(env, db_path, via_app):
    c = client_for("ali")
    r = c.post("/testbank/send", data={"csrf": "nope", "mode": "record", "col_no": "COL-10009"})
    assert r.status_code == 403 and col(db_path, "COL-10009")["status"] == "REMITTED"


def test_reset_demo_data_approver_only_and_needs_confirmation(env, db_path):
    v = client_for("sara")
    assert v.post("/testbank/reset", data={"csrf": csrf(v), "confirm": "yes"}).status_code == 403
    a = client_for("ali")
    assert a.post("/testbank/reset", data={"csrf": csrf(a), "confirm": ""}).status_code == 400
    assert a.post("/testbank/reset", data={"csrf": "bad", "confirm": "yes"}).status_code == 403
    assert col(db_path, "COL-10001")["status"] == "CLEARED"        # nothing was reset


def test_reset_demo_data(env, db_path):
    conn = db.connect(db_path)
    recon.import_statement(conn, recon.parse_statement(statement(OK_LINE), "s.csv"), "ali")
    conn.close()
    a = client_for("ali")
    r = a.post("/testbank/reset", data={"csrf": csrf(a), "confirm": "yes"})
    assert r.status_code == 303
    assert q(db_path, "SELECT COUNT(*) FROM bank_txns")[0][0] == 1        # the seed's historical txn
    for t in ("review_queue", "recon_runs", "recon_lines"):
        assert q(db_path, f"SELECT COUNT(*) FROM {t}")[0][0] == 0
    assert col(db_path, "COL-10001")["status"] == "REMITTED"
    assert [x["actor"] for x in actions(db_path, "DEMO_RESET")] == ["ali"]
    assert {x[0] for x in q(db_path, "SELECT action FROM audit_log")} == {"SEED", "DEMO_RESET"}
    assert q(db_path, "SELECT COUNT(*) FROM users")[0][0] == 2
    assert a.get("/dashboard").status_code == 200                         # still logged in
    conn = db.connect(db_path)                                            # audit still append-only
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_log")
    finally:
        conn.rollback()
        conn.close()


def test_reset_demo_data_failure_changes_nothing(env, db_path, monkeypatch):
    monkeypatch.setitem(db.SEED_EXPECTED, "remitted_count", 49)
    before = q(db_path, "SELECT COUNT(*) FROM audit_log")[0][0]
    with pytest.raises(db.SeedCheckError):
        db.reset_demo_data(db_path, actor="ali")
    assert col(db_path, "COL-10001")["status"] == "CLEARED"
    assert q(db_path, "SELECT COUNT(*) FROM audit_log")[0][0] == before
    conn = db.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_log")
    finally:
        conn.rollback()
        conn.close()


# ================================================================ 3. reconciliation
def run(db_path, data: bytes, actor="ali"):
    conn = db.connect(db_path)
    try:
        return recon.import_statement(conn, recon.parse_statement(data, "stmt.csv"), actor)
    finally:
        conn.close()


@pytest.mark.parametrize("data, message", [
    (b"date,bank\n2026-12-09,ABL\n", "header"),
    (HEADER.encode(), "no lines"),
    (statement(("X1", "CREDIT", "1.00", None), account="9999"), "not one of the company"),
    (statement(("X1", "CREDIT", '"1,000.00"', None)), "amount"),     # quoted, as Excel writes it
    (statement(("X1", "CREDIT", "1.001", None)), "amount"),
    (statement(("X1", "CREDIT", "0", None)), "amount"),
    (statement(("X1", "DEBIT", "1.00", None)), "type"),
    (statement(("X1", "CREDIT", "1.00", None), ("X1", "CREDIT", "2.00", None)), "twice"),
    (statement(("X1", "CREDIT", "1.00", None)) + b"2026-12-09,UBL,2002002001,X2,2026-12-09,CREDIT,1.00,,x\n",
     "one account"),
    ("﻿".encode() + b"\xff\xfe", "UTF-8"),
])
def test_bad_statement_is_refused_and_nothing_imported(env, db_path, data, message):
    with pytest.raises(recon.StatementError, match=message):
        recon.parse_statement(data, "bad.csv")
    assert q(db_path, "SELECT COUNT(*) FROM recon_runs")[0][0] == 0


def test_statement_that_agrees(env, db_path):
    res = run(db_path, statement(OK_LINE, ("ABL-CHG", "OTHER_DEBIT", "250.00", None)))
    assert (res.matched, res.differences_n, res.credits_total) == (1, 0, Decimal("750000.00"))
    row = summary_row(db_path)
    assert row["statement_total"] == row["cleared_total"] == Decimal("750000.00") and row["equal"]
    assert q(db_path, "SELECT result FROM recon_lines ORDER BY line_id")[1][0] == "NOT_CHECKED"
    assert len(actions(db_path, "RECON_IMPORTED")) == 1


def test_statement_credit_never_received_by_webhook(env, db_path):
    col_no, amount = unique_remitted(db_path)
    res = run(db_path, statement(OK_LINE, ("ABL-STMT-1", "CREDIT", f"{amount:.2f}", None)))
    assert res.differences == {"RECON_MISSING_WEBHOOK": 1, "RECON_NOT_IN_STATEMENT": 0,
                               "RECON_AMOUNT_MISMATCH": 0, "RECON_DETAIL_MISMATCH": 0}
    t = using(db_path, db.get_bank_txn, "ABL", "ABL-STMT-1")
    assert t["source"] == "STATEMENT" and t["match_status"] == "REVIEW" and t["account_type"] == "CD"
    rid = recon_item(db_path, "ABL-STMT-1", "RECON_MISSING_WEBHOOK")
    assert q(db_path, "SELECT priority FROM review_queue WHERE review_id = :r", r=rid)[0][0] == "HIGH"
    assert col(db_path, col_no)["status"] == "REMITTED"               # never cleared automatically
    row = summary_row(db_path)
    assert not row["equal"] and row["gap"] == amount and row["review_total"] == amount

    # Finance clears it manually: same rules as any manual clear
    c = client_for("ali")
    page = c.get(f"/review/{rid}").text
    assert "Bank statement only" in page and f'value="{col_no}"' in page
    r = c.post(f"/review/{rid}/clear", data={"csrf": csrf(c), "col_no": col_no, "comment": "Statement credit"})
    assert r.status_code == 303
    assert col(db_path, col_no)["matched_txn_id"] == "ABL-STMT-1"
    assert summary_row(db_path)["equal"]


def test_statement_credit_manual_clear_needs_exact_amount_bank_and_account(env, db_path):
    col_no, amount = unique_remitted(db_path)
    run(db_path, statement(("ABL-STMT-2", "CREDIT", f"{amount + Decimal('0.01'):.2f}", None)))
    rid = recon_item(db_path, "ABL-STMT-2", "RECON_MISSING_WEBHOOK")
    other_acct = q(db_path, "SELECT col_no FROM collections WHERE status = 'REMITTED' "
                            "AND remit_account <> '1001001001' ORDER BY col_no")[0][0]
    c = client_for("ali")
    for wrong in (col_no, other_acct):                 # off by 0.01; another account
        r = c.post(f"/review/{rid}/clear", data={"csrf": csrf(c), "col_no": wrong, "comment": "x"})
        assert r.status_code == 409, wrong
        assert col(db_path, wrong)["status"] == "REMITTED"
    assert q(db_path, "SELECT status FROM review_queue WHERE review_id = :r", r=rid)[0][0] == "OPEN"


def test_webhook_credit_missing_from_statement_then_reversed_in_oracle(env, db_path):
    res = run(db_path, statement(("ABL-CHG", "OTHER_DEBIT", "250.00", None)))
    assert res.differences["RECON_NOT_IN_STATEMENT"] == 1
    rid = recon_item(db_path, "ABL-OK", "RECON_NOT_IN_STATEMENT")
    item = using(db_path, db.get_review, rid)
    assert item["priority"] == "HIGH" and item["col_no"] == "COL-10001"
    row = summary_row(db_path)
    assert row["statement_total"] == 0 and row["cleared_total"] == Decimal("750000.00") and not row["equal"]

    c = client_for("ali")
    page = c.get(f"/review/{rid}").text
    assert "Record reversed in Oracle" in page and "Clear against" not in page
    r = c.post(f"/review/{rid}/reversed-in-oracle",
               data={"csrf": csrf(c), "reversal_ref": "EBS-REV-5", "comment": "Money never arrived"})
    assert r.status_code == 303
    assert summary_row(db_path)["equal"]
    r = c.post(f"/review/{rid}/explain", data={"csrf": csrf(c), "comment": "Reversed, ref EBS-REV-5"})
    assert r.status_code == 303 and summary_row(db_path)["open_n"] == 0


def test_amount_mismatch(env, db_path):
    res = run(db_path, statement(("ABL-OK", "CREDIT", "750100.00", "10045871")))
    assert res.differences["RECON_AMOUNT_MISMATCH"] == 1 and res.matched == 0
    rid = recon_item(db_path, "ABL-OK", "RECON_AMOUNT_MISMATCH")
    item = using(db_path, db.get_review, rid)
    assert "750,100.00" in item["reason_detail"] and "100.00" in item["reason_detail"]
    from app.review import actions_allowed
    allowed = actions_allowed(item)
    assert not allowed["clear"] and not allowed["reject"] and allowed["explain"] and allowed["record_reversed"]
    assert summary_row(db_path)["gap"] == Decimal("100.00")


def test_detail_mismatch(env, db_path):
    res = run(db_path, statement(("ABL-OK", "CREDIT", "750000.00", "99999999")))
    assert res.differences["RECON_DETAIL_MISMATCH"] == 1
    rid = recon_item(db_path, "ABL-OK", "RECON_DETAIL_MISMATCH")
    assert "cheque no" in using(db_path, db.get_review, rid)["reason_detail"]


def test_reimporting_creates_no_duplicate_review_items(env, db_path):
    data = statement(("ABL-STMT-3", "CREDIT", "1.00", None))     # also ABL-OK not in statement
    first = run(db_path, data)
    second = run(db_path, data)
    assert first.new_review_items == 2 and second.new_review_items == 0
    assert second.differences_n == 2
    assert q(db_path, "SELECT COUNT(*) FROM review_queue WHERE reason_code LIKE 'RECON%'")[0][0] == 2
    assert q(db_path, "SELECT COUNT(*) FROM recon_runs")[0][0] == 2


def test_late_webhook_for_a_statement_credit_does_not_clear_twice(env, db_path):
    col_no, amount = unique_remitted(db_path)
    run(db_path, statement(("ABL-LATE", "CREDIT", f"{amount:.2f}", None)))
    conn = db.connect(db_path)
    try:
        res = process_bank_txn(conn, txn("ABL", "1001001001", "CD", f"{amount:.2f}", DAY, txn_id="ABL-LATE"))
    finally:
        conn.close()
    assert res.outcome == "DUPLICATE"
    assert col(db_path, col_no)["status"] == "REMITTED"


def test_reconciliation_page_shows_statement_total_next_to_cleared_total(env, db_path):
    run(db_path, statement(OK_LINE))
    page = client_for("sara").get(f"/reconciliation?day={DAY}")
    assert page.status_code == 200
    assert "Bank statement credits" in page.text and "System cleared" in page.text
    assert page.text.count("750,000.00") >= 2 and "= Equal" in page.text
    assert "no statement imported" in page.text
    assert "An APPROVER imports statements" in page.text            # viewer: no upload form


def test_reconciliation_run_detail_page(env, db_path):
    res = run(db_path, statement(("ABL-STMT-4", "CREDIT", "1.00", None)))
    page = client_for("sara").get(f"/reconciliation/run/{res.run_id}").text
    assert "MISSING_WEBHOOK" in page and "NOT_IN_STATEMENT" in page and "/review/" in page


def test_upload_form(env, db_path):
    a = client_for("ali")
    token = csrf(a, "/reconciliation")
    files = {"statement": ("ABL.csv", statement(OK_LINE), "text/csv")}
    r = a.post("/reconciliation/upload", data={"csrf": token, "day": DAY}, files=files)
    assert r.status_code == 303 and "1 matched" in r.headers["location"].replace("%20", " ")
    r = a.post("/reconciliation/upload", data={"csrf": token, "day": DAY},
               files={"statement": ("bad.csv", b"nonsense", "text/csv")})
    assert r.status_code == 400 and "header" in r.text
    r = a.post("/reconciliation/upload", data={"csrf": "bad", "day": DAY}, files=files)
    assert r.status_code == 403
    v = client_for("sara")
    r = v.post("/reconciliation/upload", data={"csrf": csrf(v, "/reconciliation"), "day": DAY}, files=files)
    assert r.status_code == 403
    assert q(db_path, "SELECT COUNT(*) FROM recon_runs")[0][0] == 1
    assert client_for(None).post("/reconciliation/upload", data={"csrf": token}, files=files).status_code == 303


def test_fake_bank_statement_with_differences(env, db_path, tmp_path):
    conn = db.connect(db_path)
    try:
        from datetime import date
        paths, notes = fakebank.write_statements(conn, date.fromisoformat(DAY), True, tmp_path)
    finally:
        conn.close()
    assert len(notes) == 3 or len(notes) == 2, notes        # left out / added / charges (amount: needs 2 credits)
    results = [run(db_path, p.read_bytes()) for p in paths]
    found = {k for r in results for k, v in r.differences.items() if v}
    assert {"RECON_MISSING_WEBHOOK", "RECON_NOT_IN_STATEMENT"} <= found


def test_cli_statement_and_reconcile(env, db_path, tmp_path):
    e = {**os.environ, "SQLITE_PATH": str(db_path)}
    py = sys.executable
    r = subprocess.run([py, "-m", "app.fakebank", "statement", "--date", DAY, "--out", str(tmp_path)],
                       cwd=MATCHER_DIR, env=e, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "ABL_1001001001_2026-12-09.csv" in r.stdout
    r = subprocess.run([py, "-m", "app.manage", "reconcile", "--date", DAY, "--dir", str(tmp_path)],
                       cwd=MATCHER_DIR, env=e, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "1 matched, 0 differences" in r.stdout and "Equal" in r.stdout
    r = subprocess.run([py, "-m", "app.manage", "reconcile", "--date", "2026-01-01",
                        "--dir", str(tmp_path / "none")], cwd=MATCHER_DIR, env=e, capture_output=True, text=True)
    assert r.returncode == 1 and "No statement CSVs" in r.stderr
