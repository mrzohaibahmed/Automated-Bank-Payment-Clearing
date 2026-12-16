"""The MySQL test page (app/testpage.py): who may open it, and a full send through the real webhook
with the fake MySQL connection from test_mysql (the answer is read back from webhook_log)."""

import base64
import json
from datetime import date, datetime

import pymysql
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db_mysql, manage_mysql, testpage, webhooks

from test_mysql import MARKED, FakeConn, env, row  # noqa: F401  (env is a fixture)

PASSWORD = "correct-horse-battery-staple"


def basic(user: str, password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def conn(env, monkeypatch, bank_secrets):
    """Started on a fake test database that remembers webhook_log rows and answers them back."""
    c = FakeConn(dict(MARKED))

    def logged(params):
        inserts = [p for s, p in c.log if s.startswith("INSERT INTO webhook_log")]
        found = [p for p in inserts if p[8] == params[0]]
        if not found:
            return []
        p = found[-1]
        return [{"id": len(inserts), "received_at": None, "bank": p[0], "http_status": p[2],
                 "decision": p[3], "result_json": p[9]}]
    c.answers["WHERE body_sha256"] = logged
    monkeypatch.setattr(db_mysql, "_open", lambda s: c)
    db_mysql.start()
    monkeypatch.setattr(webhooks, "db", db_mysql)
    monkeypatch.setattr(webhooks, "DB_ERRORS", (pymysql.Error,))
    monkeypatch.setattr(webhooks, "listeners", [db_mysql.record_decision])
    monkeypatch.setattr(manage_mysql, "today", lambda: date(2026, 12, 16))
    return c


def app() -> FastAPI:
    a = FastAPI()
    a.include_router(webhooks.router)
    a.include_router(testpage.router)
    return a


def local(**kw) -> TestClient:
    return TestClient(app(), base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000), **kw)


def remote(**kw) -> TestClient:
    return TestClient(app(), base_url="https://rhombus.global", client=("203.0.113.9", 443), **kw)


# ------------------------------------------------------------ who may open it
def test_this_computer_opens_it_without_password(conn, monkeypatch):
    monkeypatch.delenv("TEST_PAGE_PASSWORD", raising=False)
    r = local(root_path="/collections").get("/test")
    assert r.status_code == 200 and "MySQL TEST database" in r.text
    assert 'src="/collections/test/test.js"' in r.text and 'data-base="/collections"' in r.text
    assert "default-src 'none'" in r.headers["content-security-policy"]


def test_from_outside_without_a_password_set_it_is_404(conn, monkeypatch):
    monkeypatch.delenv("TEST_PAGE_PASSWORD", raising=False)
    for path in ("/test", "/test/api/receipts", "/test/test.js"):
        assert remote().get(path).status_code == 404


def test_a_short_password_does_not_open_it(conn, monkeypatch):
    monkeypatch.setenv("TEST_PAGE_PASSWORD", "short")
    assert remote().get("/test", headers=basic("test", "short")).status_code == 404


def test_from_outside_it_asks_for_the_password(conn, monkeypatch):
    monkeypatch.setenv("TEST_PAGE_PASSWORD", PASSWORD)
    r = remote().get("/test")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    assert remote().get("/test", headers=basic("test", "wrong-password-xxxx")).status_code == 401
    assert remote().get("/test", headers=basic("admin", PASSWORD)).status_code == 401
    assert remote().get("/test", headers=basic("test", PASSWORD)).status_code == 200


def test_a_proxied_request_is_not_local(conn, monkeypatch):
    monkeypatch.delenv("TEST_PAGE_PASSWORD", raising=False)
    r = local().get("/test", headers={"CF-Connecting-IP": "198.51.100.7"})
    assert r.status_code == 404


def test_home_redirects_to_the_test_page(conn):
    r = local(root_path="/collections", follow_redirects=False).get("/")
    assert r.status_code == 303 and r.headers["location"] == "/collections/test"


