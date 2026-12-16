"""The demo page (GET /demo) with NO database.

Oracle is played by a fake connection that answers the real SQL of db.py (so the page's
reads are exercised as written) and records every statement: the demo must only SELECT,
never commit, and clear only through the normal webhook path.
"""

import json
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app import adapters, db, demo, webhooks
from app.config import BANK_SLUGS
from app.main import app

ENV = {"ORA_USER": "apc_read", "ORA_PASSWORD": "pw-not-shown", "ORA_DSN": "host:1521/EBSTEST",
       "ORA_TEST_DB_NAME": "ebstest", "ORA_TEST_SERVER_HOST": "kccltest", "EBS_SCHEMA": "",
       "EBS_ORG_ID": "", "ALLOW_EBS_WRITE": "", "ORA_CLIENT_LIB": "",
       "BANK_ACCOUNTS": "ABL:1001-001-001:11268, MCB:0987654321:11272",
       "ORA_CLEAR_USER": "", "ORA_CLEAR_PASSWORD": "", "EBS_USER_ID": "", "EBS_RESP_ID": "",
       "EBS_RESP_APPL_ID": "", "DEMO_ENABLED": "true"}


def rcpt(rid, amount, use_id, status, deposit, cheque=None, comments=None, number=None):
    return {"cash_receipt_id": Decimal(rid), "receipt_number": number or f"RN-{rid}",
            "amount": Decimal(amount), "currency_code": "PKR", "receipt_date": datetime(2026, 11, 1),
            "deposit_date": datetime.fromisoformat(deposit), "remit_bank_acct_use_id": Decimal(use_id),
            "cheque_no": cheque, "mode_of_receipt": None, "comments": comments, "status": status}


RECEIPTS = [
    rcpt(501, "100.00", 11268, "REMITTED", "2026-12-09", comments="[SFDC: a0X501]"),
    rcpt(502, "250000.00", 11272, "REMITTED", "2026-12-01", cheque="10045871"),
    rcpt(503, "999.00", 99999, "REMITTED", "2026-12-02"),                  # use id not configured
    rcpt(601, "300.00", 11268, "CLEARED", "2026-11-02", cheque="777001"),
    rcpt(11462846, "5000.00", 11268, "CLEARED", "2026-10-01", number="REF-1"),
]
HISTORY = {501: [(9001, "REMITTED", "Y")],
           11462846: [(8001, "REMITTED", "N"), (8002, "CLEARED", "Y")]}
DISTS = {11462846: [(8002, "CASH", "5000.00", None), (8002, "REMITTANCE", None, "5000.00")]}


class Cur:
    def __init__(self, ora):
        self.ora, self.result, self.description = ora, [], []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _set(self, rows):
        self.description = [(k.upper(),) for k in (rows[0] if rows else {"x": 0})]
        self.result = [tuple(r.values()) for r in rows]

    def execute(self, sql, binds=None):
        b = binds or {}
        self.ora.sql.append(sql)
        if self.ora.fail_on and self.ora.fail_on in sql:
            raise db.oracledb.DatabaseError("ORA-00942: table or view does not exist")
        rows = self.ora.receipts
        if "sys_context" in sql:
            self.result = [("EBSTEST", "EBSTEST", "KCCLTEST")]
        elif "COUNT(*)" in sql:
            rem = [r for r in rows if r["status"] == "REMITTED"]
            self.result = [(len(rem), sum(r["amount"] for r in rem))]
        elif "pay_from_customer" in sql:
            named = "hz_parties" in sql
            self._set([{"cash_receipt_id": r["cash_receipt_id"],
                        "customer": f"Customer {r['cash_receipt_id']}" if named else None,
                        "pay_from_customer": Decimal(7000)} for r in rows if r["status"] == "REMITTED"])
        elif "ar_distributions_all" in sql:
            self._set([{"line_id": i, "cash_receipt_history_id": Decimal(h), "source_type": t,
                        "amount_dr": dr and Decimal(dr), "amount_cr": cr and Decimal(cr),
                        "code_combination_id": Decimal(1234)}
                       for i, (h, t, dr, cr) in enumerate(DISTS.get(b["rid"], []))])
        elif "current_record_flag, trx_date" in sql:
            self._set([{"cash_receipt_history_id": Decimal(h), "status": st, "current_record_flag": f,
                        "trx_date": datetime(2026, 12, 1), "gl_date": datetime(2026, 12, 1),
                        "amount": Decimal("1")} for h, st, f in HISTORY.get(b["rid"], [])])
        elif "cr.cash_receipt_id = :rid" in sql:
            self._set([r for r in rows if r["cash_receipt_id"] == b["rid"]])
        elif "remit_bank_acct_use_id IN" in sql:
            uses = {v for k, v in b.items() if k.startswith("u")}
            self._set([r for r in rows if r["status"] == "CLEARED"
                       and int(r["remit_bank_acct_use_id"]) in uses][:1])
        elif "cr.amount = :amount" in sql:
            self._set([r for r in rows if int(r["remit_bank_acct_use_id"]) == b["use_id"]
                       and r["amount"] == b["amount"]])
        elif "h.status = :remitted" in sql:
            self._set([r for r in rows if r["status"] == "REMITTED"])
        else:
            raise AssertionError(f"unexpected SQL {sql}")

    def fetchone(self):
        return self.result[0]

    def fetchall(self):
        return self.result


