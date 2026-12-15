"""Oracle backend: EBS TEST receipts, shadow and write mode, check-oracle, list-remitted,
show-receipt.

No Oracle database is available to the tests, so db_oracle runs against a scripted fake
connection that imitates EBS: the receipt query, the row lock, savepoints, commit and
rollback. It checks the SQL we send (values only as binds), the conversions (Decimal,
never float), the TEST-database guard and both modes. The real SQL first runs with
`check-oracle` on EBS TEST.
"""

import copy
import json
import re
import time
from datetime import date, datetime
from decimal import Decimal

import pytest

from app import clearing, config, db, db_oracle, manage, store
from app.config import ConfigError
from app.models import ClearFailed, SourceDataError
from app.security import sign
from tests.conftest import txn

ACCT = "1001001001"         # ABL CD in the prototype's COMPANY_ACCOUNTS


@pytest.fixture
def ora_env(monkeypatch):
    for k, v in {"ORA_USER": "apc_test", "ORA_PASSWORD": "pw-not-real", "ORA_DSN": "testhost:1521/EBSTEST",
                 "ORA_TEST_DB_NAME": "EBSTEST", "ALLOW_EBS_WRITE": "false", "EBS_SCHEMA": "APPS",
                 "EBS_ORG_ID": "82"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("COMPANY_ACCOUNTS", raising=False)


@pytest.fixture
def write_mode(ora_env, monkeypatch):
    """ALLOW_EBS_WRITE=true, with a stand-in for the (not yet provided) clearing API."""
    monkeypatch.setenv("ALLOW_EBS_WRITE", "true")
    monkeypatch.setattr(db_oracle, "EBS_CLEAR_API_READY", True)
    calls = []

    def fake_api(conn, rid, value_date, amount):
        calls.append((rid, value_date, amount))
        conn.ebs[rid]["status"] = conn.api_result     # what the API leaves behind
        if conn.api_error:
            raise RuntimeError(conn.api_error)
    monkeypatch.setattr(db_oracle, "clear_in_ebs", fake_api)
    return calls


def receipt(rid, amount, *, account="1001-001-001", status="REMITTED", cheque=None,
            maturity=datetime(2026, 12, 8), received=datetime(2026, 12, 8), comments=None,
            number=None, ccy="PKR", org=82, mode=None):
    return {"cash_receipt_id": Decimal(rid), "receipt_number": number or f"R{rid}", "amount": amount,
            "currency_code": ccy, "receipt_date": received, "cheque_no": cheque,
            "customer_bank": "MCB", "mode_of_receipt": mode, "comments": comments,
            "bank_account_num": account, "bank_account_type": "CURRENT", "status": status,
            "maturity_date": maturity, "org_id": org}


RCOLS = ["CASH_RECEIPT_ID", "RECEIPT_NUMBER", "AMOUNT", "CURRENCY_CODE", "RECEIPT_DATE", "CHEQUE_NO",
         "CUSTOMER_BANK", "MODE_OF_RECEIPT", "COMMENTS", "BANK_ACCOUNT_NUM", "BANK_ACCOUNT_TYPE",
         "STATUS", "MATURITY_DATE"]


# ---------------------------------------------------------------- a scripted fake EBS connection
class FakeCursor:
    def __init__(self, conn):
        self.conn, self.description, self._rows, self.rowcount = conn, None, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def setinputsizes(self, **kw):
        pass

    def execute(self, sql, binds=None):
        binds = dict(binds or {})
        self.conn.log.append((sql, binds))
        names, rows, count = self.conn.answer(sql, binds)
        self.description = [(n,) for n in names]
        self._rows, self.rowcount = list(rows), count

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeEbs:
    """Imitates EBS TEST plus our own tables, with commit / rollback / savepoints."""

    def __init__(self, receipts=(), *, db_names=("EBSTEST", "EBSTEST"), tables=db_oracle.OUR_TABLES,
                 would_clear=(), history=()):
        self.ebs = {int(r["cash_receipt_id"]): dict(r) for r in receipts}
        self.db_names, self.tables, self.would_clear = db_names, tables, set(would_clear)
        self.history = list(history)
        self.ours: list[tuple[str, dict]] = []          # INSERTs into our tables
        self.committed_ours: list[tuple[str, dict]] = []
        self.log, self.closed, self.commits, self.rollbacks = [], False, 0, 0
        self.api_result, self.api_error = "CLEARED", None
        self._committed_ebs = copy.deepcopy(self.ebs)
        self._savepoint = None

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True

    def commit(self):
        self.commits += 1
        self._committed_ebs = copy.deepcopy(self.ebs)
        self.committed_ours = list(self.ours)

    def rollback(self):
        self.rollbacks += 1
        self.ebs = copy.deepcopy(self._committed_ebs)
        self.ours = list(self.committed_ours)

    def _match(self, r, binds):
        if r["org_id"] != binds.get("org_id", r["org_id"]):
            return False
        if "ccy" in binds and r["currency_code"] != binds["ccy"]:
            return False
        st = [binds[k] for k in ("remitted", "cleared") if k in binds]
        if st and r["status"] not in st:
            return False
        if "account" in binds and db_oracle.digits(r["bank_account_num"]) != binds["account"]:
            return False
        if "key" in binds:
            return r["receipt_number"] == binds["key"] or int(r["cash_receipt_id"]) == binds.get("rid")
        return True

    def answer(self, sql, binds):
        if "sys_context" in sql:
            return ["A", "B"], [self.db_names], 1
        if "FROM user_tables" in sql:
            return ["T"], [(t,) for t in self.tables], len(self.tables)
        if sql.startswith("SAVEPOINT"):
            self._savepoint = (copy.deepcopy(self.ebs), list(self.ours))
            return [], [], 0
        if sql.startswith("ROLLBACK TO SAVEPOINT"):
            self.ebs, self.ours = copy.deepcopy(self._savepoint[0]), list(self._savepoint[1])
            return [], [], 0
        if sql.startswith("INSERT INTO"):
            self.ours.append((sql.split()[2], binds))
            return [], [], 1
        if sql.startswith("UPDATE bank_txns"):
            return [], [], 1
        if "FROM bank_txns" in sql:
            return ["X"], [], 0
        if "FROM decisions WHERE outcome = 'WOULD_CLEAR'" in sql:
            ids = [(Decimal(v),) for v in binds.values() if v in self.would_clear]
            return ["ID"], ids, len(ids)
        if "FOR UPDATE OF cr.cash_receipt_id" in sql:
            r = self.ebs.get(binds["rid"])
            rows = [(r["receipt_number"], r["comments"], r["status"])] if r else []
            return ["RECEIPT_NUMBER", "COMMENTS", "STATUS"], rows, len(rows)
        if sql.startswith("SELECT status FROM"):
            r = self.ebs.get(binds["rid"])
            return ["STATUS"], [(r["status"],)] if r else [], 1
        if "ORDER BY cash_receipt_history_id" in sql:
            return (["STATUS", "CURRENT_RECORD_FLAG", "GL_DATE", "TRX_DATE", "AMOUNT", "CREATION_DATE"],
                    self.history, len(self.history))
        if "FROM decisions WHERE cash_receipt_id" in sql or "FROM audit_log WHERE cash_receipt_id" in sql:
            return ["X"], [], 0
        if "ar_cash_receipts_all cr" in sql:
            sel = sorted((r for r in self.ebs.values() if self._match(r, binds)),
                         key=lambda r: (str(r["receipt_date"]), r["cash_receipt_id"]), reverse="DESC" in sql)
            if sql.startswith("SELECT COUNT(*), SUM(amount) FROM ("):
                tot = sum((r["amount"] for r in sel), Decimal(0)) if sel else None
                return ["N", "T"], [(Decimal(len(sel)), tot)], 1
            if "FETCH FIRST :n ROWS ONLY" in sql:
                sel = sel[: binds["n"]]
            return RCOLS, [tuple(r[c.lower()] for c in RCOLS) for r in sel], len(sel)
        raise AssertionError(f"unexpected SQL: {sql}")


def _open_with(monkeypatch, conn):
    monkeypatch.setattr(db_oracle, "_open", lambda s: conn)
    return conn


# ================================================================ settings
def test_backend_setting(monkeypatch):
    monkeypatch.delenv("DB_BACKEND", raising=False)
    assert config.db_backend() == "sqlite" and store.current() is db
    monkeypatch.setenv("DB_BACKEND", " Oracle ")
    assert config.db_backend() == "oracle" and store.current() is db_oracle
    monkeypatch.setenv("DB_BACKEND", "postgres")
    with pytest.raises(ConfigError):
        config.db_backend()


def test_company_accounts_override(monkeypatch):
    monkeypatch.setenv("COMPANY_ACCOUNTS", "abl:0123456789:cd, HBL:9876543210:PLS")
    assert config.company_accounts() == {("ABL", "0123456789"): "CD", ("HBL", "9876543210"): "PLS"}
    for bad in ("ABL:123", "XYZ:123:CD", "ABL:123:SAV", "ABL:12-3:CD", "ABL:1:CD,ABL:1:PLS"):
        monkeypatch.setenv("COMPANY_ACCOUNTS", bad)
        with pytest.raises(ConfigError):
            config.company_accounts()
    monkeypatch.delenv("COMPANY_ACCOUNTS")
    assert config.company_accounts() == config.ACCOUNTS


def test_oracle_settings(ora_env, monkeypatch):
    s = db_oracle.settings()
    assert (s.test_db_name, s.ebs_schema, s.org_id, s.allow_write) == ("EBSTEST", "APPS", 82, False)
    monkeypatch.setenv("ORA_DSN", "")
    with pytest.raises(ConfigError, match="ORA_DSN"):
        db_oracle.settings()
    monkeypatch.setenv("ORA_DSN", "h:1521/EBSTEST")
    for user in ("apps", "SYSTEM", "sys"):
        monkeypatch.setenv("ORA_USER", user)
        with pytest.raises(ConfigError, match="owns or administers EBS"):
            db_oracle.settings()
    monkeypatch.setenv("ORA_USER", "apc_test")
    good = {"EBS_SCHEMA": "APPS", "EBS_ORG_ID": "82", "ALLOW_EBS_WRITE": "false"}
    for key, bad in (("EBS_SCHEMA", "apps; drop"), ("EBS_ORG_ID", "82 OR 1=1"), ("ALLOW_EBS_WRITE", "yes")):
        monkeypatch.setenv(key, bad)
        with pytest.raises(ConfigError):
            db_oracle.settings()
        monkeypatch.setenv(key, good[key])


def test_write_mode_is_refused_until_the_clearing_api_exists(ora_env, monkeypatch):
    assert db_oracle.shadow_mode() is True
    monkeypatch.setenv("ALLOW_EBS_WRITE", "true")
    assert db_oracle.EBS_CLEAR_API_READY is False
    with pytest.raises(ConfigError, match="no clearing API yet"):
        db_oracle.shadow_mode()
    conn = _open_with(monkeypatch, FakeEbs())
    with pytest.raises(ConfigError, match="no clearing API yet"):
        db_oracle.connect()
    assert conn.log == []                    # refused before connecting
    monkeypatch.setattr(db_oracle, "EBS_CLEAR_API_READY", True)
    assert db_oracle.shadow_mode() is False


def test_clear_in_ebs_is_not_implemented():
    with pytest.raises(NotImplementedError, match="Oracle team"):
        db_oracle.clear_in_ebs(None, 1, date(2026, 12, 9), Decimal("1.00"))


# ================================================================ TEST-database guard
def test_connect_refuses_a_database_that_is_not_the_test_one(ora_env, monkeypatch):
    conn = _open_with(monkeypatch, FakeEbs(db_names=("EBSPROD", "EBSPROD")))
    with pytest.raises(ConfigError, match="not the TEST database"):
        db_oracle.connect()
    assert conn.closed and len(conn.log) == 1          # nothing read after the name check


def test_connect_accepts_the_test_database_by_db_or_container_name(ora_env, monkeypatch):
    for names in (("EBSTEST", "CDB$ROOT"), ("CDB1", "EBSTEST")):
        _open_with(monkeypatch, FakeEbs(db_names=names))
        assert not db_oracle.connect().closed


# ================================================================ reading EBS receipts
def test_receipts_are_read_with_binds_and_converted(ora_env):
    conn = FakeEbs([
        receipt(5001, Decimal("750000.00"), cheque="04083817", comments="dealer [SFDC: a0B5g00000XyZ ] ok"),
        receipt(5002, Decimal("1200"), status="CLEARED"),
        receipt(5003, Decimal("99.50"), account="1001001002"),                 # other account
        receipt(5004, Decimal("10.00"), ccy="USD"),                            # not PKR
        receipt(5005, Decimal("11.00"), org=86),                               # other operating unit
        receipt(5006, Decimal("12.00"), status="CONFIRMED"),                   # not read
        receipt(5007, Decimal("40.00"), cheque="17480284845", mode="ONLINE CASH DEPOSIT")])
    got = {c.col_no: c for c in db_oracle.collections_for_account(conn, "ABL", ACCT)}
    assert sorted(got) == ["5001", "5002", "5007"]
    c1 = got["5001"]
    assert c1.amount == Decimal("750000.00") and isinstance(c1.amount, Decimal)
    assert (c1.payment_mode, c1.cheque_no, c1.maturity_date) == ("CHEQUE", "04083817", date(2026, 12, 8))
    assert (c1.remit_bank, c1.account_type, c1.status, c1.bank_ref) == ("ABL", "CD", "REMITTED", None)
    assert c1.remit_account == ACCT                         # dashes removed
    assert (got["5002"].payment_mode, got["5002"].status) == ("CASH", "CLEARED")
    assert (got["5007"].payment_mode, got["5007"].cheque_no) == ("CASH", None)   # deposit slip, not a cheque
    sql, binds = next((s, b) for s, b in conn.log if "ar_cash_receipts_all cr" in s)
    assert binds == {"org_id": 82, "ccy": "PKR", "remitted": "REMITTED", "cleared": "CLEARED", "account": ACCT}
    for part in ("FROM APPS.ar_cash_receipts_all cr", "JOIN APPS.ar_cash_receipt_history_all h",
                 "h.current_record_flag = 'Y'", "JOIN APPS.ce_bank_acct_uses_all u",
                 "u.bank_acct_use_id = cr.remit_bank_acct_use_id", "JOIN APPS.ce_bank_accounts ba",
                 "WHERE cr.org_id = :org_id", "ps.class = 'PMT'"):
        assert part in sql, part
    assert ACCT not in sql and "'REMITTED'" not in sql and " 82" not in sql


def test_sfdc_id_is_parsed_from_comments():
    assert db_oracle.sfdc_id("Rcvd [SFDC:a0B5g00000XyZ] chq") == "a0B5g00000XyZ"
    assert db_oracle.sfdc_id("[sfdc:  ABC-1  ]") == "ABC-1"
    assert db_oracle.sfdc_id("no tag") is None and db_oracle.sfdc_id(None) is None
    assert db_oracle.sfdc_id("[SFDC:]") is None


def test_not_a_company_account_reads_nothing(ora_env):
    conn = FakeEbs([receipt(1, Decimal("5"), account="999")])
    assert db_oracle.collections_for_account(conn, "ABL", "999") == [] and conn.log == []


def test_shadow_mode_counts_a_would_clear_receipt_as_cleared(ora_env):
    conn = FakeEbs([receipt(1, Decimal("500")), receipt(2, Decimal("500"))], would_clear={1})
    got = db_oracle.collections_for_account(conn, "ABL", ACCT)
    assert {c.col_no: c.status for c in got} == {"1": "CLEARED", "2": "REMITTED"}


@pytest.mark.parametrize("bad", [
    {"amount": 750000.0},                         # a float: refused, never used as money
    {"amount": Decimal("10.005")},                # below a paisa
    {"amount": Decimal("0")},
    {"receipt_date": None},
    {"cheque_no": "123", "maturity_date": None},  # a cheque needs its maturity (PMT due) date
    {"receipt_date": "2026-12-08"},               # text, not a DATE
])
def test_unreadable_receipt_raises_instead_of_being_skipped(ora_env, bad):
    conn = FakeEbs([{**receipt(1, Decimal("500")), **bad}, receipt(2, Decimal("500"))])
    with pytest.raises(SourceDataError):
        db_oracle.collections_for_account(conn, "ABL", ACCT)


# ================================================================ write mode: clear_collection
def test_write_clear_locks_clears_and_reports_before_after(write_mode):
    conn = FakeEbs([receipt(7, Decimal("500"), comments="[SFDC:SF-7]", number="RC-7")])
    out = db_oracle.clear_collection(conn, "7", "ABL", "T1", cleared_by="AUTO", cleared_at="x",
                                     value_date=date(2026, 12, 9), amount=Decimal("500.00"))
    assert out.changed == 1
    assert out.ebs == {"cash_receipt_id": 7, "receipt_number": "RC-7", "sfdc_id": "SF-7",
                       "status_before": "REMITTED", "status_after": "CLEARED"}
    assert write_mode == [(7, date(2026, 12, 9), Decimal("500.00"))]
    sqls = [s for s, _ in conn.log]
    lock = next(i for i, s in enumerate(sqls) if "FOR UPDATE" in s)
    assert lock < sqls.index("SAVEPOINT apc_before_clear")         # lock + re-read before the API
    assert conn.commits == 0                                       # the caller commits, not us


def test_write_clear_skips_a_receipt_no_longer_remitted(write_mode):
    conn = FakeEbs([receipt(7, Decimal("500"), status="CLEARED")])
    out = db_oracle.clear_collection(conn, "7", "ABL", "T1", "AUTO", "x",
                                     value_date=date(2026, 12, 9), amount=Decimal("500"))
    assert out.changed == 0 and out.ebs["status_before"] == "CLEARED" and write_mode == []


@pytest.mark.parametrize("api_result, api_error", [("CLEARED", "ORA-20001: API failed"),
                                                    ("REMITTED", None),       # no error, but not cleared
                                                    ("RISK_ELIMINATED", None)])
def test_write_clear_failure_is_undone(write_mode, api_result, api_error):
    conn = FakeEbs([receipt(7, Decimal("500"))])
    conn.api_result, conn.api_error = api_result, api_error
    with pytest.raises(ClearFailed, match="failed and was undone"):
        db_oracle.clear_collection(conn, "7", "ABL", "T1", "AUTO", "x",
                                   value_date=date(2026, 12, 9), amount=Decimal("500"))
    assert conn.ebs[7]["status"] == "REMITTED"                     # rolled back to the savepoint
    assert "ROLLBACK TO SAVEPOINT apc_before_clear" in [s for s, _ in conn.log]


# ================================================================ write mode: the whole flow
def _abl_credit(amount="500.00", value_date="2026-12-09"):
    return txn("ABL", ACCT, "CD", amount, value_date)


def _inserted(conn, table):
    return [b for t, b in conn.committed_ours if t == table]


def test_write_mode_clears_and_commits_together_with_our_rows(write_mode):
    conn = FakeEbs([receipt(7, Decimal("500.00"), comments="[SFDC:SF-7]")])
    t = _abl_credit()
    r = clearing.process_bank_txn(conn, t, store=db_oracle)
    assert (r.outcome, r.col_no) == ("CLEARED", "7")
    assert r.ebs["status_before"] == "REMITTED" and r.ebs["status_after"] == "CLEARED"
    assert conn.commits == 1 and conn.ebs[7]["status"] == "CLEARED"
    assert _inserted(conn, "bank_txns")[0]["txn_id"] == t.txn_id
    dec = _inserted(conn, "decisions")
    assert len(dec) == 1 and dec[0]["outcome"] == "CLEARED" and dec[0]["mode"] == "WRITE"
    assert (dec[0]["before"], dec[0]["after"], dec[0]["rid"]) == ("REMITTED", "CLEARED", 7)
    assert [a["action"] for a in _inserted(conn, "audit_log")] == ["RECEIVED", "CLEARED"]


def test_write_mode_api_failure_goes_to_high_review_with_ebs_unchanged(write_mode):
    conn = FakeEbs([receipt(7, Decimal("500.00"))])
    conn.api_error = "ORA-20001: period closed"
    r = clearing.process_bank_txn(conn, _abl_credit(), store=db_oracle)
    assert (r.outcome, r.reason_code, r.priority) == ("REVIEW", "EBS_CLEAR_FAILED", "HIGH")
    assert "period closed" in r.reason_detail
    assert conn.ebs[7]["status"] == "REMITTED" and conn.commits == 1   # our rows kept, EBS undone
    assert _inserted(conn, "review_queue")[0]["code"] == "EBS_CLEAR_FAILED"
    assert _inserted(conn, "decisions")[0]["outcome"] == "REVIEW"


def test_write_mode_error_after_clearing_rolls_back_everything(write_mode, monkeypatch):
    conn = FakeEbs([receipt(7, Decimal("500.00"))])
    real = db_oracle.add_audit

    def failing_audit(c, **kw):
        if kw["action"] == "CLEARED":
            raise RuntimeError("disk full")
        return real(c, **kw)
    monkeypatch.setattr(db_oracle, "add_audit", failing_audit)
    with pytest.raises(RuntimeError, match="disk full"):
        clearing.process_bank_txn(conn, _abl_credit(), store=db_oracle)
    assert conn.ebs[7]["status"] == "REMITTED" and conn.rollbacks == 1 and conn.committed_ours == []


def test_write_mode_ambiguous_match_never_calls_the_api(write_mode):
    conn = FakeEbs([receipt(7, Decimal("500.00")), receipt(8, Decimal("500.00"))])
    r = clearing.process_bank_txn(conn, _abl_credit(), store=db_oracle)
    assert (r.outcome, r.reason_code) == ("REVIEW", "MULTIPLE_MATCHES") and write_mode == []


def test_shadow_mode_records_would_clear_and_leaves_ebs(ora_env):
    conn = FakeEbs([receipt(7, Decimal("500.00"))])
    r = clearing.process_bank_txn(conn, _abl_credit(), store=db_oracle)
    assert r.outcome == "WOULD_CLEAR" and conn.ebs[7]["status"] == "REMITTED"
    dec = _inserted(conn, "decisions")[0]
    assert (dec["outcome"], dec["mode"], dec["rid"]) == ("WOULD_CLEAR", "SHADOW", 7)
    assert not any("FOR UPDATE" in s for s, _ in conn.log)       # EBS not even locked


def test_unreadable_source_goes_to_high_review(ora_env):
    conn = FakeEbs([receipt(7, 500.0)])                          # a float amount
    r = clearing.process_bank_txn(conn, _abl_credit(), store=db_oracle)
    assert (r.outcome, r.reason_code, r.priority) == ("REVIEW", "SOURCE_DATA_PROBLEM", "HIGH")


# ================================================================ the webhook response
class StoreOnFake:
    """db_oracle bound to one FakeEbs connection, as store.current() returns it."""

    def __init__(self, conn):
        self.conn = conn

    def __getattr__(self, name):
        return getattr(db_oracle, name)

    def connect(self):
        return self.conn


def _signed_post(client, secret, body):
    ts = str(int(time.time()))
    return client.post("/webhooks/abl", content=body,
                       headers={"X-Timestamp": ts, "X-Signature": sign(secret, ts, body)})


def _abl_body(amount="500.00"):
    return json.dumps({"txnRef": "ABL-W-1", "accountNumber": ACCT, "accountType": "CD", "amount": amount,
                       "currency": "PKR", "type": "CREDIT", "valueDate": "2026-12-09"}).encode()


def test_webhook_returns_ebs_status_before_and_after(client, bank_secrets, write_mode, monkeypatch):
    fake = FakeEbs([receipt(7, Decimal("500.00"), comments="[SFDC:SF-7]", number="RC-7")])
    monkeypatch.setattr(store, "current", lambda: StoreOnFake(fake))
    r = _signed_post(client, bank_secrets["ABL"], _abl_body())
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["decision"], j["col_no"], j["shadow_mode"]) == ("CLEARED", "7", False)
    assert j["ebs"] == {"cash_receipt_id": 7, "receipt_number": "RC-7", "sfdc_id": "SF-7",
                        "status_before": "REMITTED", "status_after": "CLEARED"}


