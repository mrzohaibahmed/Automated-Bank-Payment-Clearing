"""Finance review page: login, permissions, CSRF, each action, double submits, searches."""

import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, db, review
from app.clearing import process_bank_txn

from conftest import txn

PASSWORD = "correct horse battery"
MATCHER_DIR = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- fixtures
@pytest.fixture
def web(db_path, monkeypatch):
    """Database with two users and a set of review items; returns their ids."""
    monkeypatch.setenv("SQLITE_PATH", str(db_path))
    conn = db.connect(db_path)
    try:
        with db.transaction(conn):
            for u, role in (("ali", "APPROVER"), ("sara", "VIEWER")):
                db.create_user(conn, username=u, full_name=u.title() + " Khan",
                               password_hash=auth.hash_password(PASSWORD), role=role,
                               created_at=db.now_utc())
        # Two credits that both match the identical cash pair COL-10037 / COL-10038 [T2]
        process_bank_txn(conn, txn("MEEZAN", "5005005002", "PLS", "250000.00", "2026-12-14", txn_id="MZN-A"))
        process_bank_txn(conn, txn("MEEZAN", "5005005002", "PLS", "250000.00", "2026-12-14", txn_id="MZN-B"))
        # Wrong amount: no candidates at all
        process_bank_txn(conn, txn("HBL", "3003003001", "CD", "350001.00", "2026-12-14", txn_id="HBL-W"))
        # Returned cheque after auto clearing (HIGH) and for a REMITTED record
        process_bank_txn(conn, txn("ABL", "1001001001", "CD", "750000.00", "2026-12-09",
                                   cheque_no="10045871", txn_id="ABL-OK"))
        process_bank_txn(conn, txn("ABL", "1001001001", "CD", "750000.00", "2026-12-10",
                                   txn_type="CHEQUE_RETURNED", cheque_no="10045871", txn_id="ABL-RET"))
        process_bank_txn(conn, txn("HBL", "3003003001", "CD", "500000.00", "2026-12-11",
                                   txn_type="CHEQUE_RETURNED", cheque_no="10045880", txn_id="HBL-RET"))
        ids = {r["txn_id"]: r["review_id"] for r in db.list_reviews(conn, None)}
    finally:
        conn.close()
    return ids


def client_for(username: str | None) -> TestClient:
    from app.main import app
    c = TestClient(app, follow_redirects=False)
    if username:
        r = login(c, username, PASSWORD)
        assert r.status_code == 303, r.text
    return c


def login(c: TestClient, username: str, password: str):
    page = c.get("/login")
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    return c.post("/login", data={"username": username, "password": password, "csrf": token})


def csrf_of(c: TestClient, review_id: int) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', c.get(f"/review/{review_id}").text).group(1)


def q(db_path, sql, **params):
    conn = db.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def status(db_path, col_no):
    return q(db_path, "SELECT status FROM collections WHERE col_no = :c", c=col_no)[0][0]


def review_status(db_path, review_id):
    return q(db_path, "SELECT status FROM review_queue WHERE review_id = :r", r=review_id)[0][0]


def manual_audits(db_path):
    return q(db_path, "SELECT action FROM audit_log WHERE action IN "
                      "('MANUAL_CLEAR','MANUAL_REJECT','REVERSAL_HANDLED')")


# ---------------------------------------------------------------- login & sessions
def test_password_is_hashed_and_verifiable():
    h = auth.hash_password(PASSWORD)
    assert h.startswith("scrypt$") and PASSWORD not in h
    assert auth.verify_password(PASSWORD, h) and not auth.verify_password("wrong password!", h)


@pytest.mark.parametrize("path", ["/dashboard", "/review", "/review/1", "/cleared", "/audit"])
def test_pages_need_login(web, path):
    r = client_for(None).get(path)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_wrong_password_is_refused_and_logged(web, db_path):
    r = login(client_for(None), "ali", "not the password")
    assert r.status_code == 401 and "Wrong username or password" in r.text
    assert q(db_path, "SELECT COUNT(*) FROM audit_log WHERE action = 'LOGIN_FAILED'")[0][0] == 1