def test_posts_need_json(conn):
    c = local()
    assert c.post("/test/api/sign", content=b"bank=ABL",
                  headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 415
    assert c.post("/test/api/reset", content=b"x", headers={"Content-Type": "text/plain"}).status_code == 415


# ------------------------------------------------------------ sending through the real webhook
def send(c: TestClient, **form) -> tuple[dict, dict]:
    signed = c.post("/test/api/sign", json={"bank": "ABL", "use_id": 11268, "value_date": "2026-12-16", **form})
    assert signed.status_code == 200, signed.text
    p = signed.json()
    c.post("/" + p["path"], content=p["body"].encode(), headers=p["headers"])
    result = c.get(f"/test/api/result/{p['ref']}")
    assert result.status_code == 200, result.text
    return p, result.json()


def test_clean_match_clears_and_is_read_back(conn):
    conn.answers.update({
        "h.status IN": [row(900001, "1250000.00", cheque="10000001")],
        "FOR UPDATE": [{"receipt_number": "2099001", "amount": row(1, "1250000.00")["amount"],
                        "status": "REMITTED", "cash_receipt_history_id": 5, "pay_from_customer": 9200001,
                        "customer_site_use_id": 9300001, "account_code_combination_id": 4001}],
        "UPDATE ar_cash_receipt_history_all": (1, None),
        "INSERT INTO ar_cash_receipt_history_all": (1, 77),
        "INSERT INTO ar_distributions_all": (1, 900),
        "SELECT cash_receipt_history_id, status": [{"cash_receipt_history_id": 77, "status": "CLEARED"}],
        "SELECT source_type": [{"source_type": "CASH", "amount_dr": row(1, "1250000.00")["amount"],
                                "amount_cr": None},
                               {"source_type": "REMITTANCE", "amount_dr": None,
                                "amount_cr": row(1, "1250000.00")["amount"]}],
    })
    p, d = send(local(), amount="1250000.00", cheque_no="10000001", scenario="clean")
    assert p["sent"]["account"] == "9000000001" and p["path"] == "webhooks/abl"
    assert (d["http_status"], d["decision"], d["status_before"], d["status_after"]) == \
        (200, "cleared", "REMITTED", "CLEARED")
    assert [c["state"] for c in d["checks"]] == ["pass"] * 6
    assert d["flow"]["database"]["note"].startswith("receipt set to CLEARED")


def test_bad_signature_is_shown_as_401(conn):
    _, d = send(local(), amount="1250000.00", cheque_no="10000001", scenario="bad_signature")
    assert d["http_status"] == 401 and d["checks"][0]["state"] == "fail"
    assert d["flow"]["matcher"]["state"] == "fail" and d["flow"]["database"]["state"] == "skip"


def test_unknown_account_never_reads_receipts(conn):
    _, d = send(local(), amount="500.00", scenario="unknown_account")
    assert d["decision"] == "no_match" and not conn.sql("h.status IN")


def test_duplicate_scenario_repeats_a_cleared_receipt(conn):
    conn.answers["1 = 1 ORDER BY"] = [{**row(900003, "300000.00", status="CLEARED", cheque="10000003"),
                                       "customer_name": "Test Dealer ABL", "customer_account": "D1000"}]
    conn.answers["h.status IN"] = [row(900003, "300000.00", status="CLEARED", cheque="10000003")]
    p, d = send(local(), scenario="duplicate")
    assert p["form"]["amount"] == "300000.00" and p["form"]["cheque_no"] == "10000003"
    assert d["decision"] == "duplicate"


def test_sign_refuses_bad_input(conn):
    c = local()
    r = c.post("/test/api/sign", json={"bank": "ABL", "use_id": 11272, "amount": "5.00",
                                       "value_date": "2026-12-16"})
    assert r.status_code == 400 and "not one of ABL's accounts" in r.json()["error"]
    r = c.post("/test/api/sign", json={"bank": "ABL", "use_id": 11268, "amount": "abc",
                                       "value_date": "2026-12-16"})
    assert r.status_code == 400 and "not an amount" in r.json()["error"]


def test_result_of_an_unknown_request(conn):
    c = local()
    assert c.get("/test/api/result/" + "0" * 64).status_code == 404
    assert c.get("/test/api/result/not-a-hash").status_code == 400


def test_reset_reseeds(conn, monkeypatch):
    called = []
    monkeypatch.setattr(manage_mysql, "seed_receipts",
                        lambda reset: called.append(reset) or (date(2026, 12, 16), [1, 2, 3]))
    r = local().post("/test/api/reset", json={})
    assert r.json() == {"added": 3, "date": "2026-12-16"} and called == [True]


def test_receipts_and_log_lists(conn):
    conn.answers["1 = 1 ORDER BY"] = [{**row(900001, "1250000.00", cheque="10000001"),
                                       "customer_name": "Test Dealer ABL", "customer_account": "D1000"}]
    conn.answers["FROM webhook_log ORDER BY id DESC"] = [{"id": 1, "received_at": None, "bank": "ABL",
                                                          "txn_id": "T1", "http_status": 200,
                                                          "decision": "cleared", "cash_receipt_id": 900001,
                                                          "receipt_number": "TS900001", "reason": "ok"}]
    c = local()
    rec = c.get("/test/api/receipts").json()
    assert rec["remitted"] == 1 and rec["receipts"][0]["bank"] == "ABL"
    assert rec["receipts"][0]["account"] == "9000000001"
    assert c.get("/test/api/log").json()["entries"][0]["decision"] == "cleared"
    conn.answers["FROM ar_cash_receipt_history_all WHERE"] = [
        {"cash_receipt_history_id": 5, "status": "REMITTED", "current_record_flag": None,
         "trx_date": datetime(2026, 12, 16), "gl_date": datetime(2026, 12, 16), "amount": row(1, "1.00")["amount"],
         "created_by": 5001, "creation_date": datetime(2026, 12, 16, 9, 30, 5)},
        {"cash_receipt_history_id": 6, "status": "CLEARED", "current_record_flag": "Y",
         "trx_date": datetime(2026, 12, 17), "gl_date": datetime(2026, 12, 17), "amount": row(1, "1.00")["amount"],
         "created_by": 5002, "creation_date": datetime(2026, 12, 17, 11, 0, 0)}]
    conn.answers["FROM ar_distributions_all d"] = [
        {"line_id": 9, "cash_receipt_history_id": 6, "source_type": "CASH", "amount_dr": row(1, "1.00")["amount"],
         "amount_cr": None, "code_combination_id": 4002}]
    d = c.get("/test/api/receipt/900001").json()
    assert d["found"] and [h["status"] for h in d["history"]] == ["REMITTED", "CLEARED"]
    assert d["history"][1]["trx_date"] == "2026-12-17" and d["history"][1]["by"] == "5002 matcher"
    assert d["history"][0]["by"] == "5001 cashier (seed)" and d["history"][0]["creation_date"] == "2026-12-16 09:30:05"
    assert d["distributions"][0]["amount_dr"] == "1.00"
    assert json.dumps(d)          # everything is plain JSON