class Oracle:
    """Fake EBS TEST. .sql: every statement run. .commits: must stay 0. .cleared: clear_in_ebs calls."""

    def __init__(self, monkeypatch, settings, receipts=None):
        self.sql, self.commits, self.cleared, self.fail_on = [], 0, [], None
        self.receipts = list(RECEIPTS if receipts is None else receipts)
        outer = self

        class Conn:
            def cursor(self):
                return Cur(outer)

            def commit(self):
                outer.commits += 1

            def rollback(self):
                pass

        @contextmanager
        def connection(kind="read"):
            assert kind == "read", "the demo must only use the read connection"
            yield Conn()

        def clear(rid, value_date, amount):
            self.cleared.append((rid, value_date, amount))
            return {"cash_receipt_id": rid, "receipt_number": f"RN-{rid}", "status_before": "REMITTED",
                    "status_after": "CLEARED"}
        monkeypatch.setattr(db, "current_settings", lambda: settings)
        monkeypatch.setattr(db, "connection", connection)
        monkeypatch.setattr(db, "clear_in_ebs", clear)


@pytest.fixture
def env(monkeypatch, bank_secrets):
    def set_(**over):
        for k, v in {**ENV, **over}.items():
            monkeypatch.setenv(k, v)
    set_()
    demo.reset_session_log()
    yield set_
    demo.reset_session_log()


@pytest.fixture
def ora(env, monkeypatch):
    return Oracle(monkeypatch, db.settings())


def as_client(ip="127.0.0.1", host="127.0.0.1:8000"):
    """The app (no startup, so no Oracle connection) as seen from client `ip` via Host `host`."""
    async def from_ip(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (ip, 50000)}
        await app(scope, receive, send)
    return TestClient(from_ip, base_url=f"http://{host}")


@pytest.fixture
def web():
    return as_client()


def send(web, **form):
    """What the page's JS does: sign here, POST to the real webhook, fetch the result."""
    req = {"bank": "ABL", "use_id": 11268, "amount": "100.00", "cheque_no": "",
           "value_date": "2026-12-09", "scenario": "clean", **form}
    signed = web.post("/demo/api/sign", json=req)
    assert signed.status_code == 200, signed.text
    p = signed.json()
    hook = web.post(p["url"], content=p["body"].encode("utf-8"), headers=p["headers"])
    result = web.get(f"/demo/api/result/{p['txn_id']}").json()
    return p, hook, result


def states(result):
    return {c["check"]: c["state"] for c in result["checks"]}


def assert_demo_only_read(ora):
    assert ora.sql and all(s.lstrip().upper().startswith("SELECT") for s in ora.sql)
    assert not any(w in s.upper() for s in ora.sql
                   for w in ("INSERT ", "UPDATE ", "DELETE ", "MERGE ", "BEGIN", "FOR UPDATE"))
    assert ora.commits == 0


