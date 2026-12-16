"""MySQL test database (DB_BACKEND=mysql): the hosted TEST environment only.

Never Oracle, never production. This module has no Oracle code and refuses to start when any
Oracle setting is present, so the two setups can't mix.

The receipt tables copy Oracle EBS: same table and column names, the same types (NUMBER(15) ->
BIGINT, NUMBER -> DECIMAL(15,2), VARCHAR2(n) -> VARCHAR(n), DATE -> DATETIME), and rows written
the way EBS writes them. Only the columns the matcher and EBS's cash management use are copied
(EBS has many more). All ids and values are made up; nothing is copied from Oracle.

Tables, in the database named in MYSQL_DATABASE (create them with: python -m app.manage_mysql setup):
  ar_cash_receipts_all          AR_CASH_RECEIPTS_ALL: status UNAPP, type CASH, ATTRIBUTE7 cheque no,
                                ATTRIBUTE6 drawee bank, COMMENTS "DEALER NAME - dealer code",
                                PAY_FROM_CUSTOMER -> hz_cust_accounts
  ar_cash_receipt_history_all   AR_CASH_RECEIPT_HISTORY_ALL: REMITTED, then CLEARED; the current
                                row has current_record_flag 'Y', the earlier ones NULL
  ar_distributions_all          AR_DISTRIBUTIONS_ALL (source_table CRH): Dr REMITTANCE when
                                remitted; Dr CASH and Cr REMITTANCE when cleared
  hz_cust_accounts, hz_parties  the dealers: ACCOUNT_NUMBER is the 6-digit dealer code
  webhook_log                   (not in EBS) every answered webhook: the test page's log
  matcher_meta                  (not in EBS) the marker row environment = TEST; without it the
                                server refuses to start

Clearing (unless MYSQL_CLEARING=false, which answers would_clear like Oracle's shadow mode) does
what ARP_CASHBOOK.clear does in EBS, in one transaction: lock the receipt, re-check REMITTED and
the amount, set the current history row's current_record_flag to NULL, add a CLEARED row (trx
and GL date = the bank's value date, prv_stat_cash_receipt_hist_id = the REMITTED row) with its
Dr CASH / Cr REMITTANCE distributions, check them as the Oracle code does, and commit. Any error
rolls everything back.

Connections: a new one per request (PyMySQL, pure Python); nothing is shared between the
processes Passenger starts. Money: DECIMAL(15,2) is read as Decimal, never float.
"""

import hashlib
import json
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pymysql
from pymysql.cursors import DictCursor

from .config import ConfigError, account_key, bank_accounts
from .models import CLEARED, REMITTED, Receipt, SourceDataError

log = logging.getLogger("matcher.mysql")

CURRENCY = "PKR"
MARKER = ("environment", "TEST")
LOCK_WAIT_SECONDS = 5
# Made-up EBS ids, in the shape EBS uses (never the real ones).
ORG_ID = 101
SET_OF_BOOKS_ID = 2001
RECEIPT_METHOD_ID = 2001
SEED_USER_ID = 5001          # "the cashier": enters the test receipts (created_by)
MATCHER_USER_ID = 5002       # the matcher's EBS user: the CLEARED rows it adds
REMITTANCE_CCID = 4001       # GL account of the REMITTANCE line
CASH_CCID = 4002             # GL account of the CASH line
FIRST_ID = 90000001          # history ids and distribution line ids start here
RECEIPT_TABLES = ("ar_cash_receipts_all", "ar_cash_receipt_history_all", "ar_distributions_all",
                  "hz_cust_accounts", "hz_parties")
OUR_TABLES = ("matcher_meta", *RECEIPT_TABLES, "webhook_log")
# The first version's simplified tables (test data only): setup drops them.
OLD_TABLES = ("ar_cash_receipt_history", "ar_cash_receipts")
# Oracle settings: with DB_BACKEND=mysql none of them may be set (the hosted copy has no Oracle).
ORACLE_SETTINGS = ("ALLOW_EBS_WRITE", "EBS_SCHEMA", "EBS_ORG_ID", "EBS_USER_ID", "EBS_RESP_ID",
                   "EBS_RESP_APPL_ID")

