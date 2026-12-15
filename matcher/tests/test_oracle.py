"""The Oracle module's safety checks and the per-request flow, with NO database.

Oracle itself is only used live (EBS TEST). Here the few Oracle calls are replaced
by stand-ins, to check the rules around them: TEST-only, settings, the clearing
program's arguments, and what each outcome answers.
"""

import time
from datetime import date, datetime
from decimal import Decimal

import pytest

from app import db, webhooks
from app.config import ConfigError
from app.security import sign
from conftest import receipt, txn

BASE_ENV = {"ORA_USER": "apc_test", "ORA_PASSWORD": "pw-not-shown", "ORA_DSN": "host:1521/EBSTEST",
            "ORA_TEST_DB_NAME": "ebstest", "EBS_SCHEMA": "", "EBS_ORG_ID": "", "ALLOW_EBS_WRITE": "",
            "BANK_ACCOUNTS": "ABL:1001-001-001:11268, MCB:0987654321:11272"}
WRITE_ENV = {"ALLOW_EBS_WRITE": "true", "EBS_CLEAR_PROGRAM": "ARZCAR_TEST",
             "EBS_CLEAR_ARGS": "Y|N|{bank_account_id}|{clear_date}||{receipt_number}",
             "EBS_USER_ID": "1110", "EBS_RESP_ID": "50559", "EBS_RESP_APPL_ID": "222"}


@pytest.fixture
def env(monkeypatch):
    def set_(**over):
        for k, v in {**BASE_ENV, **over}.items():
            monkeypatch.setenv(k, v)
    set_()
    for k in ("EBS_CLEAR_APP", "EBS_CLEAR_WAIT_SECONDS", *WRITE_ENV):
        if k != "ALLOW_EBS_WRITE":
            monkeypatch.delenv(k, raising=False)
    return set_


# ------------------------------------------------------------ settings
def test_settings_defaults_to_shadow_mode_org_82(env):
    s = db.settings()
    assert (s.org_id, s.ebs_schema, s.allow_write, s.clear, s.test_db_name) == (82, "APPS", False, None, "EBSTEST")


def test_bank_accounts_map_account_numbers_to_use_ids(env):
    s = db.settings()
    assert s.accounts == {("ABL", "1001001001"): 11268, ("MCB", "0987654321"): 11272}
    assert s.use_id("ABL", "1001 001 001") == 11268
    assert s.use_id("UBL", "1001001001") is None        # same number, other bank: not ours


@pytest.mark.parametrize("value, message", [
    ("", "BANK_ACCOUNTS is empty"),
    ("ABL:123", "not BANK:ACCOUNT_NUMBER:USE_ID"),
    ("XYZ:123:1", "unknown bank"),
    ("ABL:123:abc", "must be a number"),
    ("ABL:123:1,ABL:1-2-3:2", "listed twice"),
    ("ABL:123:1,HBL:456:1", "given to two accounts"),
])
def test_bad_bank_accounts_are_refused(env, value, message):
    env(BANK_ACCOUNTS=value)
    with pytest.raises(ConfigError, match=message):
        db.settings()


def test_missing_settings_are_named(env, monkeypatch):
    monkeypatch.setenv("ORA_DSN", "")
    with pytest.raises(ConfigError, match="ORA_DSN"):
        db.settings()


@pytest.mark.parametrize("user", ["APPS", "sys", "System"])
def test_privileged_users_are_refused(env, user):
    env(ORA_USER=user)
    with pytest.raises(ConfigError, match="owns or administers"):
        db.settings()


def test_allow_write_must_be_true_or_false(env):
    env(ALLOW_EBS_WRITE="yes please")
    with pytest.raises(ConfigError, match="true or false"):
        db.settings()


def test_write_mode_needs_the_program_settings(env):
    env(ALLOW_EBS_WRITE="true")
    with pytest.raises(ConfigError, match="EBS_CLEAR_PROGRAM.*EBS_RESP_APPL_ID"):
        db.settings()


def test_write_mode_settings(env):
    env(**WRITE_ENV)
    p = db.settings().clear
    assert (p.app, p.program, p.user_id, p.resp_id, p.resp_appl_id, p.wait_seconds) == \
           ("AR", "ARZCAR_TEST", 1110, 50559, 222, 300)
    assert p.args == ("Y", "N", "{bank_account_id}", "{clear_date}", "", "{receipt_number}")


def test_unknown_placeholder_is_refused(env):
    env(**{**WRITE_ENV, "EBS_CLEAR_ARGS": "{bank_account}"})
    with pytest.raises(ConfigError, match="unknown placeholder"):
        db.settings()


