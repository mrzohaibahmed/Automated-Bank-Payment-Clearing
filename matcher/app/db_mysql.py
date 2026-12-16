"""MySQL test database (DB_BACKEND=mysql): the hosted TEST environment only.

Never Oracle, never production. This module has no Oracle code and refuses to start when any
Oracle setting is present, so the two setups can't mix.

Tables, in the database named in MYSQL_DATABASE (create them with: python -m app.manage_mysql setup):
  ar_cash_receipts          test copy of AR_CASH_RECEIPTS_ALL: the columns the matcher reads
                            (amount, dates, REMIT_BANK_ACCT_USE_ID, ATTRIBUTE7 cheque no,
                            ATTRIBUTE8 mode of receipt, COMMENTS) plus the dealer code and name
  ar_cash_receipt_history   test copy of AR_CASH_RECEIPT_HISTORY_ALL: status REMITTED / CLEARED,
                            one row per receipt with current_record_flag = 'Y'
  webhook_log               every answered webhook (bank, txn id, HTTP status, decision, body)
  matcher_meta              the marker row environment = TEST; without it the server refuses to start

Clearing (unless MYSQL_CLEARING=false, which answers would_clear like Oracle's shadow mode):
one transaction locks the receipt, re-checks REMITTED and the amount, closes the current
history row and adds a CLEARED row dated the bank's value date, checks that exactly that row
is now current, and commits. Any error rolls everything back.

Connections: a new one per request (PyMySQL, pure Python); nothing is shared between the
processes Passenger starts. Money: DECIMAL(15,2) is read as Decimal, never float.
"""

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
CLEARED_BY = "MATCHER"
LOCK_WAIT_SECONDS = 5
OUR_TABLES = ("matcher_meta", "ar_cash_receipts", "ar_cash_receipt_history", "webhook_log")
# Oracle settings: with DB_BACKEND=mysql none of them may be set (the hosted copy has no Oracle).
ORACLE_SETTINGS = ("ALLOW_EBS_WRITE", "EBS_SCHEMA", "EBS_ORG_ID", "EBS_USER_ID", "EBS_RESP_ID",
                   "EBS_RESP_APPL_ID")