def test_webhook_in_shadow_mode(client, bank_secrets, ora_env, monkeypatch):
    fake = FakeEbs([receipt(7, Decimal("500.00"))])
    monkeypatch.setattr(store, "current", lambda: StoreOnFake(fake))
    j = _signed_post(client, bank_secrets["ABL"], _abl_body()).json()
    assert (j["decision"], j["shadow_mode"]) == ("WOULD_CLEAR", True) and "ebs" not in j
    assert fake.ebs[7]["status"] == "REMITTED"


def test_sqlite_backend_still_clears(client, bank_secrets):
    r = client.get("/health").json()
    assert r["backend"] == "sqlite" and r["shadow_mode"] is False


# ================================================================ schema script
def test_schema_script_statements():
    stmts = db_oracle.schema_statements()
    kinds = [" ".join(s.split()[:3]).upper() for s in stmts]
    for t in db_oracle.OUR_TABLES:
        assert f"CREATE TABLE {t}" in kinds
    assert sum(k.startswith("CREATE OR REPLACE") for k in kinds) == 1
    for s in stmts:
        if "TRIGGER" not in s:
            assert not s.rstrip().endswith(";"), s[:60]
    text = "\n".join(stmts)
    assert "col_no" not in text and "cash_receipt_id NUMBER" in text
    for col in ("candidate_ids", "ebs_status_before", "ebs_status_after", "mode_name", "dec_receipt_clear_uk"):
        assert col in text, col