# ================================================================ off unless DEMO_ENABLED=true
PATHS = ["/demo", "/demo/demo.js", "/demo/demo.css", "/demo/api/remitted", "/demo/api/log",
         "/demo/api/oracle/501", "/demo/api/result/DEMO-1"]


@pytest.mark.parametrize("value", [None, "", "false", "1", "yes", "on", "truthy"])
def test_every_demo_path_is_404_unless_demo_enabled_is_true(ora, monkeypatch, web, value):
    if value is None:
        monkeypatch.delenv("DEMO_ENABLED", raising=False)
    else:
        monkeypatch.setenv("DEMO_ENABLED", value)
    for path in PATHS:
        assert web.get(path).status_code == 404, path
    assert web.post("/demo/api/sign", json={"bank": "ABL"}).status_code == 404
    assert ora.sql == []                                   # Oracle not even asked


@pytest.mark.parametrize("value", ["true", "TRUE", " true "])
def test_demo_enabled_true_turns_it_on(ora, monkeypatch, web, value):
    monkeypatch.setenv("DEMO_ENABLED", value)
    assert web.get("/demo").status_code == 200


@pytest.mark.parametrize("ip, host", [("10.0.0.5", "127.0.0.1:8000"),        # another computer
                                      ("testclient", "127.0.0.1:8000"),
                                      ("127.0.0.1", "evil.example:8000"),     # DNS rebinding
                                      ("127.0.0.1", "192.168.1.10:8000")])
def test_demo_is_404_except_from_this_computer(ora, ip, host):
    c = as_client(ip, host)
    for path in PATHS:
        assert c.get(path).status_code == 404, path
    assert c.post("/demo/api/sign", json={"bank": "ABL"}).status_code == 404


@pytest.mark.parametrize("header", ["X-Forwarded-For", "Forwarded", "X-Forwarded-Host", "X-Real-IP"])
def test_demo_is_404_through_a_reverse_proxy_on_this_computer(ora, header):
    """A proxy on the same server connects from loopback and may pass Host: 127.0.0.1."""
    c = as_client("127.0.0.1", "127.0.0.1:8000")
    h = {header: "for=203.0.113.9" if header == "Forwarded" else "203.0.113.9"}
    for path in PATHS:
        assert c.get(path, headers=h).status_code == 404, path
    assert c.post("/demo/api/sign", json={"bank": "ABL"}, headers=h).status_code == 404
    assert c.get("/demo").status_code == 200                # same client, no proxy header


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1"])
def test_loopback_host_names_are_accepted(ora, host):
    assert as_client("127.0.0.1", host).get("/demo").status_code == 200
    assert as_client("::1", host).get("/demo").status_code == 200


@pytest.mark.parametrize("header, name", [("[::1]:8000", "::1"), ("[::1]", "::1"), ("LocalHost:80", "localhost"),
                                          ("127.0.0.1", "127.0.0.1"), ("evil.example", "evil.example")])
def test_host_header_name(header, name):
    assert demo._host_name(header) == name


def test_webhook_still_works_with_the_demo_off(ora, monkeypatch, web):
    p, _, _ = send(web)
    monkeypatch.setenv("DEMO_ENABLED", "false")
    r = web.post(p["url"], content=p["body"].encode(), headers=p["headers"])
    assert r.status_code == 200 and r.json()["decision"] == "would_clear"


# ================================================================ the page
def test_page_shows_mode_database_and_connection(ora, web):
    r = web.get("/demo")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    page = r.text
    assert "SHADOW" in page and "EBSTEST" in page and "KCCLTEST" in page and "Connected OK" in page
    for label in ("Bank", "Matcher", "Oracle EBS", "GL", "Salesforce"):
        assert f"<b>{label}</b>" in page
    for scenario in demo.SCENARIOS.values():
        assert scenario.replace("(", "").split()[0] in page
    assert str(demo.REFERENCE_RECEIPT_ID) in page
    assert "1001001001" not in page and "0987654321" not in page        # accounts masked
    assert "••••1001" in page and "••••4321" in page
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert "<script>" not in page                                       # no inline script
    assert_demo_only_read(ora)