def test_program_arguments_are_filled_in(env):
    env(**WRITE_ENV)
    s = db.settings()
    r = receipt(77, "100.00", number="RCPT-77", account_id=4321, deposit_date="2026-12-08")
    args = db.program_arguments(s.clear.args, s, r, txn("1001001001", "100.00", "2026-12-10"))
    assert args == ["Y", "N", "4321", "2026/12/10 00:00:00", None, "RCPT-77"]
    more = db.program_arguments(("{remit_bank_acct_use_id}", "{deposit_date}", "{gl_date}"), s, r,
                                txn("1001001001", "100.00", "2026-12-10"))
    assert more == ["11268", "2026/12/08 00:00:00", "2026/12/10 00:00:00"]   # clear/GL date = value date


# ------------------------------------------------------------ TEST database only
class StubConn:
    def __init__(self, names):
        self.names = names

    def cursor(self):
        conn = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, binds=None):
                assert "sys_context" in sql

            def fetchone(self):
                return conn.names
        return Cur()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class StubPool:
    def __init__(self, names):
        self.names, self.closed = names, False

    def acquire(self):
        return StubConn(self.names)

    def close(self, force=False):
        self.closed = True


def test_start_refuses_a_database_that_is_not_test(env, monkeypatch):
    pool = StubPool(("EBSPROD", "EBSPROD"))
    monkeypatch.setattr(db, "_open", lambda s: pool)
    with pytest.raises(ConfigError, match="not the TEST database EBSTEST"):
        db.start()
    assert pool.closed
    with pytest.raises(ConfigError, match="not connected"):
        db.current_settings()


def test_start_accepts_the_test_database_or_its_container(env, monkeypatch):
    monkeypatch.setattr(db, "_open", lambda s: StubPool(("CDB1", "EBSTEST")))
    try:
        assert db.start().test_db_name == "EBSTEST"
    finally:
        db.stop()


def test_the_server_refuses_to_start_without_bank_accounts(env, monkeypatch, bank_secrets):
    from fastapi.testclient import TestClient

    from app.main import app
    env(BANK_ACCOUNTS="")
    monkeypatch.setattr(db, "_open", lambda s: StubPool(("EBSTEST", "EBSTEST")))
    with pytest.raises(ConfigError, match="BANK_ACCOUNTS"):
        with TestClient(app):
            pass


def test_the_server_refuses_to_start_when_not_test(env, monkeypatch, bank_secrets):
    from fastapi.testclient import TestClient

    from app.main import app
    monkeypatch.setattr(db, "_open", lambda s: StubPool(("EBSPROD", "EBSPROD")))
    with pytest.raises(ConfigError):
        with TestClient(app):
            pass


# ------------------------------------------------------------ the request flow
class Flow:
    """Stand-ins for the Oracle calls the webhook makes."""

    def __init__(self, monkeypatch, settings, receipts):
        self.cleared, self.read = [], []
        from contextlib import contextmanager

        @contextmanager
        def connection():
            yield "conn"
        monkeypatch.setattr(db, "current_settings", lambda: settings)
        monkeypatch.setattr(db, "connection", connection)
        def read(conn, s, use_id, amount):
            self.read.append((use_id, amount))
            return receipts
        monkeypatch.setattr(db, "receipts_for", read)

        def clear(conn, s, r, t):
            self.cleared.append(r.cash_receipt_id)
            return {"cash_receipt_id": r.cash_receipt_id, "status_before": "REMITTED",
                    "status_after": "CLEARED", "request_id": 991}
        monkeypatch.setattr(db, "clear_receipt", clear)


ABL_BODY = (b'{"txnRef":"ABL-1","accountNumber":"1001001001","accountType":"CD",'
            b'"amount":"100.00","currency":"PKR","type":"CREDIT","valueDate":"2026-12-09"}')


def post(client, secrets, body=ABL_BODY):
    ts = str(int(time.time()))
    return client.post("/webhooks/abl", content=body,
                       headers={"X-Timestamp": ts, "X-Signature": sign(secrets["ABL"], ts, body)})


def test_shadow_mode_answers_would_clear_and_changes_nothing(env, monkeypatch, client, bank_secrets):
    f = Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])
    r = post(client, bank_secrets).json()
    assert (r["status"], r["mode"], r["receipt"]["cash_receipt_id"]) == ("would_clear", "SHADOW", 1)
    assert f.cleared == [] and f.read == [(11268, Decimal("100.00"))]
    assert r["remit_bank_acct_use_id"] == 11268


def test_account_not_in_bank_accounts_reads_nothing(env, monkeypatch, client, bank_secrets):
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])
    r = post(client, bank_secrets, ABL_BODY.replace(b"1001001001", b"5555555555")).json()
    assert r["status"] == "no_match" and f.read == [] and f.cleared == []