def test_our_inserts_use_only_columns_in_the_schema(ora_env):
    """Every column named in db_oracle's INSERTs exists in oracle_schema.sql."""
    text = db_oracle.ORACLE_SCHEMA_FILE.read_text(encoding="utf-8")
    src = db_oracle.ORACLE_SCHEMA_FILE.parents[1].joinpath("matcher", "app", "db_oracle.py").read_text(encoding="utf-8")
    for table, cols in re.findall(r'"INSERT INTO (\w+) \(([^)]*)\)', src.replace('"\n            "', "")):
        body = text.split(f"CREATE TABLE {table} (")[1].split("\n)\n")[0]
        for col in (c.strip() for c in cols.split(",")):
            assert re.search(rf"^\s+{col}\s", body, re.M), f"{table}.{col}"


def test_create_schema_refuses_when_tables_exist(ora_env):
    conn = FakeEbs(tables=("BANK_TXNS",))
    with pytest.raises(ConfigError, match="BANK_TXNS"):
        db_oracle.create_schema(conn)
    assert all("CREATE" not in sql for sql, _ in conn.log)


# ================================================================ commands
def test_check_oracle(ora_env, monkeypatch, capsys):
    _open_with(monkeypatch, FakeEbs([receipt(1, Decimal("750000.00")),
                                     receipt(2, Decimal("1250.50"), account="2002002002"),
                                     receipt(3, Decimal("10.00"), account="7777777777"),
                                     receipt(4, Decimal("5"), status="CLEARED")]))
    assert manage.check_oracle() == 0
    out = capsys.readouterr().out
    assert "REMITTED receipts: 3   total 751,260.50" in out
    assert "On the 12 accounts in COMPANY_ACCOUNTS: 2   total 751,250.50" in out
    assert "operating unit org_id 82" in out and "Mode: SHADOW" in out
    assert "pw-not-real" not in out