def test_unknown_user_gets_the_same_message(web):
    r = login(client_for(None), "nobody", PASSWORD)
    assert r.status_code == 401 and "Wrong username or password" in r.text


def test_five_failures_lock_the_account_even_with_the_right_password(web):
    c = client_for(None)
    for _ in range(auth.LOCKOUT_ATTEMPTS):
        login(c, "ali", "not the password")
    r = login(c, "ali", PASSWORD)
    assert r.status_code == 401 and "Too many failed attempts" in r.text


def test_login_form_without_csrf_is_refused(web):
    r = client_for(None).post("/login", data={"username": "ali", "password": PASSWORD, "csrf": "x"})
    assert r.status_code == 403


def test_logout_ends_the_session(web):
    c = client_for("ali")
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/dashboard").text).group(1)
    cookie = c.cookies.get(auth.COOKIE_NAME)
    c.post("/logout", data={"csrf": token})
    other = client_for(None)
    other.cookies.set(auth.COOKIE_NAME, cookie)         # replaying the old cookie
    assert other.get("/dashboard").status_code == 303


# ---------------------------------------------------------------- permissions
@pytest.mark.parametrize("path", ["/dashboard", "/review", "/review?status=ALL", "/cleared", "/audit"])
def test_viewer_can_see_every_page(web, path):
    assert client_for("sara").get(path).status_code == 200


def test_viewer_sees_no_action_forms(web):
    page = client_for("sara").get(f"/review/{web['MZN-A']}").text
    assert "VIEWER access" in page and 'action="/review/' not in page


@pytest.mark.parametrize("action, extra", [("clear", {"col_no": "COL-10037"}), ("reject", {}),
                                            ("reversal", {})])
def test_viewer_cannot_act(web, db_path, action, extra):
    c = client_for("sara")
    rid = web["ABL-RET"] if action == "reversal" else web["MZN-A"]
    r = c.post(f"/review/{rid}/{action}", data={"csrf": csrf_of(c, rid), "comment": "try", **extra})
    assert r.status_code == 403 and "Only an APPROVER" in r.text
    assert review_status(db_path, rid) == "OPEN" and manual_audits(db_path) == []


def test_action_without_login_changes_nothing(web, db_path):
    r = client_for(None).post(f"/review/{web['MZN-A']}/clear",
                              data={"csrf": "x", "col_no": "COL-10037", "comment": "c"})
    assert r.status_code == 303 and status(db_path, "COL-10037") == "REMITTED"


@pytest.mark.parametrize("token", ["", "wrong-token"])
def test_action_with_bad_csrf_token_changes_nothing(web, db_path, token):
    r = client_for("ali").post(f"/review/{web['MZN-A']}/clear",
                               data={"csrf": token, "col_no": "COL-10037", "comment": "ok"})
    assert r.status_code == 403 and "Security check failed" in r.text
    assert status(db_path, "COL-10037") == "REMITTED" and review_status(db_path, web["MZN-A"]) == "OPEN"


def test_another_users_csrf_token_is_refused(web, db_path):
    viewer_token = csrf_of(client_for("sara"), web["MZN-A"])
    r = client_for("ali").post(f"/review/{web['MZN-A']}/clear",
                               data={"csrf": viewer_token, "col_no": "COL-10037", "comment": "ok"})
    assert r.status_code == 403


