"""The hosted MySQL test backend (DB_BACKEND=mysql): settings, safety checks, reading, clearing,
the webhook log, and that the hosted copy never loads Oracle. No MySQL server is needed: a fake
connection answers the statements and records what was run."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pymysql
import pytest

from app import db_mysql, manage_mysql, webhooks
from app.config import ConfigError
from app.models import SourceDataError

from conftest import txn

MATCHER = Path(__file__).resolve().parents[1]
ENV = {"MYSQL_DATABASE": "acct_matcher_test", "MYSQL_USER": "acct_matcher", "MYSQL_PASSWORD": "pw-hidden",
       "MYSQL_HOST": "", "MYSQL_PORT": "", "MYSQL_CLEARING": "",
       "BANK_ACCOUNTS": "ABL:9000000001:11268,MCB:9000000002:11272"}


@pytest.fixture
def env(monkeypatch):
    for k in list(os.environ):
        if k.startswith("ORA_") or k in db_mysql.ORACLE_SETTINGS:
            monkeypatch.delenv(k, raising=False)
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)

    def set_(**kw):
        for k, v in kw.items():
            monkeypatch.setenv(k, v)
    return set_


class FakeCursor:
    def __init__(self, conn):
        self.conn, self._rows, self.rowcount, self.lastrowid = conn, [], 0, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.log.append((sql, params))
        for key, answer in self.conn.answers.items():
            if key in sql:
                if isinstance(answer, BaseException):
                    raise answer
                result = answer(params) if callable(answer) else answer
                break
        else:
            result = []
        if isinstance(result, tuple):          # (rowcount, lastrowid)
            self.rowcount, self.lastrowid, self._rows = result[0], result[1], []
        else:
            self._rows, self.rowcount = list(result), len(result)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    def __init__(self, answers=None):
        self.answers = answers or {}
        self.log, self.commits, self.rollbacks, self.closed = [], 0, 0, False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True

    def sql(self, part):
        return [s for s, _ in self.log if part in s]


MARKED = {"SELECT DATABASE()": [{"db": "acct_matcher_test"}],
          "FROM matcher_meta": [{"v": "TEST"}]}


def started(env, monkeypatch, conn):
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    return db_mysql.start()


# ------------------------------------------------------------ settings
def test_settings_defaults(env):
    s = db_mysql.settings()
    assert (s.host, s.port, s.database, s.clearing, s.mode) == ("localhost", 3306, "acct_matcher_test",
                                                                True, "WRITE")
    assert s.clear is not None and s.use_id("ABL", "0009000000001") == 11268
    assert "pw-hidden" not in repr(s)


def test_clearing_false_is_shadow_mode(env):
    env(MYSQL_CLEARING="false")
    s = db_mysql.settings()
    assert s.clear is None and s.mode == "SHADOW" and "MYSQL_CLEARING" in s.shadow_reason


@pytest.mark.parametrize("name", ["ORA_DSN", "ORA_USER", "ALLOW_EBS_WRITE", "EBS_USER_ID"])
def test_any_oracle_setting_refuses(env, name):
    env(**{name: "something"})
    with pytest.raises(ConfigError, match=f"Oracle settings are set: {name}"):
        db_mysql.settings()


def test_missing_and_bad_settings(env):
    env(MYSQL_PASSWORD="")
    with pytest.raises(ConfigError, match="MYSQL_PASSWORD"):
        db_mysql.settings()
    env(MYSQL_PASSWORD="x", MYSQL_PORT="abc")
    with pytest.raises(ConfigError, match="MYSQL_PORT"):
        db_mysql.settings()
    env(MYSQL_PORT="", MYSQL_CLEARING="yes")
    with pytest.raises(ConfigError, match="MYSQL_CLEARING"):
        db_mysql.settings()


# ------------------------------------------------------------ the TEST database check
def test_start_needs_the_test_marker(env, monkeypatch):
    conn = FakeConn({"SELECT DATABASE()": [{"db": "acct_matcher_test"}], "FROM matcher_meta": []})
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    with pytest.raises(ConfigError, match="not marked"):
        db_mysql.start()
    assert conn.closed


def test_start_refuses_another_database(env, monkeypatch):
    conn = FakeConn({"SELECT DATABASE()": [{"db": "helpdesk"}]})
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    with pytest.raises(ConfigError, match="not MYSQL_DATABASE"):
        db_mysql.start()


def test_start_without_tables_says_run_setup(env, monkeypatch):
    conn = FakeConn({"SELECT DATABASE()": [{"db": "acct_matcher_test"}],
                     "FROM matcher_meta": pymysql.err.ProgrammingError(1146, "no such table")})
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    with pytest.raises(ConfigError, match="manage_mysql setup"):
        db_mysql.start()


def test_start_refuses_a_database_needing_an_update(env, monkeypatch):
    conn = FakeConn({**MARKED, "FROM webhook_log LIMIT 0": pymysql.err.OperationalError(1054, "Unknown column")})
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    with pytest.raises(ConfigError, match="needs an update"):
        db_mysql.start()


def test_start_ok(env, monkeypatch):
    s = started(env, monkeypatch, FakeConn(dict(MARKED)))
    assert db_mysql.current_settings() is s
    db_mysql.stop()
    with pytest.raises(ConfigError):
        db_mysql.current_settings()


# ------------------------------------------------------------ reading receipts
def row(rid, amount, status="REMITTED", cheque=None, mode=None, deposit=date(2026, 12, 16)):
    return {"cash_receipt_id": rid, "receipt_number": f"TS{rid}", "amount": Decimal(amount),
            "currency_code": "PKR", "receipt_date": deposit, "deposit_date": deposit,
            "remit_bank_acct_use_id": 11268, "cheque_no": cheque, "mode_of_receipt": mode,
            "comments": "[SFDC: a0B123]", "status": status}


def test_receipts_for_reads_cheque_and_cash(env, monkeypatch):
    conn = FakeConn({**MARKED, "h.status IN": [row(1, "500.00", cheque="10000001"),
                                               row(2, "500.00", cheque="99", mode="ONLINE CASH DEPOSIT")]})
    s = started(env, monkeypatch, conn)
    rs = db_mysql.receipts_for(conn, s, 11268, Decimal("500.00"))
    assert [(r.payment_mode, r.cheque_no, r.sfdc_id) for r in rs] == [("CHEQUE", "10000001", "a0B123"),
                                                                     ("CASH", None, "a0B123")]
    sql, params = conn.log[-1]
    assert "%s" in sql and params == (101, "PKR", "REMITTED", "CLEARED", Decimal("500.00"), 11268)
    assert "FROM ar_cash_receipts_all cr" in sql and "LEFT JOIN hz_cust_accounts" in sql


@pytest.mark.parametrize("bad", [{"status": "REVERSED"}, {"amount": 500.0}, {"amount": Decimal("0.001")},
                                 {"deposit_date": None}])
def test_unsafe_receipt_rows_raise(bad):
    with pytest.raises(SourceDataError):
        db_mysql.receipt_from_row({**row(1, "500.00"), **bad})


# ------------------------------------------------------------ clearing
def clearing_conn(status="REMITTED", amount="500.00", after=None, lines=None):
    current = after if after is not None else [{"cash_receipt_history_id": 77, "status": "CLEARED"}]
    if lines is None:
        lines = [{"source_type": "CASH", "amount_dr": Decimal(amount), "amount_cr": None},
                 {"source_type": "REMITTANCE", "amount_dr": None, "amount_cr": Decimal(amount)}]
    return FakeConn({**MARKED,
                     "FOR UPDATE": [{"receipt_number": "2099001", "amount": Decimal(amount), "status": status,
                                     "cash_receipt_history_id": 5, "pay_from_customer": 9200001,
                                     "customer_site_use_id": 9300001, "account_code_combination_id": 4001}],
                     "UPDATE ar_cash_receipt_history_all": (1, None),
                     "INSERT INTO ar_cash_receipt_history_all": (1, 77),
                     "INSERT INTO ar_distributions_all": (1, 900),
                     "SELECT cash_receipt_history_id, status": current,
                     "SELECT source_type": lines})


def test_clear_writes_rows_as_ebs_does_and_commits(env, monkeypatch):
    conn = clearing_conn()
    started(env, monkeypatch, conn)
    r = db_mysql.clear_in_ebs(1, date(2026, 12, 16), Decimal("500.00"))
    assert r == {"cash_receipt_id": 1, "receipt_number": "2099001", "status_before": "REMITTED",
                 "status_after": "CLEARED", "cash_receipt_history_id": 77}
    assert conn.commits == 1
    sql, params = next((s, p) for s, p in conn.log if s.startswith("UPDATE ar_cash_receipt_history_all"))
    assert "current_record_flag = NULL" in sql and params[0] == 5002 and params[2] == 5   # EBS: NULL, not 'N'
    p = next(p for s, p in conn.log if s.startswith("INSERT INTO ar_cash_receipt_history_all"))
    midnight = datetime(2026, 12, 16)
    assert p[:8] == (1, "CLEARED", midnight, Decimal("500.00"), "N", midnight, 4002, Decimal("500.00"))
    assert p[8] == p[10] == 5002 and p[12:] == (5, 101)          # matcher user; previous row 5; org
    lines = [p for s, p in conn.log if s.startswith("INSERT INTO ar_distributions_all")]
    assert [(q[0], q[1], q[2], q[3], q[4]) for q in lines] == [
        (77, "CASH", 4002, Decimal("500.00"), None), (77, "REMITTANCE", 4001, None, Decimal("500.00"))]
    assert lines[0][-2:] == (9200001, 9300001)


@pytest.mark.parametrize("conn_args, message", [
    ({"status": "CLEARED"}, "not REMITTED"),
    ({"amount": "499.99"}, "differs"),
    ({"after": [{"cash_receipt_history_id": 5, "status": "REMITTED"}]}, "exactly one current CLEARED"),
    ({"lines": [{"source_type": "CASH", "amount_dr": Decimal("500.00"), "amount_cr": None}]}, "Cr REMITTANCE"),
])
def test_clear_refusals_roll_back(env, monkeypatch, conn_args, message):
    conn = clearing_conn(**conn_args)
    started(env, monkeypatch, conn)
    with pytest.raises(db_mysql.ClearError, match=message) as e:
        db_mysql.clear_in_ebs(1, date(2026, 12, 16), Decimal("500.00"))
    assert conn.commits == 0 and conn.rollbacks >= 1
    assert e.value.details["status_after"] == e.value.details["status_before"]


def test_clear_locked_receipt(env, monkeypatch):
    conn = clearing_conn()
    conn.answers["FOR UPDATE"] = pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")
    started(env, monkeypatch, conn)
    with pytest.raises(db_mysql.ClearError, match="locked"):
        db_mysql.clear_in_ebs(1, date(2026, 12, 16), Decimal("500.00"))
    assert conn.commits == 0


def test_clear_refused_in_shadow_mode(env, monkeypatch):
    env(MYSQL_CLEARING="false")
    started(env, monkeypatch, clearing_conn())
    with pytest.raises(ConfigError, match="Clearing is off"):
        db_mysql.clear_in_ebs(1, date(2026, 12, 16), Decimal("500.00"))


# ------------------------------------------------------------ webhooks.decide on MySQL
@pytest.fixture
def on_mysql(monkeypatch):
    monkeypatch.setattr(webhooks, "db", db_mysql)


def test_decide_clears_a_unique_match(env, monkeypatch, on_mysql):
    conn = clearing_conn(amount="1250000.00")
    conn.answers["h.status IN"] = [row(900001, "1250000.00", cheque="10000001")]
    started(env, monkeypatch, conn)
    out = webhooks.decide(txn("9000000001", "1250000.00", "2026-12-16", cheque_no="10000001"))
    assert (out["decision"], out["cash_receipt_id"], out["status_before"], out["status_after"]) == \
        ("cleared", 900001, "REMITTED", "CLEARED")


def test_decide_shadow_mode_would_clear(env, monkeypatch, on_mysql):
    env(MYSQL_CLEARING="false")
    conn = FakeConn({**MARKED, "h.status IN": [row(900002, "480000.00", mode="ONLINE CASH DEPOSIT")]})
    started(env, monkeypatch, conn)
    out = webhooks.decide(txn("9000000001", "480000.00", "2026-12-16"))
    assert out["decision"] == "would_clear" and not conn.sql("INSERT")


def test_decide_duplicate_and_ambiguous(env, monkeypatch, on_mysql):
    conn = FakeConn(dict(MARKED))
    started(env, monkeypatch, conn)
    conn.answers["h.status IN"] = [row(900003, "300000.00", status="CLEARED", cheque="10000003")]
    assert webhooks.decide(txn("9000000001", "300000.00", "2026-12-16", cheque_no="10000003"))["decision"] \
        == "duplicate"
    conn.answers["h.status IN"] = [row(900004, "100000.00"), row(900005, "100000.00")]
    assert webhooks.decide(txn("9000000001", "100000.00", "2026-12-16"))["decision"] == "ambiguous"


def test_database_down_is_503(env, monkeypatch, on_mysql, client, bank_secrets):
    import time

    from app.security import sign
    started(env, monkeypatch, FakeConn(dict(MARKED)))

    def down(s):
        raise pymysql.err.OperationalError(2003, "Can't connect")
    monkeypatch.setattr(db_mysql, "_open", down)
    monkeypatch.setattr(webhooks, "DB_ERRORS", (pymysql.Error,))
    body = (b'{"txnRef":"T1","accountNumber":"9000000001","accountType":"CD","amount":"500.00",'
            b'"currency":"PKR","type":"CREDIT","valueDate":"2026-12-16"}')
    ts = str(int(time.time()))
    sig = sign(bank_secrets["ABL"], ts, body)
    r = client.post("/webhooks/abl", content=body, headers={"X-Timestamp": ts, "X-Signature": sig})
    assert r.status_code == 503 and "could not be read" in r.json()["detail"]


# ------------------------------------------------------------ webhook log
def test_record_decision_writes_one_row(env, monkeypatch):
    conn = FakeConn(dict(MARKED))
    started(env, monkeypatch, conn)
    db_mysql.record_decision("ABL", b'{"x":1}', 200, {"decision": "cleared"},
                             {"decision": "cleared", "txn_id": "T1", "cash_receipt_id": 900001,
                              "receipt_number": "TS900001", "reason": "Exactly one"})
    sql, params = conn.log[-1]
    assert sql.startswith("INSERT INTO webhook_log") and conn.commits == 1
    assert params[:8] == ("ABL", "T1", 200, "cleared", 900001, "TS900001", "Exactly one", '{"x":1}')
    assert params[8] == hashlib.sha256(b'{"x":1}').hexdigest()
    assert json.loads(params[9])["full"]["cash_receipt_id"] == 900001


def test_record_rejection(env, monkeypatch):
    conn = FakeConn(dict(MARKED))
    started(env, monkeypatch, conn)
    db_mysql.record_decision("ABL", b"x" * 9000, 401, {"status": "rejected", "code": "BAD_SIGNATURE",
                                                     "detail": "Signature does not match"}, None)
    params = conn.log[-1][1]
    assert params[1:4] == (None, 401, "BAD_SIGNATURE") and len(params[7]) == 4000
    assert params[8] == hashlib.sha256(b"x" * 9000).hexdigest()   # hash of the whole body


# ------------------------------------------------------------ manage_mysql
def test_manage_commands_refuse_without_mysql_backend(monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "oracle")
    with pytest.raises(ConfigError, match="not mysql"):
        manage_mysql._db()


def test_setup_refuses_a_database_with_other_tables(env, monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "mysql")
    conn = FakeConn({"SHOW TABLES": [{"Tables_in_x": "users"}, {"Tables_in_x": "tickets"}]})
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    with pytest.raises(ConfigError, match="other tables"):
        manage_mysql.setup()
    assert not conn.sql("CREATE TABLE") and conn.commits == 0


def test_setup_creates_tables_and_marker(env, monkeypatch, capsys):
    monkeypatch.setenv("DB_BACKEND", "mysql")
    conn = FakeConn({"SHOW TABLES": [{"Tables_in_x": "webhook_log"}, {"Tables_in_x": "ar_cash_receipts"},
                                     {"Tables_in_x": "ar_cash_receipt_history"}]})
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    manage_mysql.setup()
    assert conn.sql("DROP TABLE") == ["DROP TABLE ar_cash_receipt_history", "DROP TABLE ar_cash_receipts"]
    created = conn.sql("CREATE TABLE IF NOT EXISTS")
    assert len(created) == 7 and conn.commits == 1
    assert all(f"CREATE TABLE IF NOT EXISTS {t} " in "".join(created) for t in db_mysql.RECEIPT_TABLES)
    assert len(conn.sql("ALTER TABLE webhook_log ADD COLUMN")) == 2      # SHOW COLUMNS found none
    assert ("matcher_meta" in conn.log[-1][0]) and conn.log[-1][1] == ("environment", "TEST")


def test_seed_adds_five_receipts_per_account(env, monkeypatch, capsys):
    monkeypatch.setenv("DB_BACKEND", "mysql")
    monkeypatch.setattr(manage_mysql, "today", lambda: date(2026, 12, 16))
    conn = FakeConn({**MARKED, "SELECT COUNT(*)": [{"n": 0}],
                     "INSERT INTO ar_cash_receipt_history_all": (1, 77), "UPDATE ar_cash": (1, None)})
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    manage_mysql.seed(reset=False)
    receipts = [p for s, p in conn.log if s.startswith("INSERT INTO ar_cash_receipts_all ")]
    history = [p for s, p in conn.log if s.startswith("INSERT INTO ar_cash_receipt_history_all")]
    lines = [p for s, p in conn.log if s.startswith("INSERT INTO ar_distributions_all")]
    dealers = [p for s, p in conn.log if s.startswith("INSERT INTO hz_cust_accounts")]
    # 2 accounts x 5 receipts; 1 CLEARED each (REMITTED + CLEARED rows, 1 + 2 lines)
    assert (len(receipts), len(history), len(lines), len(dealers), conn.commits) == (10, 12, 14, 2, 1)
    assert {p[-1] for p in receipts} == {11268, 11272}
    first = receipts[0]
    assert first[0] == 90000001 and first[9] == "2099001" and first[10] == datetime(2026, 12, 16)
    assert first[11] == "TEST TRADERS ABL - 990001" and first[12:14] == ("ALLIED BANK LIMITED", "10000001")
    assert receipts[2][13] == "2610000003"                     # year prefix + 8 digits, as in EBS
    assert receipts[1][12:14] == (None, None)                  # cash: no drawee bank, no cheque
    assert "90000001" in capsys.readouterr().out


def test_seed_refuses_when_receipts_exist(env, monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "mysql")
    conn = FakeConn({**MARKED, "SELECT COUNT(*)": [{"n": 3}]})
    monkeypatch.setattr(db_mysql, "_open", lambda s: conn)
    with pytest.raises(ConfigError, match="seed --reset"):
        manage_mysql.seed(reset=False)
    assert not conn.sql("DELETE") and conn.commits == 0


def test_make_env_never_overwrites(tmp_path, monkeypatch):
    existing = tmp_path / ".env"
    existing.write_text("KEEP=1\n")
    monkeypatch.setattr(manage_mysql, "ENV_FILE", existing)
    with pytest.raises(ConfigError, match="already exists"):
        manage_mysql.make_env()
    assert existing.read_text() == "KEEP=1\n"


def test_make_env_writes_mysql_only(tmp_path, monkeypatch):
    target = tmp_path / ".env"
    monkeypatch.setattr(manage_mysql, "ENV_FILE", target)
    answers = iter(["acct_matcher_test", "acct_matcher"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(manage_mysql.getpass, "getpass", lambda prompt: "pw-hidden")
    manage_mysql.make_env()
    text = target.read_text(encoding="utf-8")
    assert "DB_BACKEND=mysql" in text and "MYSQL_PASSWORD=pw-hidden" in text
    assert "\nORA_" not in text and text.count("BANK_SECRET_") == 7


# ------------------------------------------------------------ the hosted copy never loads Oracle
def _run(code: str, **env) -> subprocess.CompletedProcess:
    full = {k: v for k, v in os.environ.items() if not k.startswith(("ORA_", "DB_BACKEND"))}
    full.update(env)
    return subprocess.run([sys.executable, "-I", "-c", code], cwd=MATCHER, env=full,
                          capture_output=True, text=True, timeout=60)


BLOCK_ORACLE = ("import sys\n"
                "class Block:\n"
                "    def find_spec(self, name, path=None, target=None):\n"
                "        if name == 'oracledb' or name.startswith('oracledb.'):\n"
                "            raise ImportError('oracledb is blocked in this test')\n"
                "sys.meta_path.insert(0, Block())\n"
                "sys.path.insert(0, '.')\n")


def test_mysql_app_imports_without_oracle_and_has_no_demo():
    r = _run(BLOCK_ORACLE + "from app import main\n"
             "from fastapi.testclient import TestClient\n"
             "c = TestClient(main.app)\n"
             "print(main.store.BACKEND, [m for m in ('oracledb', 'app.db', 'app.demo') if m in sys.modules],\n"
             "      c.get('/demo').status_code, c.post('/webhooks/abl', content=b'{}').status_code)\n",
             DB_BACKEND="mysql")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().splitlines()[-1] == "mysql [] 404 401"


def test_passenger_refuses_without_mysql_backend():
    r = _run("import sys; sys.path.insert(0, '.'); import passenger_wsgi", DB_BACKEND="oracle")
    assert r.returncode != 0 and "hosted MySQL test environment only" in r.stderr


def test_unknown_backend_refuses():
    r = _run("import sys; sys.path.insert(0, '.'); import app.store", DB_BACKEND="postgres")
    assert r.returncode != 0 and "DB_BACKEND must be oracle or mysql" in r.stderr