def test_returned_cheque_is_reversal_needed_and_nothing_is_changed(env, monkeypatch, client,
                                                                   bank_secrets):
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(),
             [receipt(1, "100.00", mode="CHEQUE", cheque_no="77", status="CLEARED")])
    body = ABL_BODY.replace(b'"CREDIT"', b'"CHQ_RETURN"').replace(b'"PKR",', b'"PKR","chequeNo":"77",')
    r = post(client, bank_secrets, body).json()
    assert r["status"] == "reversal_needed" and f.cleared == []
    assert [c["cash_receipt_id"] for c in r["candidates"]] == [1]


def test_write_mode_clears_and_returns_before_after(env, monkeypatch, client, bank_secrets):
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])
    r = post(client, bank_secrets).json()
    assert r["status"] == "cleared" and f.cleared == [1]
    assert (r["ebs"]["status_before"], r["ebs"]["status_after"]) == ("REMITTED", "CLEARED")


@pytest.mark.parametrize("receipts, status", [
    ([], "no_match"),
    ([receipt(1, "100.00"), receipt(2, "100.00")], "ambiguous"),
    ([receipt(1, "100.00", status="CLEARED")], "duplicate"),
])
def test_write_mode_clears_nothing_unless_exactly_one(env, monkeypatch, client, bank_secrets,
                                                      receipts, status):
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(), receipts)
    r = post(client, bank_secrets)
    assert (r.status_code, r.json()["status"]) == (200, status) and f.cleared == []
    assert len(r.json()["candidates"]) == len(receipts)


def test_clear_failure_is_reported(env, monkeypatch, client, bank_secrets):
    env(**WRITE_ENV)
    Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])

    def fail(conn, s, r, t):
        raise db.ClearError("Request 5 completed with status ERROR", {"status_before": "REMITTED",
                                                                      "status_after": "REMITTED"})
    monkeypatch.setattr(db, "clear_receipt", fail)
    r = post(client, bank_secrets).json()
    assert r["status"] == "clear_failed" and r["ebs"]["status_after"] == "REMITTED"


def test_unreadable_receipt_decides_nothing(env, monkeypatch, client, bank_secrets):
    from app.models import SourceDataError
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(), [])

    def bad(*a):
        raise SourceDataError("receipt 5: amount None is not a NUMBER")
    monkeypatch.setattr(db, "receipts_for", bad)
    r = post(client, bank_secrets).json()
    assert r["status"] == "source_data_problem" and f.cleared == []


def test_oracle_not_connected_is_503_so_the_bank_retries(env, client, bank_secrets):
    r = post(client, bank_secrets)
    assert r.status_code == 503 and r.json()["status"] == "unavailable"


def test_every_decision_is_logged_to_the_console(env, monkeypatch, client, bank_secrets, caplog):
    caplog.set_level("INFO")
    Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])
    post(client, bank_secrets)
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("RECEIVED ABL ABL-1") for m in msgs)
    assert any(m.startswith("DECISION ABL ABL-1 -> would_clear") for m in msgs)
    assert not any("pw-not-shown" in m for m in msgs)


# ------------------------------------------------------------ reading receipts
def row(**over):
    base = {"cash_receipt_id": Decimal(5), "receipt_number": "R5", "amount": Decimal("100.00"),
            "receipt_date": date(2026, 12, 9), "deposit_date": datetime(2026, 12, 10),
            "remit_bank_acct_use_id": Decimal(11268), "cheque_no": None,
            "mode_of_receipt": None, "comments": "x [SFDC: a0B5g00000XyZ ] y",
            "bank_account_num": "1001-001-001", "bank_account_id": Decimal(10), "status": "REMITTED"}
    return {**base, **over}


def test_receipt_row_is_converted():
    r = db.receipt_from_row(row())
    assert (r.cash_receipt_id, r.sfdc_id, r.remit_bank_acct_use_id, r.deposit_date, r.payment_mode) == \
           (5, "a0B5g00000XyZ", 11268, date(2026, 12, 10), "CASH")


def test_sfdc_id_is_optional():
    assert db.receipt_from_row(row(comments=None)).sfdc_id is None


def test_online_cash_deposit_is_cash_even_with_a_cheque_number():
    r = db.receipt_from_row(row(mode_of_receipt="ONLINE CASH DEPOSIT", cheque_no="12"))
    assert r.payment_mode == "CASH" and r.cheque_no is None


def test_cheque_needs_no_maturity_date():
    r = db.receipt_from_row(row(cheque_no="12"))
    assert (r.payment_mode, r.cheque_no) == ("CHEQUE", "12")


def test_receipt_without_deposit_date_is_refused():
    from app.models import SourceDataError
    with pytest.raises(SourceDataError, match="deposit_date"):
        db.receipt_from_row(row(deposit_date=None))


def test_float_amount_is_refused():
    from app.models import SourceDataError
    with pytest.raises(SourceDataError, match="not a NUMBER"):
        db.receipt_from_row(row(amount=100.0))