def test_page_in_write_mode_says_so(env, monkeypatch, web):
    env(ALLOW_EBS_WRITE="true", ORA_CLEAR_USER="apps", ORA_CLEAR_PASSWORD="x", EBS_USER_ID="1110")
    Oracle(monkeypatch, db.settings())
    page = web.get("/demo").text
    assert "mode-WRITE" in page and "WILL clear" in page


def test_page_still_renders_when_oracle_is_not_connected(env, web):
    db.stop()
    r = web.get("/demo")
    assert r.status_code == 200 and "Not connected" in r.text
    assert web.get("/demo/api/remitted").status_code == 503


def test_page_escapes_what_it_shows(ora, monkeypatch, web):
    monkeypatch.setattr(db, "check_test_database",
                        lambda conn, s: ("<script>x</script>", "C", "H"))
    page = web.get("/demo").text
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page


def test_static_files_are_served(ora, web):
    js, css = web.get("/demo/demo.js"), web.get("/demo/demo.css")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
    assert "localStorage" not in js.text and "sessionStorage" not in js.text
    assert "innerHTML" not in js.text                                  # text only, never HTML
    assert "/webhooks/" not in js.text or "p.url" in js.text           # posts where the server said


# ================================================================ REMITTED list
def test_remitted_list_masks_accounts_and_totals(ora, web):
    r = web.get("/demo/api/remitted")
    assert r.status_code == 200
    body = r.json()
    assert (body["count"], body["total"]) == (3, "251099.00")
    assert body["configured"] == 2 and body["configured_total_text"] == "250,100.00"
    rows = {x["cash_receipt_id"]: x for x in body["receipts"]}
    assert set(rows) == {501, 502, 503}
    one = rows[501]
    assert (one["bank"], one["account"], one["amount"], one["use_id"]) == ("ABL", "••••1001", "100.00", 11268)
    assert one["customer"] == "Customer 501" and one["sfdc_id"] == "a0X501"
    assert one["days_waiting"] == (date.today() - date(2026, 12, 9)).days
    assert rows[502]["cheque_no"] == "10045871" and rows[502]["account"] == "••••4321"
    assert rows[503]["bank"] is None                              # not in BANK_ACCOUNTS
    assert "1001001001" not in r.text and "0987654321" not in r.text
    assert_demo_only_read(ora)


def test_customer_falls_back_without_hz_grants(ora, web):
    ora.fail_on = "hz_parties"
    rows = web.get("/demo/api/remitted").json()["receipts"]
    assert rows[0]["customer"] == "customer 7000"


@pytest.mark.parametrize("account, shown", [("1001001001", "••••1001"), ("12", "••••"), ("", "-"),
                                            ("PK36-ABCD-0000001234", "••••1234")])
def test_mask_keeps_only_the_last_4_digits(account, shown):
    assert demo.mask(account) == shown


# ================================================================ bank payloads
@pytest.mark.parametrize("bank", sorted(BANK_SLUGS.values()))
@pytest.mark.parametrize("cheque, returned", [(None, False), ("10045871", False), ("10045871", True)])
def test_payload_reads_back_through_the_banks_adapter(bank, cheque, returned):
    body = demo.build_payload(bank, txn_id="DEMO-1", account_no="1001001001",
                              amount=Decimal("1250000.50"), value_date=date(2026, 12, 9),
                              cheque_no=cheque, returned=returned)
    t = adapters.to_bank_txn(bank, body.encode())
    assert (t.bank, t.txn_id, t.account_no, t.amount, t.value_date, t.txn_type, t.currency) == \
        (bank, "DEMO-1", "1001001001", Decimal("1250000.50"), date(2026, 12, 9),
         "RETURN" if returned else "CREDIT", "PKR")
    if cheque:
        assert t.cheque_no == cheque