_SFDC_RE = re.compile(r"\[SFDC:\s*([^\]]*?)\s*\]", re.IGNORECASE)

_TABLE = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS matcher_meta (
        k VARCHAR(40) NOT NULL PRIMARY KEY,
        v VARCHAR(200) NOT NULL
    )""" + _TABLE,
    """CREATE TABLE IF NOT EXISTS hz_parties (
        party_id BIGINT NOT NULL PRIMARY KEY,
        party_number VARCHAR(30) NOT NULL,
        party_name VARCHAR(360) NOT NULL,
        party_type VARCHAR(30) NOT NULL,
        status VARCHAR(1) NOT NULL,
        created_by BIGINT NOT NULL,
        creation_date DATETIME NOT NULL
    )""" + _TABLE,
    """CREATE TABLE IF NOT EXISTS hz_cust_accounts (
        cust_account_id BIGINT NOT NULL PRIMARY KEY,
        party_id BIGINT NOT NULL,
        account_number VARCHAR(30) NOT NULL,
        creation_date DATETIME NOT NULL,
        created_by BIGINT NOT NULL,
        status VARCHAR(1) NOT NULL,
        account_name VARCHAR(240) NULL,
        UNIQUE KEY hz_cust_accounts_u2 (account_number)
    )""" + _TABLE,
    """CREATE TABLE IF NOT EXISTS ar_cash_receipts_all (
        cash_receipt_id BIGINT NOT NULL PRIMARY KEY,
        last_updated_by BIGINT NOT NULL,
        last_update_date DATETIME NOT NULL,
        created_by BIGINT NOT NULL,
        creation_date DATETIME NOT NULL,
        amount DECIMAL(15,2) NOT NULL,
        set_of_books_id BIGINT NOT NULL,
        currency_code VARCHAR(15) NOT NULL,
        pay_from_customer BIGINT NULL,
        status VARCHAR(30) NULL,
        type VARCHAR(20) NULL,
        receipt_number VARCHAR(30) NULL,
        receipt_date DATETIME NOT NULL,
        comments VARCHAR(2000) NULL,
        attribute_category VARCHAR(30) NULL,
        attribute6 VARCHAR(150) NULL,
        attribute7 VARCHAR(150) NULL,
        attribute8 VARCHAR(150) NULL,
        customer_site_use_id BIGINT NULL,
        deposit_date DATETIME NULL,
        receipt_method_id BIGINT NOT NULL,
        org_id BIGINT NULL,
        remit_bank_acct_use_id BIGINT NULL,
        KEY ar_cash_receipts_match (remit_bank_acct_use_id, amount)
    )""" + _TABLE,
    """CREATE TABLE IF NOT EXISTS ar_cash_receipt_history_all (
        cash_receipt_history_id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        cash_receipt_id BIGINT NOT NULL,
        status VARCHAR(30) NOT NULL,
        trx_date DATETIME NOT NULL,
        amount DECIMAL(15,2) NOT NULL,
        first_posted_record_flag VARCHAR(1) NOT NULL,
        postable_flag VARCHAR(1) NOT NULL,
        factor_flag VARCHAR(1) NOT NULL,
        gl_date DATETIME NOT NULL,
        current_record_flag VARCHAR(1) NULL,
        batch_id BIGINT NULL,
        account_code_combination_id BIGINT NULL,
        reversal_gl_date DATETIME NULL,
        reversal_cash_receipt_hist_id BIGINT NULL,
        gl_posted_date DATETIME NULL,
        acctd_amount DECIMAL(15,2) NOT NULL,
        created_by BIGINT NOT NULL,
        creation_date DATETIME NOT NULL,
        last_updated_by BIGINT NOT NULL,
        last_update_date DATETIME NOT NULL,
        last_update_login BIGINT NULL,
        prv_stat_cash_receipt_hist_id BIGINT NULL,
        org_id BIGINT NULL,
        KEY ar_cash_receipt_history_n1 (cash_receipt_id, current_record_flag)
    ) AUTO_INCREMENT=""" + str(FIRST_ID) + _TABLE,
    """CREATE TABLE IF NOT EXISTS ar_distributions_all (
        line_id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        source_id BIGINT NOT NULL,
        source_table VARCHAR(10) NOT NULL,
        source_type VARCHAR(30) NOT NULL,
        code_combination_id BIGINT NOT NULL,
        amount_dr DECIMAL(15,2) NULL,
        amount_cr DECIMAL(15,2) NULL,
        acctd_amount_dr DECIMAL(15,2) NULL,
        acctd_amount_cr DECIMAL(15,2) NULL,
        creation_date DATETIME NOT NULL,
        created_by BIGINT NOT NULL,
        last_updated_by BIGINT NOT NULL,
        last_update_date DATETIME NOT NULL,
        org_id BIGINT NULL,
        source_table_secondary VARCHAR(10) NULL,
        source_id_secondary BIGINT NULL,
        currency_code VARCHAR(15) NULL,
        third_party_id BIGINT NULL,
        third_party_sub_id BIGINT NULL,
        KEY ar_distributions_n1 (source_table, source_id)
    ) AUTO_INCREMENT=""" + str(FIRST_ID) + _TABLE,
    """CREATE TABLE IF NOT EXISTS webhook_log (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        received_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        bank VARCHAR(20) NOT NULL,
        txn_id VARCHAR(100) NULL,
        http_status SMALLINT NOT NULL,
        decision VARCHAR(40) NULL,
        cash_receipt_id BIGINT NULL,
        receipt_number VARCHAR(30) NULL,
        reason VARCHAR(2000) NULL,
        body TEXT NULL,
        body_sha256 CHAR(64) NULL,
        result_json MEDIUMTEXT NULL,
        KEY ix_webhook_log_received (received_at),
        KEY ix_webhook_log_body (body_sha256)
    )""" + _TABLE,
)
# Columns added after the first version: setup adds them to an existing table.
UPGRADES = (("webhook_log", "body_sha256", "CHAR(64) NULL"),
            ("webhook_log", "result_json", "MEDIUMTEXT NULL"))


def now() -> datetime:
    """Now in Pakistan, to the second, as EBS stamps creation_date (the host may be elsewhere)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Karachi")).replace(tzinfo=None, microsecond=0)
    except Exception:  # noqa: BLE001  (no time zone data: the server's clock)
        return datetime.now().replace(microsecond=0)