# ---------------------------------------------------------------- clear against record
def test_clear_against_record(web, db_path):
    c = client_for("ali")
    rid = web["MZN-A"]
    r = c.post(f"/review/{rid}/clear", data={"csrf": csrf_of(c, rid), "col_no": "COL-10037",
                                             "comment": "Dealer confirmed deposit slip"})
    assert r.status_code == 303
    row = q(db_path, "SELECT status, cleared_by, matched_bank, matched_txn_id FROM collections "
                     "WHERE col_no = 'COL-10037'")[0]
    assert tuple(row) == ("CLEARED", "ali", "MEEZAN", "MZN-A")
    rq = q(db_path, "SELECT status, resolution, resolved_by, resolved_col_no, resolution_note "
                    "FROM review_queue WHERE review_id = :r", r=rid)[0]
    assert tuple(rq) == ("RESOLVED", "CLEARED_MANUALLY", "ali", "COL-10037", "Dealer confirmed deposit slip")
    assert q(db_path, "SELECT match_status FROM bank_txns WHERE txn_id = 'MZN-A'")[0][0] == "CLEARED"
    a = q(db_path, "SELECT actor, col_no, reason, raw_message FROM audit_log WHERE action = 'MANUAL_CLEAR'")
    assert len(a) == 1 and tuple(a[0])[:3] == ("ali", "COL-10037", "Dealer confirmed deposit slip")
    assert a[0][3]                                                      # raw bank message kept
    assert "COL-10037 cleared" in c.get(r.headers["location"]).text


@pytest.mark.parametrize("comment", ["", "   "])
def test_clear_needs_a_comment(web, db_path, comment):
    c = client_for("ali")
    rid = web["MZN-A"]
    r = c.post(f"/review/{rid}/clear", data={"csrf": csrf_of(c, rid), "col_no": "COL-10037",
                                             "comment": comment})
    assert r.status_code == 400 and "comment is required" in r.text
    assert status(db_path, "COL-10037") == "REMITTED" and review_status(db_path, rid) == "OPEN"


def test_clear_against_a_record_with_a_different_amount_is_refused(web, db_path):
    c = client_for("ali")
    rid = web["MZN-A"]
    r = c.post(f"/review/{rid}/clear", data={"csrf": csrf_of(c, rid), "col_no": "COL-10039",
                                             "comment": "wrong record"})
    assert r.status_code == 409 and "exactly this amount" in r.text
    assert status(db_path, "COL-10039") == "REMITTED" and review_status(db_path, rid) == "OPEN"


def test_wrong_amount_item_offers_no_record_to_clear(web):
    page = client_for("ali").get(f"/review/{web['HBL-W']}").text
    assert "can't be cleared here" in page and f'action="/review/{web['HBL-W']}/clear"' not in page


def test_a_record_cleared_by_one_item_cannot_be_cleared_by_another(web, db_path):
    c = client_for("ali")
    a, b = web["MZN-A"], web["MZN-B"]
    c.post(f"/review/{a}/clear", data={"csrf": csrf_of(c, a), "col_no": "COL-10037", "comment": "A"})
    assert "COL-10037" not in re.findall(r'value="(COL-\d+)"', c.get(f"/review/{b}").text)
    r = c.post(f"/review/{b}/clear", data={"csrf": csrf_of(c, b), "col_no": "COL-10037", "comment": "B"})
    assert r.status_code == 409 and review_status(db_path, b) == "OPEN"
    r = c.post(f"/review/{b}/clear", data={"csrf": csrf_of(c, b), "col_no": "COL-10038", "comment": "B"})
    assert r.status_code == 303 and status(db_path, "COL-10038") == "CLEARED"


def test_returned_cheque_item_cannot_be_cleared(web, db_path):
    c = client_for("ali")
    rid = web["HBL-RET"]
    r = c.post(f"/review/{rid}/clear", data={"csrf": csrf_of(c, rid), "col_no": "COL-10016",
                                             "comment": "no"})
    assert r.status_code == 409 and status(db_path, "COL-10016") == "REMITTED"
    assert review_status(db_path, rid) == "OPEN"


# ---------------------------------------------------------------- double submit
def test_double_submit_clears_once(web, db_path):
    c = client_for("ali")
    rid = web["MZN-A"]
    form = {"csrf": csrf_of(c, rid), "col_no": "COL-10037", "comment": "first"}
    assert c.post(f"/review/{rid}/clear", data=form).status_code == 303
    r = c.post(f"/review/{rid}/clear", data=form)                       # the second click
    assert r.status_code == 409 and "Already resolved by ali" in r.text
    assert len(manual_audits(db_path)) == 1