# ================================================================ sending: the scenarios
def test_clean_match_goes_through_the_real_webhook_and_changes_nothing(ora, web):
    p, hook, d = send(web)
    assert p["url"] == "/webhooks/abl"
    assert "1001001001" not in json.dumps(p["sent"]) and p["sent"]["account"] == "••••1001"
    assert hook.status_code == 200 and hook.json()["decision"] == "would_clear"
    assert set(hook.json()) == set(webhooks.PUBLIC_FIELDS)              # the bank's answer unchanged
    assert d["decision"] == "would_clear" and d["cash_receipt_id"] == 501
    assert (d["status_before"], d["status_after"]) == ("REMITTED", "REMITTED")
    assert states(d) == {"signature": "pass", "account": "pass", "exact amount": "pass",
                         "cheque": "skip", "date window": "pass", "status": "pass"}
    assert [r["cash_receipt_id"] for r in d["receipts_read"]] == [501] and d["candidate_ids"] == [501]
    assert d["flow"]["gl"]["state"] == "info" and "a0X501" in d["flow"]["salesforce"]["note"]
    assert ora.cleared == []
    assert_demo_only_read(ora)


def test_cheque_receipt_on_another_bank(ora, web):
    _, _, d = send(web, bank="MCB", use_id=11272, amount="250,000.00", cheque_no="10045871",
                   value_date="2026-12-02")
    assert d["decision"] == "would_clear" and d["cash_receipt_id"] == 502
    assert states(d)["cheque"] == "pass"


def test_wrong_amount_fails_the_amount_check(ora, web):
    p, hook, d = send(web, scenario="wrong_amount")
    assert p["sent"]["amount"] == "101.00"
    assert d["decision"] == "no_match"
    assert states(d)["exact amount"] == "fail" and states(d)["account"] == "pass"
    assert ora.cleared == []


def test_duplicate_repeats_an_already_cleared_receipt(ora, web):
    p, hook, d = send(web, scenario="duplicate", bank="", use_id=None, amount="")
    assert p["form"] == {"bank": "ABL", "use_id": 11268, "amount": "300.00", "cheque_no": "777001",
                         "value_date": "2026-11-02"}
    assert "601" in p["sent"]["note"]
    assert d["decision"] == "duplicate" and d["cash_receipt_id"] == 601
    assert (d["status_before"], d["status_after"]) == ("CLEARED", "CLEARED")
    assert states(d)["status"] == "fail"
    assert ora.cleared == []


def test_duplicate_without_any_cleared_receipt_is_explained(env, monkeypatch, web):
    Oracle(monkeypatch, db.settings(), receipts=[r for r in RECEIPTS if r["status"] == "REMITTED"])
    r = web.post("/demo/api/sign", json={"scenario": "duplicate"})
    assert r.status_code == 400 and "No CLEARED receipt" in r.json()["error"]


def test_bad_signature_is_rejected_by_the_webhook_before_oracle(ora, web):
    p, hook, d = send(web, scenario="bad_signature")
    assert hook.status_code == 401 and hook.json()["code"] == "BAD_SIGNATURE"
    assert d["http_status"] == 401 and d["decision"] == "BAD_SIGNATURE"
    st = states(d)
    assert st["signature"] == "fail"
    assert all(st[k] == "not_reached" for k in ("account", "exact amount", "cheque", "date window", "status"))
    assert d["flow"]["matcher"]["state"] == "fail" and d["flow"]["oracle"]["state"] == "skip"
    assert not any("ar_cash_receipts_all" in s for s in ora.sql)


def test_returned_cheque_is_reversal_needed(ora, web):
    _, hook, d = send(web, bank="MCB", use_id=11272, amount="250000.00", cheque_no="10045871",
                      value_date="2026-12-02", scenario="returned_cheque")
    assert d["txn_type"] == "RETURN" and d["decision"] == "reversal_needed"
    assert states(d)["status"] == "skip" and states(d)["date window"] == "not_reached"
    assert ora.cleared == []


def test_unknown_account_does_not_read_receipts(ora, web):
    p, hook, d = send(web, scenario="unknown_account")
    assert d["decision"] == "no_match" and states(d)["account"] == "fail"
    assert d["flow"]["oracle"]["state"] == "skip"
    assert not any("cr.amount = :amount" in s for s in ora.sql)