def midnight(day: date) -> datetime:
    """A day as EBS stores it in a DATE column: that day at 00:00:00."""
    return datetime(day.year, day.month, day.day)


# ================================================================ settings
@dataclass(frozen=True)
class MySqlSettings:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    database: str
    accounts: dict                  # (bank, account digits) -> REMIT_BANK_ACCT_USE_ID
    clearing: bool                  # False = shadow mode (would_clear)

    @property
    def clear(self) -> str | None:
        """Like Oracle's: None means shadow mode (webhooks.decide checks `s.clear is None`)."""
        return "MYSQL" if self.clearing else None

    @property
    def shadow_reason(self) -> str:
        return "" if self.clearing else "MYSQL_CLEARING is false"

    @property
    def mode(self) -> str:
        return "WRITE" if self.clearing else "SHADOW"

    def use_id(self, bank: str, account_no: str) -> int | None:
        key = account_key(account_no)
        return self.accounts.get((bank, key)) if key else None


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def oracle_settings_present() -> list[str]:
    """Oracle settings that have a value (ORA_* and the EBS write settings)."""
    return sorted(k for k, v in os.environ.items()
                  if v.strip() and (k.startswith("ORA_") or k in ORACLE_SETTINGS))


def settings() -> MySqlSettings:
    """All MySQL settings. Raises ConfigError with what is missing or wrong."""
    oracle = oracle_settings_present()
    if oracle:
        raise ConfigError("DB_BACKEND=mysql but Oracle settings are set: " + ", ".join(oracle)
                          + ". The hosted test environment must have no Oracle settings. Refused.")
    need = [k for k in ("MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD") if not _env(k)]
    if need:
        raise ConfigError("Missing: " + ", ".join(need))
    port = _env("MYSQL_PORT") or "3306"
    if not port.isdigit():
        raise ConfigError(f"MYSQL_PORT must be a number, not {port!r}")
    clearing = _env("MYSQL_CLEARING").lower() or "true"
    if clearing not in ("true", "false"):
        raise ConfigError(f"MYSQL_CLEARING must be true or false, not {clearing!r}")
    return MySqlSettings(_env("MYSQL_HOST") or "localhost", int(port), _env("MYSQL_USER"),
                         _env("MYSQL_PASSWORD"), _env("MYSQL_DATABASE"), bank_accounts(),
                         clearing == "true")