def test_check_oracle_refuses_production_and_reports_missing_tables(ora_env, monkeypatch, capsys):
    _open_with(monkeypatch, FakeEbs(db_names=("EBSPROD", "EBSPROD")))
    assert manage.check_oracle() == 1
    assert "REFUSED" in capsys.readouterr().err
    _open_with(monkeypatch, FakeEbs(tables=()))
    assert manage.check_oracle() == 1
    assert "create-oracle-schema" in capsys.readouterr().out


def test_check_oracle_without_settings(monkeypatch, capsys):
    for k in ("ORA_USER", "ORA_PASSWORD", "ORA_DSN", "ORA_TEST_DB_NAME"):
        monkeypatch.delenv(k, raising=False)
    assert manage.check_oracle() == 1
    assert "Missing in .env: ORA_USER, ORA_PASSWORD, ORA_DSN, ORA_TEST_DB_NAME" in capsys.readouterr().err


def test_list_remitted(ora_env, monkeypatch, capsys):
    conn = _open_with(monkeypatch, FakeEbs([
        receipt(1, Decimal("100.00"), received=datetime(2026, 12, 1)),
        receipt(2, Decimal("200.00"), received=datetime(2026, 12, 3), comments="[SFDC:SF-2]", cheque="0408"),
        receipt(3, Decimal("300.00"), received=datetime(2026, 12, 2), account="2002002002"),
        receipt(4, Decimal("999.00"), status="CLEARED")]))
    assert manage.list_remitted(["--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "REMITTED receipts: 3   total 600.00   (newest 2 shown)" in out
    lines = [ln for ln in out.splitlines() if re.match(r"\s+\d", ln)]
    assert [ln.split()[0] for ln in lines] == ["2", "3"]          # newest first
    assert "SF-2" in lines[0] and "CHEQUE" in lines[0] and "0408" in lines[0]
    assert "FETCH FIRST :n ROWS ONLY" in conn.log[-1][0] and conn.log[-1][1]["n"] == 2
    assert manage.list_remitted(["--account", "2002-002-002"]) == 0
    assert "on account 2002-002-002: 1   total 300.00" in capsys.readouterr().out
    assert manage.list_remitted(["--limit", "0"]) == 2


def test_show_receipt(ora_env, monkeypatch, capsys):
    hist = [("REMITTED", "N", datetime(2026, 12, 8), datetime(2026, 12, 8), Decimal("5"), datetime(2026, 12, 8)),
            ("CLEARED", "Y", datetime(2026, 12, 9), datetime(2026, 12, 9), Decimal("5"), datetime(2026, 12, 9))]
    conn = _open_with(monkeypatch, FakeEbs([receipt(42, Decimal("5000.00"), number="RC-42", status="CLEARED",
                                                    comments="[SFDC:SF-42] paid", cheque="04083817")],
                                           history=hist))
    for key in ("42", "RC-42"):
        assert manage.show_receipt([key]) == 0
        out = capsys.readouterr().out
        assert "Receipt 42  number RC-42  status CLEARED" in out
        assert "SF-42" in out and "5,000.00 PKR" in out and "04083817" in out
        assert re.search(r"CLEARED\s+2026-12-09  <- current", out)
    key_sql = [s for s, b in conn.log if "key" in b][-1]
    assert ":key" in key_sql and "RC-42" not in key_sql
    assert manage.show_receipt(["nothing"]) == 1
    assert manage.show_receipt([]) == 2