def test_write_mode_clears_only_through_the_webhook(env, monkeypatch, web):
    env(ALLOW_EBS_WRITE="true", ORA_CLEAR_USER="apps", ORA_CLEAR_PASSWORD="x", EBS_USER_ID="1110")
    ora = Oracle(monkeypatch, db.settings())
    signed = web.post("/demo/api/sign", json={"bank": "ABL", "use_id": 11268, "amount": "100.00",
                                              "value_date": "2026-12-09"}).json()
    web.get("/demo/api/remitted")
    web.get("/demo/api/oracle/501")
    assert ora.cleared == []                            # nothing from the demo's own endpoints
    web.post(signed["url"], content=signed["body"].encode(), headers=signed["headers"])
    assert ora.cleared == [(501, date(2026, 12, 9), Decimal("100.00"))]   # the webhook's rules
    d = web.get(f"/demo/api/result/{signed['txn_id']}").json()
    assert d["decision"] == "cleared" and d["flow"]["gl"]["state"] == "done"
    assert_demo_only_read(ora)                           # the matcher's reads; its clear is stubbed


@pytest.mark.parametrize("form, message", [
    ({"bank": ""}, "Choose a bank"),
    ({"amount": "12.345"}, "not an amount"),
    ({"amount": "abc"}, "not an amount"),
    ({"amount": "-5"}, "positive"),
    ({"value_date": "09-12-2026"}, "YYYY-MM-DD"),
    ({"use_id": 11272}, "not one of ABL's accounts"),
    ({"use_id": None}, "Choose the company account"),
    ({"scenario": "drop_tables"}, "Unknown scenario"),
])
def test_bad_input_is_explained(ora, web, form, message):
    req = {"bank": "ABL", "use_id": 11268, "amount": "100.00", "value_date": "2026-12-09", **form}
    r = web.post("/demo/api/sign", json=req)
    assert r.status_code == 400 and message in r.json()["error"]


def test_missing_bank_secret_is_explained(ora, monkeypatch, web):
    monkeypatch.setenv("BANK_SECRET_ABL", "short")
    r = web.post("/demo/api/sign", json={"bank": "ABL", "use_id": 11268, "amount": "1.00",
                                         "value_date": "2026-12-09"})
    assert r.status_code == 400 and "BANK_SECRET_ABL" in r.json()["error"]


def test_sign_needs_a_json_content_type(ora, web):
    r = web.post("/demo/api/sign", content=b'{"bank":"ABL"}', headers={"Content-Type": "text/plain"})
    assert r.status_code == 415


def test_no_secret_reaches_the_browser(ora, web, bank_secrets):
    p, _, d = send(web)
    text = json.dumps(p) + json.dumps(d) + web.get("/demo").text + web.get("/demo/api/log").text
    assert not any(s.decode() in text for s in bank_secrets.values())


# ================================================================ Oracle detail
def test_oracle_detail_next_to_the_reference_receipt(ora, web):
    r = web.get("/demo/api/oracle/501")
    assert r.status_code == 200
    body = r.json()
    one, ref = body["receipt"], body["reference"]
    assert one["receipt"]["status"] == "REMITTED" and one["receipt"]["account"] == "••••1001"
    assert [(h["status"], h["current_record_flag"]) for h in one["history"]] == [("REMITTED", "Y")]
    assert one["distributions"] == []
    assert ref["cash_receipt_id"] == 11462846
    assert [(h["status"], h["current_record_flag"]) for h in ref["history"]] == \
        [("REMITTED", "N"), ("CLEARED", "Y")]
    assert [(x["source_type"], x["amount_dr"], x["amount_cr"]) for x in ref["distributions"]] == \
        [("CASH", "5000.00", None), ("REMITTANCE", None, "5000.00")]
    assert all(":org_id" in s for s in ora.sql if "history_all" in s and "SELECT" in s)
    assert_demo_only_read(ora)