def test_double_submit_of_different_actions_only_first_wins(web, db_path):
    c = client_for("ali")
    rid = web["MZN-A"]
    token = csrf_of(c, rid)
    assert c.post(f"/review/{rid}/reject", data={"csrf": token, "comment": "not ours"}).status_code == 303
    r = c.post(f"/review/{rid}/clear", data={"csrf": token, "col_no": "COL-10037", "comment": "x"})
    assert r.status_code == 409 and status(db_path, "COL-10037") == "REMITTED"


def test_simultaneous_submits_from_two_approvers_clear_once(web, db_path):
    rid = web["MZN-A"]
    users = [review.User("ali", "Ali Khan", "APPROVER"), review.User("zara", "Zara", "APPROVER")]
    results, start = [], threading.Barrier(len(users) * 3)

    def go(u, col):
        start.wait()
        try:
            results.append(("ok", review.clear_against(rid, col, "simultaneous", u)))
        except review.ActionError as exc:
            results.append(("refused", exc.status))
        except sqlite3.OperationalError:
            results.append(("busy", None))

    threads = [threading.Thread(target=go, args=(u, col)) for u in users
               for col in ("COL-10037", "COL-10038", "COL-10037")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for r in results if r[0] == "ok") == 1
    assert q(db_path, "SELECT COUNT(*) FROM collections WHERE status = 'CLEARED' "
                      "AND col_no IN ('COL-10037','COL-10038')")[0][0] == 1
    assert len(manual_audits(db_path)) == 1


def test_resolved_item_shows_no_actions(web):
    c = client_for("ali")
    rid = web["MZN-A"]
    c.post(f"/review/{rid}/reject", data={"csrf": csrf_of(c, rid), "comment": "not ours"})
    page = c.get(f"/review/{rid}").text
    assert "Resolved as" in page and "REJECTED_NOT_OURS" in page and 'action="/review' not in page


# ---------------------------------------------------------------- reject / not ours
def test_reject_not_ours(web, db_path):
    c = client_for("ali")
    rid = web["HBL-W"]
    r = c.post(f"/review/{rid}/reject", data={"csrf": csrf_of(c, rid), "comment": "Refund from supplier"})
    assert r.status_code == 303
    rq = q(db_path, "SELECT status, resolution, resolution_note FROM review_queue WHERE review_id = :r", r=rid)[0]
    assert tuple(rq) == ("RESOLVED", "REJECTED_NOT_OURS", "Refund from supplier")
    assert q(db_path, "SELECT match_status FROM bank_txns WHERE txn_id = 'HBL-W'")[0][0] == "IGNORED"
    assert [r[0] for r in manual_audits(db_path)] == ["MANUAL_REJECT"]


def test_reject_needs_a_comment(web, db_path):
    c = client_for("ali")
    rid = web["HBL-W"]
    r = c.post(f"/review/{rid}/reject", data={"csrf": csrf_of(c, rid), "comment": ""})
    assert r.status_code == 400 and review_status(db_path, rid) == "OPEN"


# ---------------------------------------------------------------- reversal handled
def test_reversal_handled_after_clearing_keeps_the_record_cleared(web, db_path):
    c = client_for("ali")
    rid = web["ABL-RET"]
    assert status(db_path, "COL-10001") == "CLEARED"
    r = c.post(f"/review/{rid}/reversal", data={"csrf": csrf_of(c, rid), "comment": "Reversed in EBS, ref R-77"})
    assert r.status_code == 303
    assert status(db_path, "COL-10001") == "CLEARED"     # only "Record reversed in Oracle" reverses
    rq = q(db_path, "SELECT resolution FROM review_queue WHERE review_id = :r", r=rid)[0][0]
    assert rq == "REVERSAL_HANDLED"
    a = q(db_path, "SELECT actor, col_no, reason FROM audit_log WHERE action = 'REVERSAL_HANDLED'")
    assert tuple(a[0]) == ("ali", "COL-10001", "Reversed in EBS, ref R-77")