# ================================================================ connections
_state: dict[str, Any] = {"settings": None}


def _open(s: MySqlSettings):
    """The one place that opens connections (tests replace it)."""
    return pymysql.connect(host=s.host, port=s.port, user=s.user, password=s.password,
                           database=s.database, charset="utf8mb4", autocommit=False,
                           cursorclass=DictCursor, connect_timeout=5, read_timeout=30,
                           write_timeout=30)


def check_test_database(conn, s: MySqlSettings) -> tuple[str, str, str]:
    """Refuse unless the connection is on MYSQL_DATABASE and it holds the TEST marker row."""
    with conn.cursor() as cur:
        cur.execute("SELECT DATABASE() AS db")
        name = (cur.fetchone() or {}).get("db") or ""
        if name != s.database:
            raise ConfigError(f"Connected to database {name!r}, not MYSQL_DATABASE {s.database!r}. Refused.")
        try:
            cur.execute("SELECT v FROM matcher_meta WHERE k = %s", (MARKER[0],))
            row = cur.fetchone()
        except pymysql.err.ProgrammingError as exc:
            raise ConfigError(f"Database {name} has no matcher tables (run: python -m app.manage_mysql "
                              f"setup): {exc}") from exc
    if not row or row["v"] != MARKER[1]:
        raise ConfigError(f"Database {name} is not marked as the matcher's TEST database "
                          "(run: python -m app.manage_mysql setup). Refused.")
    with conn.cursor() as cur:
        try:
            for table in RECEIPT_TABLES:
                cur.execute(f"SELECT 1 FROM {table} LIMIT 0")
            cur.execute("SELECT " + ", ".join(col for _, col, _ in UPGRADES) + " FROM webhook_log LIMIT 0")
        except pymysql.err.MySQLError as exc:
            raise ConfigError(f"Database {name} needs an update (run: python -m app.manage_mysql setup): "
                              f"{exc}") from exc
    return name.upper(), "MYSQL", s.host.upper()


def start(s: MySqlSettings | None = None) -> MySqlSettings:
    """Check the settings and the database once, or refuse (the server does not start)."""
    s = s or settings()
    conn = _open(s)
    try:
        check_test_database(conn, s)
    finally:
        conn.close()
    _state["settings"] = s
    log.info("Connected to the MySQL TEST database %s on %s as %s; %s mode%s", s.database, s.host,
             s.user, s.mode, "" if s.clearing else f" ({s.shadow_reason})")
    return s


def stop() -> None:
    _state["settings"] = None


def current_settings() -> MySqlSettings:
    if _state["settings"] is None:
        raise ConfigError("The MySQL test database is not connected (the server did not start properly)")
    return _state["settings"]


@contextmanager
def connection(kind: str = "read") -> Iterator[Any]:
    """A new connection. Anything not committed is rolled back when it closes."""
    conn = _open(current_settings())
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()


# ================================================================ reading receipts
def sfdc_id(comments: str | None) -> str | None:
    m = _SFDC_RE.search(comments or "")
    return (m.group(1) or None) if m else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = (format(value, "f") if isinstance(value, Decimal) else str(value)).strip()
    return text or None