_SFDC_RE = re.compile(r"\[SFDC:\s*([^\]]*?)\s*\]", re.IGNORECASE)

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS matcher_meta (
        k VARCHAR(40) NOT NULL PRIMARY KEY,
        v VARCHAR(200) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS ar_cash_receipts (
        cash_receipt_id BIGINT NOT NULL PRIMARY KEY,
        receipt_number VARCHAR(30) NOT NULL,
        customer_account VARCHAR(30) NULL,
        customer_name VARCHAR(240) NULL,
        amount DECIMAL(15,2) NOT NULL,
        currency_code CHAR(3) NOT NULL DEFAULT 'PKR',
        receipt_date DATE NOT NULL,
        deposit_date DATE NOT NULL,
        remit_bank_acct_use_id BIGINT NOT NULL,
        attribute7 VARCHAR(150) NULL,
        attribute8 VARCHAR(150) NULL,
        comments VARCHAR(2000) NULL,
        KEY ix_receipts_match (remit_bank_acct_use_id, amount)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS ar_cash_receipt_history (
        cash_receipt_history_id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        cash_receipt_id BIGINT NOT NULL,
        status VARCHAR(30) NOT NULL,
        current_record_flag CHAR(1) NOT NULL,
        trx_date DATE NOT NULL,
        gl_date DATE NOT NULL,
        amount DECIMAL(15,2) NOT NULL,
        created_by VARCHAR(40) NOT NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        KEY ix_history_current (cash_receipt_id, current_record_flag),
        CONSTRAINT fk_history_receipt FOREIGN KEY (cash_receipt_id)
            REFERENCES ar_cash_receipts (cash_receipt_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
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
        KEY ix_webhook_log_received (received_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
)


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
    "cr.attribute8 AS mode_of_receipt, cr.comments, cr.customer_account, cr.customer_name, h.status "
    "FROM ar_cash_receipts cr "
    "JOIN ar_cash_receipt_history h ON h.cash_receipt_id = cr.cash_receipt_id "
    " AND h.current_record_flag = 'Y' "
    "WHERE cr.currency_code = %s AND ")


def receipts_for(conn, s: MySqlSettings, use_id: int, amount: Decimal) -> list[Receipt]:
    """REMITTED and CLEARED receipts on this REMIT_BANK_ACCT_USE_ID with exactly this amount.
    Raises SourceDataError if any of them can't be read safely (then nothing is decided)."""
    with conn.cursor() as cur:
        cur.execute(RECEIPT_SQL + "h.status IN (%s, %s) AND cr.amount = %s "
                    "AND cr.remit_bank_acct_use_id = %s ORDER BY cr.cash_receipt_id",
                    (CURRENCY, REMITTED, CLEARED, amount, use_id))
        return [receipt_from_row(r) for r in cur.fetchall()]


def all_receipts(conn) -> list[dict[str, Any]]:
    """Every test receipt with its current status (for manage_mysql status)."""
    with conn.cursor() as cur:
        cur.execute(RECEIPT_SQL + "1 = 1 ORDER BY cr.cash_receipt_id", (CURRENCY,))
        return list(cur.fetchall())


# ================================================================ clearing
class ClearError(Exception):
    """Clearing failed and was rolled back (nothing changed)."""

    def __init__(self, message: str, details: dict[str, Any]):
        super().__init__(message)
        self.details = details


LOCK_ERRORS = (1205, 3572)   # lock wait timeout (MySQL and MariaDB), NOWAIT (MySQL 8)


def _lock_receipt(cur, rid: int) -> dict[str, Any] | None:
    cur.execute(f"SET SESSION innodb_lock_wait_timeout = {LOCK_WAIT_SECONDS}")
    cur.execute("SELECT cr.receipt_number, cr.amount, h.status, h.cash_receipt_history_id "
                "FROM ar_cash_receipts cr "
                "JOIN ar_cash_receipt_history h ON h.cash_receipt_id = cr.cash_receipt_id "
                " AND h.current_record_flag = 'Y' "
                "WHERE cr.cash_receipt_id = %s FOR UPDATE", (rid,))
    rows = list(cur.fetchall())
    if len(rows) > 1:
        raise ClearError(f"Receipt {rid} has {len(rows)} current history rows; nothing changed",
                         {"cash_receipt_id": rid, "receipt_number": None, "status_before": None,
                          "status_after": None})
    return rows[0] if rows else None


def clear_in_ebs(cash_receipt_id: int, value_date: date, amount: Decimal) -> dict[str, Any]:
    """Clear one TEST receipt in MySQL, all or nothing (same name and answer as the Oracle one).

    Lock -> re-check REMITTED and amount -> close the current history row -> add a CLEARED row
    (trx/GL date = the bank's value date) -> check it is the one current row -> COMMIT.
    Any error: ROLLBACK and ClearError (nothing changed). Returns status before/after.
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
                cur.execute("UPDATE ar_cash_receipt_history SET current_record_flag = 'N' "
                            "WHERE cash_receipt_history_id = %s AND current_record_flag = 'Y'",
                            (locked["cash_receipt_history_id"],))
                if cur.rowcount != 1:
                    raise ClearError(f"The current history row of receipt {cash_receipt_id} changed; "
                                     "rolled back", details)
                cur.execute("INSERT INTO ar_cash_receipt_history (cash_receipt_id, status, "
                            "current_record_flag, trx_date, gl_date, amount, created_by) "
                            "VALUES (%s, %s, 'Y', %s, %s, %s, %s)",
                            (cash_receipt_id, CLEARED, value_date, value_date, amount, CLEARED_BY))
                crh_id = cur.lastrowid
                cur.execute("SELECT cash_receipt_history_id, status FROM ar_cash_receipt_history "
                            "WHERE cash_receipt_id = %s AND current_record_flag = 'Y'", (cash_receipt_id,))
                current = list(cur.fetchall())
                if (len(current) != 1 or current[0]["status"] != CLEARED
                        or int(current[0]["cash_receipt_history_id"]) != int(crh_id)):
                    details["status_after"] = ",".join(str(r["status"]) for r in current) or None
                    raise ClearError(f"After clearing, receipt {cash_receipt_id} does not have exactly "
                                     "one current CLEARED row; rolled back", details)
                details["cash_receipt_history_id"] = int(crh_id)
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
    with connection("log") as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO webhook_log (bank, txn_id, http_status, decision, cash_receipt_id, "
                        "receipt_number, reason, body) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (bank[:20], str(txn_id)[:100] if txn_id else None,
                         status, result.get("decision") or answer.get("code"),
                         result.get("cash_receipt_id"), result.get("receipt_number"),
                         (str(reason)[:2000] if reason else None),
                         body[:_MAX_LOGGED].decode("utf-8", "replace")))
        conn.commit()