def test_oracle_detail_of_a_receipt_outside_the_org(ora, web):
    body = web.get("/demo/api/oracle/424242").json()
    assert body["receipt"]["found"] is False and "not found in org 82" in body["receipt"]["error"]


def test_missing_distributions_grant_is_explained(ora, web):
    ora.fail_on = "ar_distributions_all"
    ref = web.get("/demo/api/oracle/501").json()["reference"]
    assert "AR_DISTRIBUTIONS_ALL" in ref["distributions_error"] and ref["history"]


# ================================================================ session log
def test_session_log_keeps_requests_and_decisions_in_memory(ora, web):
    send(web)
    send(web, scenario="bad_signature")
    entries = web.get("/demo/api/log").json()["entries"]
    assert [(e["scenario"], e["http_status"], e["decision"]) for e in entries] == [
        ("bad_signature", 401, "BAD_SIGNATURE"), ("clean", 200, "would_clear")]
    assert entries[1]["cash_receipt_id"] == 501 and entries[1]["account"] == "••••1001"
    assert "body_sha256" not in entries[0] and "full" not in entries[0]


def test_session_log_ignores_requests_not_sent_from_the_page(ora, web, bank_secrets):
    import time

    from app.security import sign
    body = demo.build_payload("ABL", txn_id="REAL-1", account_no="1001001001", amount=Decimal("100.00"),
                              value_date=date(2026, 12, 9), cheque_no=None, returned=False).encode()
    ts = str(int(time.time()))
    web.post("/webhooks/abl", content=body, headers={"X-Timestamp": ts,
                                                      "X-Signature": sign(bank_secrets["ABL"], ts, body)})
    assert web.get("/demo/api/log").json()["entries"] == []


def test_session_log_is_bounded(ora, web, monkeypatch):
    for _ in range(demo.SESSION_LOG_SIZE + 5):
        web.post("/demo/api/sign", json={"bank": "ABL", "use_id": 11268, "amount": "1.00",
                                         "value_date": "2026-12-09"})
    assert len(web.get("/demo/api/log").json()["entries"]) == demo.SESSION_LOG_SIZE


def test_result_of_an_unknown_txn_is_404(ora, web):
    assert web.get("/demo/api/result/NOPE").status_code == 404


def test_a_failing_listener_never_changes_the_banks_answer(ora, web, monkeypatch):
    def boom(*a):
        raise RuntimeError("listener broke")
    monkeypatch.setattr(webhooks, "listeners", [boom])
    p = web.post("/demo/api/sign", json={"bank": "ABL", "use_id": 11268, "amount": "100.00",
                                         "value_date": "2026-12-09"}).json()
    r = web.post(p["url"], content=p["body"].encode(), headers=p["headers"])
    assert r.status_code == 200 and r.json()["decision"] == "would_clear"


# ================================================================ the demo writes nothing
READ_ONLY_DB = {"current_settings", "connection", "check_test_database", "remitted_summary",
                "remitted_receipts", "remitted_customers", "receipt_from_row", "receipt_by_id",
                "receipt_history", "receipt_distributions", "latest_cleared_receipt", "OraSettings",
                "CURRENCY"}


def test_demo_code_uses_only_read_functions_and_runs_no_sql_of_its_own():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(demo))
    used_db = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
               and isinstance(n.value, ast.Name) and n.value.id == "db"}
    assert used_db <= READ_ONLY_DB, used_db - READ_ONLY_DB
    calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)}
    assert not calls & {"commit", "execute", "executemany", "callproc", "cursor"}
    conn_args = [a.value for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == "connection"
                 for a in n.args if isinstance(a, ast.Constant)]
    assert conn_args == []                                    # only the default: the read connection
    for fn in (db.latest_cleared_receipt, db.remitted_customers, db.receipt_history,
               db.receipt_distributions):
        body = inspect.getsource(fn).upper()
        assert ("SELECT" in body or "RECEIPT_SQL(" in body) and not any(w in body for w in ("INSERT ", "UPDATE ", "DELETE ",
                                                                "MERGE ", "COMMIT", "FOR UPDATE"))