def test_reversal_handled_for_a_remitted_record_keeps_its_status(web, db_path):
    c = client_for("ali")
    rid = web["HBL-RET"]
    r = c.post(f"/review/{rid}/reversal", data={"csrf": csrf_of(c, rid), "comment": "Cheque bounced"})
    assert r.status_code == 303 and status(db_path, "COL-10016") == "REMITTED"


def test_reversal_handled_is_not_allowed_on_a_credit(web, db_path):
    c = client_for("ali")
    rid = web["MZN-A"]
    r = c.post(f"/review/{rid}/reversal", data={"csrf": csrf_of(c, rid), "comment": "x"})
    assert r.status_code == 409 and review_status(db_path, rid) == "OPEN"


def test_reversal_needs_a_comment(web, db_path):
    c = client_for("ali")
    rid = web["ABL-RET"]
    r = c.post(f"/review/{rid}/reversal", data={"csrf": csrf_of(c, rid), "comment": " "})
    assert r.status_code == 400 and status(db_path, "COL-10001") == "CLEARED"


# ---------------------------------------------------------------- database rules still apply
def test_database_refuses_resolving_without_a_comment(web, db_path):
    conn = db.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE review_queue SET status = 'RESOLVED', resolution = 'REJECTED_NOT_OURS', "
                         "resolved_by = 'x', resolved_at = 'x', resolution_note = '  ' "
                         "WHERE review_id = :r", {"r": web["HBL-W"]})
    finally:
        conn.close()


def test_database_refuses_manual_clear_without_a_record(web, db_path):
    conn = db.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE review_queue SET status = 'RESOLVED', resolution = 'CLEARED_MANUALLY', "
                         "resolved_by = 'x', resolved_at = 'x', resolution_note = 'n' "
                         "WHERE review_id = :r", {"r": web["HBL-W"]})
    finally:
        conn.close()