def _money(value: Any, what: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise SourceDataError(f"{what}: amount {value!r} is not a DECIMAL")
    amount = Decimal(value)
    if amount != amount.quantize(Decimal("0.01")) or amount <= 0:
        raise SourceDataError(f"{what}: amount {amount} is not a positive amount in paisa")
    return amount.quantize(Decimal("0.01"))


def _day(value: Any, what: str, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise SourceDataError(f"{what}: {name} {value!r} is not a DATE" if value is not None
                          else f"{what}: {name} is empty")


def _int(value: Any, what: str, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)) or value != int(value):
        raise SourceDataError(f"{what}: {name} {value!r} is not a whole number")
    return int(value)


def payment_mode(row: dict[str, Any]) -> str:
    """As in EBS: ONLINE CASH DEPOSIT in ATTRIBUTE8 is cash; else a cheque number makes a cheque."""
    if (_text(row.get("mode_of_receipt")) or "").upper() == "ONLINE CASH DEPOSIT":
        return "CASH"
    return "CHEQUE" if _text(row.get("cheque_no")) else "CASH"


def receipt_from_row(row: dict[str, Any]) -> Receipt:
    rid = row.get("cash_receipt_id")
    if rid is None:
        raise SourceDataError("A receipt has no cash_receipt_id")
    what = f"Test receipt {_text(rid)} ({_text(row.get('receipt_number')) or 'no number'})"
    status = _text(row.get("status"))
    if status not in (REMITTED, CLEARED):
        raise SourceDataError(f"{what}: unexpected status {status!r}")
    mode = payment_mode(row)
    return Receipt(
        cash_receipt_id=_int(rid, what, "cash_receipt_id"),
        receipt_number=_text(row.get("receipt_number")),
        amount=_money(row.get("amount"), what), payment_mode=mode,
        receipt_date=_day(row.get("receipt_date"), what, "receipt_date"),
        deposit_date=_day(row.get("deposit_date"), what, "deposit_date"),
        cheque_no=_text(row.get("cheque_no")) if mode == "CHEQUE" else None,
        remit_bank_acct_use_id=_int(row.get("remit_bank_acct_use_id"), what, "remit_bank_acct_use_id"),
        status=status, sfdc_id=sfdc_id(row.get("comments")))


RECEIPT_SQL = (
    "SELECT cr.cash_receipt_id, cr.receipt_number, cr.amount, cr.currency_code, cr.receipt_date, "
    "cr.deposit_date, cr.remit_bank_acct_use_id, cr.attribute7 AS cheque_no, "
    "cr.attribute8 AS mode_of_receipt, cr.attribute6 AS drawee_bank, cr.comments, "
    "ca.account_number AS customer_account, p.party_name AS customer_name, h.status "
    "FROM ar_cash_receipts_all cr "
    "JOIN ar_cash_receipt_history_all h ON h.cash_receipt_id = cr.cash_receipt_id "
    " AND h.current_record_flag = 'Y' "
    "LEFT JOIN hz_cust_accounts ca ON ca.cust_account_id = cr.pay_from_customer "
    "LEFT JOIN hz_parties p ON p.party_id = ca.party_id "
    "WHERE cr.org_id = %s AND cr.currency_code = %s AND ")


def receipts_for(conn, s: MySqlSettings, use_id: int, amount: Decimal) -> list[Receipt]:
    """REMITTED and CLEARED receipts on this REMIT_BANK_ACCT_USE_ID with exactly this amount.
    Raises SourceDataError if any of them can't be read safely (then nothing is decided)."""
    with conn.cursor() as cur:
        cur.execute(RECEIPT_SQL + "h.status IN (%s, %s) AND cr.amount = %s "
                    "AND cr.remit_bank_acct_use_id = %s ORDER BY cr.cash_receipt_id",
                    (ORG_ID, CURRENCY, REMITTED, CLEARED, amount, use_id))
        return [receipt_from_row(r) for r in cur.fetchall()]


def receipt_history(conn, rid: int) -> list[dict[str, Any]]:
    """Every AR_CASH_RECEIPT_HISTORY_ALL row of one receipt, oldest first."""
    with conn.cursor() as cur:
        cur.execute("SELECT cash_receipt_history_id, status, current_record_flag, trx_date, gl_date, amount, "
                    "acctd_amount, first_posted_record_flag, postable_flag, prv_stat_cash_receipt_hist_id, "
                    "account_code_combination_id, created_by, creation_date "
                    "FROM ar_cash_receipt_history_all WHERE cash_receipt_id = %s AND org_id = %s "
                    "ORDER BY cash_receipt_history_id", (rid, ORG_ID))
        return list(cur.fetchall())


def receipt_distributions(conn, rid: int) -> list[dict[str, Any]]:
    """The AR_DISTRIBUTIONS_ALL lines (source_table CRH) of all of one receipt's history rows."""
    with conn.cursor() as cur:
        cur.execute("SELECT d.line_id, d.source_id AS cash_receipt_history_id, d.source_type, "
                    "d.amount_dr, d.amount_cr, d.code_combination_id "
                    "FROM ar_distributions_all d "
                    "JOIN ar_cash_receipt_history_all h ON h.cash_receipt_history_id = d.source_id "
                    "WHERE d.source_table = 'CRH' AND h.cash_receipt_id = %s AND d.org_id = %s "
                    "ORDER BY d.source_id, d.line_id", (rid, ORG_ID))
        return list(cur.fetchall())


def all_receipts(conn) -> list[dict[str, Any]]:
    """Every test receipt with its current status (for manage_mysql status and the test page)."""
    with conn.cursor() as cur:
        cur.execute(RECEIPT_SQL + "1 = 1 ORDER BY cr.cash_receipt_id", (ORG_ID, CURRENCY))
        return list(cur.fetchall())


# ================================================================ writing rows as EBS does
def add_history(cur, rid: int, status: str, day: date, amount: Decimal, ccid: int, user: int,
                at: datetime, previous: int | None) -> int:
    """One AR_CASH_RECEIPT_HISTORY_ALL row, current ('Y'). Returns its id."""
    cur.execute("INSERT INTO ar_cash_receipt_history_all (cash_receipt_id, status, trx_date, amount, "
                "first_posted_record_flag, postable_flag, factor_flag, gl_date, current_record_flag, "
                "account_code_combination_id, acctd_amount, created_by, creation_date, last_updated_by, "
                "last_update_date, prv_stat_cash_receipt_hist_id, org_id) "
                "VALUES (%s, %s, %s, %s, %s, 'Y', 'N', %s, 'Y', %s, %s, %s, %s, %s, %s, %s, %s)",
                (rid, status, midnight(day), amount, "N" if previous else "Y", midnight(day), ccid, amount,
                 user, at, user, at, previous, ORG_ID))
    return int(cur.lastrowid)


def add_distribution(cur, crh_id: int, source_type: str, ccid: int, dr: Decimal | None,
                     cr: Decimal | None, customer: int | None, site: int | None, user: int,
                     at: datetime) -> None:
    """One AR_DISTRIBUTIONS_ALL line of a history row (source_table CRH)."""
    cur.execute("INSERT INTO ar_distributions_all (source_id, source_table, source_type, code_combination_id, "
                "amount_dr, amount_cr, acctd_amount_dr, acctd_amount_cr, creation_date, created_by, "
                "last_updated_by, last_update_date, org_id, currency_code, third_party_id, third_party_sub_id) "
                "VALUES (%s, 'CRH', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (crh_id, source_type, ccid, dr, cr, dr, cr, at, user, user, at, ORG_ID, CURRENCY,
                 customer, site))


