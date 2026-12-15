"""The Oracle module and the request flow, with NO database.

Oracle is only used live (EBS TEST). Here its reads and the clearing call are played
by stand-ins, to check the rules around them: TEST only, settings and modes, how
ARP_CASHBOOK.clear's parameters are chosen from ALL_ARGUMENTS, the lock / re-check /
clear / re-read / commit-or-rollback sequence, and what each outcome answers.
"""

import time
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal

import pytest

from app import db
from app.config import ConfigError
from app.models import SourceDataError
from app.security import sign
from conftest import receipt

BASE_ENV = {"ORA_USER": "apc_read", "ORA_PASSWORD": "pw-not-shown", "ORA_DSN": "host:1521/EBSTEST",
            "ORA_TEST_DB_NAME": "ebstest", "EBS_SCHEMA": "", "EBS_ORG_ID": "", "ALLOW_EBS_WRITE": "",
            "BANK_ACCOUNTS": "ABL:1001-001-001:11268, MCB:0987654321:11272",
            "ORA_CLEAR_USER": "", "ORA_CLEAR_PASSWORD": "", "EBS_USER_ID": "", "EBS_RESP_ID": "",
            "EBS_RESP_APPL_ID": ""}
WRITE_ENV = {"ALLOW_EBS_WRITE": "true", "ORA_CLEAR_USER": "apps", "ORA_CLEAR_PASSWORD": "clear-pw-hidden",
             "EBS_USER_ID": "1110"}


@pytest.fixture
def env(monkeypatch):
    def set_(**over):
        for k, v in {**BASE_ENV, **over}.items():
            monkeypatch.setenv(k, v)
    set_()
    yield set_
    db.stop()


# ================================================================ settings
def test_defaults_shadow_mode_org_82(env):
    s = db.settings()
    assert (s.org_id, s.ebs_schema, s.mode, s.clear, s.test_db_name) == (82, "APPS", "SHADOW", None, "EBSTEST")


def test_write_mode_needs_the_clearing_credentials_else_shadow(env):
    env(ALLOW_EBS_WRITE="true", ORA_CLEAR_USER="apps")
    s = db.settings()
    assert s.mode == "SHADOW" and "ORA_CLEAR_PASSWORD, EBS_USER_ID" in s.shadow_reason


def test_write_mode_with_credentials(env):
    env(**WRITE_ENV)
    s = db.settings()
    assert s.mode == "WRITE"
    assert (s.clear.user, s.clear.ebs_user_id, s.clear.resp_id, s.clear.resp_appl_id) == ("apps", 1110, 51258, 222)
    assert "clear-pw-hidden" not in repr(s) and "pw-not-shown" not in repr(s)


def test_allow_write_must_be_true_or_false(env):
    env(ALLOW_EBS_WRITE="yes please")
    with pytest.raises(ConfigError, match="true or false"):
        db.settings()


def test_missing_settings_are_named(env):
    env(ORA_DSN="")
    with pytest.raises(ConfigError, match="ORA_DSN"):
        db.settings()


@pytest.mark.parametrize("user", ["APPS", "sys", "System"])
def test_privileged_read_user_is_refused(env, user):
    env(ORA_USER=user)
    with pytest.raises(ConfigError, match="owns or administers"):
        db.settings()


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


# ================================================================ ARP_CASHBOOK.clear parameters
def arg(pos, name, in_out="IN", dtype="NUMBER", overload=None, defaulted="N"):
    return {"overload": overload, "position": pos, "argument_name": name, "in_out": in_out,
            "data_type": dtype, "defaulted": defaulted}


REAL_LIKE = [arg(1, "P_CR_ID"), arg(2, "P_TRX_DATE", dtype="DATE"), arg(3, "P_GL_DATE", dtype="DATE"),
             arg(4, "P_ACTUAL_VALUE_DATE", dtype="DATE"), arg(5, "P_EXCHANGE_DATE", dtype="DATE"),
             arg(6, "P_EXCHANGE_RATE_TYPE", dtype="VARCHAR2"), arg(7, "P_EXCHANGE_RATE"),
             arg(8, "P_BANK_CURRENCY", dtype="VARCHAR2"), arg(9, "P_AMOUNT_CLEARED"),
             arg(10, "P_AMOUNT_FACTORED"), arg(11, "P_MODULE_NAME", dtype="VARCHAR2"),
             arg(12, "P_MODULE_VERSION", dtype="VARCHAR2"), arg(13, "P_CRH_ID", "OUT")]