def test_failed_manual_clear_rolls_back_the_claim(web, db_path, monkeypatch):
    """If anything fails after the item is claimed, the claim is undone too."""
    monkeypatch.setattr(db, "set_bank_txn_match", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        review.clear_against(web["MZN-A"], "COL-10037", "x", review.User("ali", "Ali", "APPROVER"))
    assert review_status(db_path, web["MZN-A"]) == "OPEN" and status(db_path, "COL-10037") == "REMITTED"


# ---------------------------------------------------------------- pages
def test_queue_lists_high_priority_first(web):
    page = client_for("sara").get("/review").text
    reasons = re.findall(r'href="/review/\d+">([A-Z_]+)</a>', page)
    assert reasons[0] == "CHEQUE_RETURNED_AFTER_CLEARING"
    assert set(reasons[1:]) >= {"MULTIPLE_MATCHES", "NO_MATCH", "CHEQUE_RETURNED"}


def test_item_page_shows_transaction_and_candidates_side_by_side(web):
    page = client_for("sara").get(f"/review/{web['MZN-A']}").text
    assert "Bank transaction" in page and "MZN-A" in page and "250,000.00" in page
    assert "COL-10037" in page and "COL-10038" in page


def test_dashboard_shows_todays_totals(web, bank_secrets):
    c = client_for("sara")
    c.post("/webhooks/abl", content=b"{}", headers={"X-Timestamp": "1", "X-Signature": "00"})  # rejected
    page = c.get("/dashboard").text
    tiles = dict((label.strip(), int(n)) for n, label in
                 re.findall(r'<span class="num">(\d+)</span>([a-z ]+)', page))
    assert tiles["cleared automatically"] == 1          # ABL-OK
    assert tiles["sent to review"] == 5
    assert tiles["rejected calls"] == 1
    assert tiles["open review items"] == 5


def test_cleared_search(web):
    c = client_for("sara")
    row = "<td><b>COL-10001</b></td>"
    assert row in c.get("/cleared?col_no=COL-10001").text
    assert row in c.get("/cleared?amount=750,000.00").text
    assert row in c.get("/cleared?txn_id=ABL-OK").text
    assert row not in c.get("/cleared?amount=1.00").text


def test_audit_search_by_amount_and_txn(web):
    c = client_for("sara")
    page = c.get("/audit?amount=350001.00").text
    assert "HBL-W" in page and "MZN-A" not in page
    assert "ABL-RET" in c.get("/audit?txn_id=ABL-RET").text
    assert "Amount must look like" in c.get("/audit?amount=abc").text


def test_bank_text_is_escaped_not_executed(web, db_path):
    conn = db.connect(db_path)
    try:
        t = txn("UBL", "2002002001", "CD", "1.00", "2026-12-14", txn_id="XSS-1")
        process_bank_txn(conn, t.__class__(**{**t.__dict__, "narration": "<script>alert(1)</script>"}))
        rid = db.list_reviews(conn)[-1]["review_id"]
    finally:
        conn.close()
    page = client_for("sara").get(f"/review/{rid}").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


def test_security_headers(web):
    r = client_for("sara").get("/dashboard")
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    cookie = client_for(None).get("/login").headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie


# ---------------------------------------------------------------- create-user command
def run_manage(db_path, *args, stdin=""):
    import os
    env = {**os.environ, "SQLITE_PATH": str(db_path)}
    return subprocess.run([sys.executable, "-m", "app.manage", *args], input=stdin, text=True,
                          capture_output=True, cwd=MATCHER_DIR, env=env)


def test_create_user_command(db_path):
    r = run_manage(db_path, "create-user", "fatima", "--role", "APPROVER", "--name", "Fatima Ali",
                   stdin="a long enough password\n")
    assert r.returncode == 0, r.stderr
    row = q(db_path, "SELECT role, full_name, password_hash FROM users WHERE username = 'fatima'")[0]
    assert row[0] == "APPROVER" and row[1] == "Fatima Ali"
    assert row[2].startswith("scrypt$") and "a long enough password" not in row[2]


def test_create_user_refuses_short_password_bad_role_and_duplicates(db_path):
    assert run_manage(db_path, "create-user", "omar", "--role", "VIEWER", "--name", "O",
                      stdin="short\n").returncode == 2
    assert run_manage(db_path, "create-user", "omar", "--role", "ADMIN", "--name", "O",
                      stdin="a long enough password\n").returncode == 2
    assert run_manage(db_path, "create-user", "omar", "--role", "VIEWER", "--name", "O",
                      stdin="a long enough password\n").returncode == 0
    assert run_manage(db_path, "create-user", "omar", "--role", "VIEWER", "--name", "O",
                      stdin="a long enough password\n").returncode == 1


def test_reset_db_keeps_users(db_path):
    run_manage(db_path, "create-user", "omar", "--role", "VIEWER", "--name", "O",
               stdin="a long enough password\n")
    stats = db.reset_database(db_path)
    assert stats["users_kept"] == 1
    assert q(db_path, "SELECT username FROM users")[0][0] == "omar"


def test_set_password_command(web, db_path):
    c = client_for("ali")
    assert c.get("/dashboard").status_code == 200
    r = run_manage(db_path, "set-password", "ali", stdin="a brand new password\n")
    assert r.returncode == 0, r.stderr
    assert c.get("/dashboard").status_code == 303            # logged out everywhere
    assert login(client_for(None), "ali", PASSWORD).status_code == 401
    assert login(client_for(None), "ali", "a brand new password").status_code == 303
    assert q(db_path, "SELECT COUNT(*) FROM audit_log WHERE action = 'PASSWORD_CHANGED' "
                      "AND reason LIKE 'Password changed for user ali;%'")[0][0] == 1


def test_set_password_refuses_short_password_and_unknown_user(web, db_path):
    before = q(db_path, "SELECT password_hash FROM users WHERE username = 'ali'")[0][0]
    assert run_manage(db_path, "set-password", "ali", stdin="short\n").returncode == 2
    assert run_manage(db_path, "set-password", "nobody", stdin="a long enough password\n").returncode == 1
    assert q(db_path, "SELECT password_hash FROM users WHERE username = 'ali'")[0][0] == before



# ---------------------------------------------------------------- temporary passwords
def temp_password(result) -> str:
    return re.search(r"[Tt]emporary password(?: for \S+)?: (\S+)", result.stdout).group(1)


def test_create_user_with_temporary_password_must_change_it(db_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(db_path))
    r = run_manage(db_path, "create-user", "zara", "--role", "APPROVER", "--name", "Zara", "--temporary")
    assert r.returncode == 0, r.stderr
    temp = temp_password(r)
    assert len(temp) == 19 and q(db_path, "SELECT must_change_password FROM users WHERE username='zara'")[0][0] == 1

    c = client_for(None)
    r = login(c, "zara", temp)
    assert r.status_code == 303 and r.headers["location"] == "/change-password"
    for path in ("/dashboard", "/review", "/cleared", "/audit", "/reconciliation"):   # every page blocked
        assert c.get(path).headers["location"] == "/login", path
    assert c.get("/login").headers["location"] == "/change-password"
    page = c.get("/change-password").text
    assert "temporary password" in page and 'href="/review"' not in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)

    def change(cur, new, rep, tok=token):
        return c.post("/change-password", data={"csrf": tok, "current": cur, "new": new, "repeat": rep})
    assert change("wrong password", "my own password 1", "my own password 1").status_code == 400
    assert change(temp, "my own password 1", "different password").status_code == 400
    assert change(temp, "short", "short").status_code == 400
    assert change(temp, temp, temp).status_code == 400
    assert change(temp, "my own password 1", "my own password 1", tok="bad").status_code == 403
    assert q(db_path, "SELECT must_change_password FROM users WHERE username='zara'")[0][0] == 1

    r = change(temp, "my own password 1", "my own password 1")
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"
    assert c.get("/dashboard").status_code == 200                       # same session, now allowed
    assert q(db_path, "SELECT must_change_password FROM users WHERE username='zara'")[0][0] == 0
    assert login(client_for(None), "zara", temp).status_code == 401
    assert login(client_for(None), "zara", "my own password 1").status_code == 303
    assert q(db_path, "SELECT COUNT(*) FROM audit_log WHERE action = 'PASSWORD_CHANGED' AND actor = 'zara'")[0][0] == 1