def close_history(cur, crh_id: int, user: int, at: datetime) -> int:
    """The current history row stops being current: current_record_flag NULL, as in EBS."""
    cur.execute("UPDATE ar_cash_receipt_history_all SET current_record_flag = NULL, last_updated_by = %s, "
                "last_update_date = %s WHERE cash_receipt_history_id = %s AND current_record_flag = 'Y'",
                (user, at, crh_id))
    return cur.rowcount


def add_cleared(cur, rid: int, remitted: dict[str, Any], day: date, amount: Decimal, user: int,
                at: datetime) -> int:
    """After close_history: the CLEARED row (pointing at the REMITTED one) with its Dr CASH and
    Cr REMITTANCE lines, as ARP_CASHBOOK.clear writes them. Returns the new history id."""
    crh_id = add_history(cur, rid, CLEARED, day, amount, CASH_CCID, user, at,
                         int(remitted["cash_receipt_history_id"]))
    customer, site = remitted.get("pay_from_customer"), remitted.get("customer_site_use_id")
    add_distribution(cur, crh_id, "CASH", CASH_CCID, amount, None, customer, site, user, at)
    add_distribution(cur, crh_id, "REMITTANCE", remitted.get("account_code_combination_id") or REMITTANCE_CCID,
                     None, amount, customer, site, user, at)
    return crh_id