def test_clear_call_uses_the_parameters_all_arguments_lists():
    call = db.clear_call(REAL_LIKE)
    assert call.in_args[0] == "P_CR_ID" and "P_AMOUNT_CLEARED" in call.in_args
    assert call.out_args == ("P_CRH_ID:NUMBER",)


def test_unknown_parameter_without_default_refuses_write_mode():
    with pytest.raises(ConfigError, match="P_SOMETHING_NEW"):
        db.clear_call(REAL_LIKE + [arg(14, "P_SOMETHING_NEW")])


def test_unknown_parameter_with_default_is_left_out():
    call = db.clear_call(REAL_LIKE + [arg(14, "P_OPTIONAL", defaulted="Y")])
    assert "P_OPTIONAL" not in call.in_args


def test_the_one_usable_overload_is_chosen():
    other = [dict(a, overload="2") for a in REAL_LIKE] + [arg(14, "P_X", overload="2")]
    call = db.clear_call([dict(a, overload="1") for a in REAL_LIKE] + other)
    assert call.overload == "1"


@pytest.mark.parametrize("args, message", [
    ([], "no ARP_CASHBOOK.CLEAR"),
    ([a for a in REAL_LIKE if a["argument_name"] != "P_AMOUNT_CLEARED"], "missing"),
    ([arg(0, None)] + REAL_LIKE, "function"),
    ([dict(a, overload="1") for a in REAL_LIKE] + [dict(a, overload="2") for a in REAL_LIKE],
     "2 usable"),
    ([arg(1, "P_CR_ID", "IN/OUT")] + REAL_LIKE[1:], "unsupported"),
])
def test_unclear_api_refuses_write_mode(args, message):
    with pytest.raises(ConfigError, match=message):
        db.clear_call(args)


# ================================================================ stand-in Oracle
class Var:
    def __init__(self, value=None):
        self.value = value

    def getvalue(self):
        return self.value


class Cur:
    def __init__(self, conn):
        self.conn, self.description, self._rows = conn, None, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def var(self, *a, **k):
        return Var()

    def _result(self, names, rows):
        self.description = [(n.upper(),) for n in names]
        self._rows = rows

    def execute(self, sql, binds=None):
        c, binds = self.conn, binds or {}
        c.sql.append(sql)
        if "sys_context" in sql:
            self._rows = [c.names]
        elif "all_arguments" in sql:
            self._result(["overload", "position", "argument_name", "in_out", "data_type", "defaulted"],
                         [tuple(a.values()) for a in c.args])
        elif "FOR UPDATE" in sql:
            assert "NOWAIT" in sql
            if c.locked:
                raise db.oracledb.DatabaseError("ORA-00054: resource busy and acquire with NOWAIT")
            self._result(["receipt_number", "amount", "status"],
                         [] if c.status is None else [("R77", c.amount, c.status)])
        elif sql.startswith("BEGIN"):
            c.calls.append(binds)
            if c.fail_call:
                raise db.oracledb.DatabaseError("ORA-20000: AR error")
            c.status = c.status_after_call
            binds["o_p_crh_id"].value = Decimal(555)
        elif "SELECT status FROM" in sql:
            self._rows = [(c.status,)]
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class Conn:
    def __init__(self, names=("EBSTEST", "EBSTEST"), args=REAL_LIKE, status="REMITTED",
                 amount=Decimal("100.00"), status_after_call="CLEARED"):
        self.names, self.args, self.status, self.amount = names, args, status, amount
        self.status_after_call, self.locked, self.fail_call = status_after_call, False, False
        self.sql, self.calls, self.commits, self.rollbacks = [], [], 0, 0

    def cursor(self):
        return Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Pool:
    def __init__(self, conn):
        self.conn, self.closed = conn, False

    def acquire(self):
        return self.conn

    def release(self, conn):
        pass

    def close(self, force=False):
        self.closed = True