def test_temporary_password_user_cannot_act_on_items(web, db_path):
    r = run_manage(db_path, "set-password", "ali", "--temporary")
    c = client_for(None)
    assert login(c, "ali", temp_password(r)).status_code == 303
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/change-password").text).group(1)
    rid = web["MZN-A"]
    r = c.post(f"/review/{rid}/clear", data={"csrf": token, "col_no": "COL-10037", "comment": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert status(db_path, "COL-10037") == "REMITTED"


def test_set_password_temporary_logs_user_out(web, db_path):
    c = client_for("ali")
    r = run_manage(db_path, "set-password", "ali", "--temporary")
    assert r.returncode == 0 and "Temporary password for ali" in r.stdout
    assert c.get("/dashboard").status_code == 303
    assert login(client_for(None), "ali", PASSWORD).status_code == 401


def test_change_own_password_ends_other_sessions(web, db_path):
    a, b = client_for("ali"), client_for("ali")
    token = re.search(r'name="csrf" value="([^"]+)"', a.get("/change-password").text).group(1)
    r = a.post("/change-password", data={"csrf": token, "current": PASSWORD,
                                         "new": "another good password", "repeat": "another good password"})
    assert r.status_code == 303
    assert a.get("/dashboard").status_code == 200 and b.get("/dashboard").status_code == 303


def test_reset_db_keeps_the_must_change_flag(db_path):
    run_manage(db_path, "create-user", "zara", "--role", "VIEWER", "--name", "Z", "--temporary")
    db.reset_database(db_path)
    assert q(db_path, "SELECT must_change_password FROM users WHERE username='zara'")[0][0] == 1