# ================================================================ clearing
class ClearError(Exception):
    """Clearing failed and was rolled back (nothing changed)."""

    def __init__(self, message: str, details: dict[str, Any]):
        super().__init__(message)
        self.details = details


LOCK_ERRORS = (1205, 3572)   # lock wait timeout (MySQL and MariaDB), NOWAIT (MySQL 8)


def _lock_receipt(cur, rid: int) -> dict[str, Any] | None:
    cur.execute(f"SET SESSION innodb_lock_wait_timeout = {LOCK_WAIT_SECONDS}")
    cur.execute("SELECT cr.receipt_number, cr.amount, cr.pay_from_customer, cr.customer_site_use_id, "
                "h.status, h.cash_receipt_history_id, h.account_code_combination_id "
                "FROM ar_cash_receipts_all cr "
                "JOIN ar_cash_receipt_history_all h ON h.cash_receipt_id = cr.cash_receipt_id "
                " AND h.current_record_flag = 'Y' "
                "WHERE cr.cash_receipt_id = %s AND cr.org_id = %s FOR UPDATE", (rid, ORG_ID))
    rows = list(cur.fetchall())
    if len(rows) > 1:
        raise ClearError(f"Receipt {rid} has {len(rows)} current history rows; nothing changed",
                         {"cash_receipt_id": rid, "receipt_number": None, "status_before": None,
                          "status_after": None})
    return rows[0] if rows else None


def _check_cleared(cur, rid: int, crh_id: int, amount: Decimal, details: dict[str, Any]) -> None:
    """As the Oracle code checks after ARP_CASHBOOK.clear: exactly one current history row, the new
    CLEARED one, with one Dr CASH and one Cr REMITTANCE line of the amount. Else ClearError."""
    cur.execute("SELECT cash_receipt_history_id, status FROM ar_cash_receipt_history_all "
                "WHERE cash_receipt_id = %s AND current_record_flag = 'Y'", (rid,))
    current = list(cur.fetchall())
    if (len(current) != 1 or current[0]["status"] != CLEARED
            or int(current[0]["cash_receipt_history_id"]) != crh_id):
        details["status_after"] = ",".join(str(r["status"]) for r in current) or None
        raise ClearError(f"After clearing, receipt {rid} does not have exactly one current CLEARED row; "
                         "rolled back", details)
    cur.execute("SELECT source_type, amount_dr, amount_cr FROM ar_distributions_all "
                "WHERE source_table = 'CRH' AND source_id = %s AND org_id = %s", (crh_id, ORG_ID))
    dists = list(cur.fetchall())

    def same(v) -> bool:
        return v is not None and Decimal(v) == amount

    cash = [d for d in dists if d["source_type"] == "CASH" and same(d["amount_dr"])]
    remittance = [d for d in dists if d["source_type"] == "REMITTANCE" and same(d["amount_cr"])]
    if len(cash) != 1 or len(remittance) != 1:
        raise ClearError(f"History row {crh_id} does not have exactly one Dr CASH and one Cr REMITTANCE "
                         f"line of {amount} in ar_distributions_all (found {len(dists)} line(s)); "
                         "rolled back", details)