def pools(monkeypatch, read=None, clear=None):
    made = {"read": Pool(read or Conn()), "clear": Pool(clear or Conn())}
    monkeypatch.setattr(db, "_open", lambda user, pw, dsn: made["clear" if user == "apps" else "read"])
    return made


# ================================================================ TEST database only
def test_start_refuses_a_database_that_is_not_test(env, monkeypatch):
    p = pools(monkeypatch, read=Conn(names=("EBSPROD", "EBSPROD")))
    with pytest.raises(ConfigError, match="not the TEST database EBSTEST"):
        db.start()
    assert p["read"].closed
    with pytest.raises(ConfigError, match="not connected"):
        db.current_settings()


def test_start_accepts_the_test_database_or_its_container(env, monkeypatch):
    pools(monkeypatch, read=Conn(names=("CDB1", "EBSTEST")))
    assert db.start().mode == "SHADOW"


def test_write_mode_checks_the_clearing_connection_too(env, monkeypatch):
    env(**WRITE_ENV)
    p = pools(monkeypatch, clear=Conn(names=("EBSPROD", "EBSPROD")))
    with pytest.raises(ConfigError, match="not the TEST database"):
        db.start()
    assert p["read"].closed and p["clear"].closed


def test_write_mode_refuses_to_start_if_the_api_is_unclear(env, monkeypatch):
    env(**WRITE_ENV)
    pools(monkeypatch, clear=Conn(args=REAL_LIKE + [arg(14, "P_NEW")]))
    with pytest.raises(ConfigError, match="Write mode refused"):
        db.start()


@pytest.mark.parametrize("over, message", [({"BANK_ACCOUNTS": ""}, "BANK_ACCOUNTS"),
                                           ({}, "not the TEST database")])
def test_the_server_refuses_to_start(env, monkeypatch, bank_secrets, over, message):
    from fastapi.testclient import TestClient

    from app.main import app
    env(**over)
    pools(monkeypatch, read=Conn(names=("EBSTEST", "EBSTEST") if over else ("EBSPROD", "EBSPROD")))
    with pytest.raises(ConfigError, match=message):
        with TestClient(app):
            pass


def test_the_server_refuses_to_start_if_oracle_is_unreachable(env, monkeypatch, bank_secrets):
    from fastapi.testclient import TestClient

    from app.main import app

    def unreachable(*a):
        raise db.oracledb.OperationalError("DPY-6005: cannot connect to database")
    monkeypatch.setattr(db, "_open", unreachable)
    with pytest.raises(db.oracledb.OperationalError):
        with TestClient(app):
            pass


# ================================================================ clear_in_ebs
def write_mode(env, monkeypatch, **conn):
    env(**WRITE_ENV)
    c = Conn(**conn)
    pools(monkeypatch, clear=c)
    db.start()
    return c


def test_clear_locks_clears_rereads_and_commits(env, monkeypatch):
    c = write_mode(env, monkeypatch)
    r = db.clear_in_ebs(77, date(2026, 12, 10), Decimal("100.00"))
    assert (r["status_before"], r["status_after"], r["receipt_number"]) == ("REMITTED", "CLEARED", "R77")
    assert (c.commits, len(c.calls)) == (1, 1)
    b = c.calls[0]
    assert (b["i_p_cr_id"], b["i_p_amount_cleared"], b["i_p_gl_date"], b["i_p_trx_date"]) == \
           (77, Decimal("100.00"), date(2026, 12, 10), date(2026, 12, 10))
    assert (b["user_id"], b["resp_id"], b["resp_appl_id"], b["org_id"]) == (1110, 51258, 222, 82)
    call_sql = [s for s in c.sql if s.startswith("BEGIN")][0]
    assert "fnd_global.apps_initialize" in call_sql and "set_policy_context('S', :org_id)" in call_sql
    assert "arp_cashbook.clear(p_cr_id => :i_p_cr_id" in call_sql
    order = [("FOR UPDATE" in s, s.startswith("BEGIN"), "SELECT status" in s) for s in c.sql[-3:]]
    assert order == [(True, False, False), (False, True, False), (False, False, True)]