def clear_in_ebs(cash_receipt_id: int, value_date: date, amount: Decimal) -> dict[str, Any]:
    """Clear one TEST receipt in MySQL, all or nothing (same name and answer as the Oracle one).

    Lock -> re-check REMITTED and amount -> current_record_flag of the REMITTED row to NULL ->
    CLEARED row (trx/GL date = the bank's value date) with Dr CASH / Cr REMITTANCE lines ->
    check them -> COMMIT. Any error: ROLLBACK and ClearError (nothing changed).
    """
    s = current_settings()
    if not s.clearing:
        raise ConfigError("Clearing is off (MYSQL_CLEARING=false)")
    details: dict[str, Any] = {"cash_receipt_id": cash_receipt_id, "receipt_number": None,
                               "status_before": None, "status_after": None}
    with connection("clear") as conn:
        try:
            with conn.cursor() as cur:
                try:
                    locked = _lock_receipt(cur, cash_receipt_id)
                except pymysql.err.OperationalError as exc:
                    if exc.args and exc.args[0] in LOCK_ERRORS:
                        raise ClearError(f"Receipt {cash_receipt_id} is locked by another request; "
                                         "nothing changed", details) from exc
                    raise
                if locked is None:
                    raise ClearError(f"Receipt {cash_receipt_id} not found", details)
                details.update(receipt_number=locked["receipt_number"], status_before=locked["status"],
                               status_after=locked["status"])
                if locked["status"] != REMITTED:
                    raise ClearError(f"Receipt {cash_receipt_id} is {locked['status']}, not REMITTED; "
                                     "nothing changed", details)
                if Decimal(locked["amount"]) != amount:
                    raise ClearError(f"Receipt amount {locked['amount']} differs from {amount}; "
                                     "nothing changed", details)
                at = now()
                if close_history(cur, int(locked["cash_receipt_history_id"]), MATCHER_USER_ID, at) != 1:
                    raise ClearError(f"The current history row of receipt {cash_receipt_id} changed; "
                                     "rolled back", details)
                crh_id = add_cleared(cur, cash_receipt_id, locked, value_date, amount, MATCHER_USER_ID, at)
                _check_cleared(cur, cash_receipt_id, crh_id, amount, details)
                details["cash_receipt_history_id"] = crh_id
            conn.commit()
            details["status_after"] = CLEARED
            return details
        except ClearError:
            conn.rollback()
            details["status_after"] = details["status_before"]
            raise
        except Exception as exc:
            conn.rollback()
            details["status_after"] = details["status_before"]
            raise ClearError(f"Clearing receipt {cash_receipt_id} failed and was rolled back: {exc}",
                             details) from exc


# ================================================================ webhook log
_MAX_LOGGED = 4000


def record_decision(bank: str, body: bytes, status: int, answer: dict[str, Any],
                    full: dict[str, Any] | None) -> None:
    """A webhooks.listeners observer: one webhook_log row per answered request. A failure here
    is logged by webhooks._notify and never changes the bank's answer."""
    result = full or answer
    reason = result.get("reason") or answer.get("detail") or answer.get("code")
    txn_id = result.get("txn_id")
    stored = json.dumps({"answer": answer, "full": full}, default=str)
    with connection("log") as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO webhook_log (bank, txn_id, http_status, decision, cash_receipt_id, "
                        "receipt_number, reason, body, body_sha256, result_json) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (bank[:20], str(txn_id)[:100] if txn_id else None,
                         status, result.get("decision") or answer.get("code"),
                         result.get("cash_receipt_id"), result.get("receipt_number"),
                         (str(reason)[:2000] if reason else None),
                         body[:_MAX_LOGGED].decode("utf-8", "replace"),
                         hashlib.sha256(body).hexdigest(), stored))
        conn.commit()


def recent_webhooks(conn, limit: int = 50) -> list[dict[str, Any]]:
    """The newest webhook_log rows (without body and result)."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, received_at, bank, txn_id, http_status, decision, cash_receipt_id, "
                    "receipt_number, reason FROM webhook_log ORDER BY id DESC LIMIT %s", (int(limit),))
        return list(cur.fetchall())


def webhook_by_body(conn, body_sha256: str) -> dict[str, Any] | None:
    """The newest webhook_log row for exactly this request body, with its stored result."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, received_at, bank, http_status, decision, result_json FROM webhook_log "
                    "WHERE body_sha256 = %s ORDER BY id DESC LIMIT 1", (body_sha256,))
        return cur.fetchone()