@pytest.mark.parametrize("conn, flag, message, api_called", [
    ({"status": "CLEARED"}, None, "not REMITTED", False),
    ({"status": None}, None, "not found", False),
    ({"amount": Decimal("100.01")}, None, "differs", False),
    ({}, "locked", "locked by another session", False),
    ({}, "fail_call", "rolled back: ORA-20000", True),
    ({"status_after_call": "REMITTED"}, None, "not CLEARED", True),
])
def test_any_problem_rolls_back_and_changes_nothing(env, monkeypatch, conn, flag, message, api_called):
    c = write_mode(env, monkeypatch, **conn)
    if flag:
        setattr(c, flag, True)
    with pytest.raises(db.ClearError, match=message) as e:
        db.clear_in_ebs(77, date(2026, 12, 10), Decimal("100.00"))
    assert c.commits == 0 and c.rollbacks >= 1
    assert e.value.details["status_after"] == e.value.details["status_before"]
    assert bool(c.calls) == api_called


# ================================================================ the request flow
class Flow:
    """Stand-ins for the reads and the clear the webhook makes."""

    def __init__(self, monkeypatch, settings, receipts):
        self.cleared, self.read = [], []

        @contextmanager
        def connection(kind="read"):
            yield "conn"
        monkeypatch.setattr(db, "current_settings", lambda: settings)
        monkeypatch.setattr(db, "connection", connection)

        def read(conn, s, use_id, amount):
            self.read.append((use_id, amount))
            return receipts
        monkeypatch.setattr(db, "receipts_for", read)

        def clear(rid, value_date, amount):
            self.cleared.append((rid, value_date, amount))
            return {"cash_receipt_id": rid, "receipt_number": "R1", "status_before": "REMITTED",
                    "status_after": "CLEARED", "p_crh_id": "555"}
        monkeypatch.setattr(db, "clear_in_ebs", clear)


ABL_BODY = (b'{"txnRef":"ABL-1","accountNumber":"1001001001","accountType":"CD",'
            b'"amount":"100.00","currency":"PKR","type":"CREDIT","valueDate":"2026-12-09"}')


def post(client, secrets, body=ABL_BODY):
    ts = str(int(time.time()))
    return client.post("/webhooks/abl", content=body,
                       headers={"X-Timestamp": ts, "X-Signature": sign(secrets["ABL"], ts, body)})


def test_shadow_mode_answers_would_clear_and_changes_nothing(env, monkeypatch, client, bank_secrets):
    f = Flow(monkeypatch, db.settings(), [receipt(1, "100.00", number="R1")])
    r = post(client, bank_secrets).json()
    assert (r["decision"], r["mode"], r["cash_receipt_id"], r["receipt_number"]) == \
           ("would_clear", "SHADOW", 1, "R1")
    assert (r["status_before"], r["status_after"]) == ("REMITTED", "REMITTED")
    assert f.cleared == [] and f.read == [(11268, Decimal("100.00"))]


def test_write_mode_clears_with_receipt_amount_and_value_date(env, monkeypatch, client, bank_secrets):
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])
    r = post(client, bank_secrets).json()
    assert (r["decision"], r["status_before"], r["status_after"]) == ("cleared", "REMITTED", "CLEARED")
    assert f.cleared == [(1, date(2026, 12, 9), Decimal("100.00"))]


@pytest.mark.parametrize("receipts, decision, ids", [
    ([], "no_match", []),
    ([receipt(1, "100.00"), receipt(2, "100.00")], "ambiguous", [1, 2]),
    ([receipt(1, "100.00", status="CLEARED")], "duplicate", [1]),
])
def test_write_mode_clears_nothing_unless_exactly_one(env, monkeypatch, client, bank_secrets,
                                                      receipts, decision, ids):
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(), receipts)
    r = post(client, bank_secrets)
    assert (r.status_code, r.json()["decision"], r.json()["candidate_ids"]) == (200, decision, ids)
    assert f.cleared == []


def test_duplicate_names_the_cleared_receipt(env, monkeypatch, client, bank_secrets):
    Flow(monkeypatch, db.settings(), [receipt(9, "100.00", status="CLEARED", number="R9")])
    r = post(client, bank_secrets).json()
    assert (r["decision"], r["cash_receipt_id"], r["status_before"]) == ("duplicate", 9, "CLEARED")


def test_clear_failure_is_reported_with_status(env, monkeypatch, client, bank_secrets):
    env(**WRITE_ENV)
    Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])

    def fail(rid, vd, amount):
        raise db.ClearError("Receipt 1 is locked by another session; nothing changed",
                            {"status_before": "REMITTED", "status_after": "REMITTED"})
    monkeypatch.setattr(db, "clear_in_ebs", fail)
    r = post(client, bank_secrets).json()
    assert (r["decision"], r["status_after"]) == ("clear_failed", "REMITTED") and "locked" in r["reason"]


def test_account_not_in_bank_accounts_reads_nothing(env, monkeypatch, client, bank_secrets):
    f = Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])
    r = post(client, bank_secrets, ABL_BODY.replace(b"1001001001", b"5555555555")).json()
    assert r["decision"] == "no_match" and f.read == []


def test_returned_cheque_is_reversal_needed_and_nothing_is_changed(env, monkeypatch, client,
                                                                   bank_secrets):
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(),
             [receipt(1, "100.00", mode="CHEQUE", cheque_no="77", status="CLEARED")])
    body = ABL_BODY.replace(b'"CREDIT"', b'"CHQ_RETURN"').replace(b'"PKR",', b'"PKR","chequeNo":"77",')
    r = post(client, bank_secrets, body).json()
    assert (r["decision"], r["candidate_ids"], r["cash_receipt_id"]) == ("reversal_needed", [1], 1)
    assert f.cleared == []


def test_unreadable_receipt_decides_nothing(env, monkeypatch, client, bank_secrets):
    env(**WRITE_ENV)
    f = Flow(monkeypatch, db.settings(), [])

    def bad(*a):
        raise SourceDataError("receipt 5: deposit_date is empty")
    monkeypatch.setattr(db, "receipts_for", bad)
    r = post(client, bank_secrets).json()
    assert r["decision"] == "source_data_problem" and f.cleared == []


def test_oracle_not_connected_is_503_so_the_bank_retries(env, client, bank_secrets):
    r = post(client, bank_secrets)
    assert r.status_code == 503 and r.json()["status"] == "unavailable"


def test_every_request_and_decision_is_logged_to_the_console(env, monkeypatch, client, bank_secrets,
                                                             caplog):
    caplog.set_level("INFO")
    Flow(monkeypatch, db.settings(), [receipt(1, "100.00")])
    post(client, bank_secrets)
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("RECEIVED ABL ABL-1") for m in msgs)
    assert any(m.startswith("DECISION ABL ABL-1 -> would_clear receipt=1") for m in msgs)
    assert not any("pw-not-shown" in m for m in msgs)


# ================================================================ reading receipts
def row(**over):
    base = {"cash_receipt_id": Decimal(5), "receipt_number": "R5", "amount": Decimal("100.00"),
            "receipt_date": date(2026, 12, 9), "deposit_date": datetime(2026, 12, 10),
            "remit_bank_acct_use_id": Decimal(11268), "cheque_no": None, "mode_of_receipt": None,
            "comments": "x [SFDC: a0B5g00000XyZ ] y", "status": "REMITTED"}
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


def test_cheque_number_comes_from_attribute7():
    r = db.receipt_from_row(row(cheque_no="12"))
    assert (r.payment_mode, r.cheque_no) == ("CHEQUE", "12")


def test_receipt_without_deposit_date_is_refused():
    with pytest.raises(SourceDataError, match="deposit_date"):
        db.receipt_from_row(row(deposit_date=None))


def test_float_amount_is_refused():
    with pytest.raises(SourceDataError, match="not a NUMBER"):
        db.receipt_from_row(row(amount=100.0))


def test_query_is_read_only_org_82_pkr_current_status():
    sql = db.receipt_sql(db.OraSettings("u", "p", "d", "T", "APPS", 82, {}, None), "1 = 1")
    assert "cr.org_id = :org_id AND cr.currency_code = :ccy" in sql
    assert "h.current_record_flag = 'Y'" in sql
    assert not any(w in sql.upper() for w in ("INSERT", "UPDATE", "DELETE", "MERGE"))
