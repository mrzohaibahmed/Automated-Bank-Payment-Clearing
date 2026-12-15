"""All Oracle access: the Oracle EBS TEST database. Never production.

  * Reads EBS AR cash receipts with one fixed query (AR_CASH_RECEIPTS_ALL + the
    current AR_CASH_RECEIPT_HISTORY_ALL row + CE bank account), org_id 82, PKR,
    REMITTED or CLEARED, for one REMIT_BANK_ACCT_USE_ID and exact amount.
    BANK_ACCOUNTS in .env maps the banks' account numbers to that use id.
  * Creates, alters and stores nothing of its own in Oracle.
  * Write mode (ALLOW_EBS_WRITE=true): submits the standard "Automatic Clearing for
    Receipts" concurrent program through FND_REQUEST for the matched receipt's bank
    account and the bank's value date (the clear date), waits for it, and re-reads
    the receipt's status.
  * TEST only: refuses privileged users (APPS, SYS, ...) and any database whose
    name is not ORA_TEST_DB_NAME. The server checks this when it starts.

Money: Oracle NUMBER is fetched as Decimal (never float).
"""

import logging
import os
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import oracledb

from .config import ConfigError, bank_accounts
from .models import CLEARED, REMITTED, BankTxn, Receipt, SourceDataError

log = logging.getLogger("matcher.oracle")

PRIVILEGED_USERS = frozenset({"SYS", "SYSTEM", "APPS", "APPLSYS", "APPLSYSPUB", "SYSADMIN"})
CURRENCY = "PKR"
PROGRAM_NAME = "Automatic Clearing for Receipts"     # its user-visible name in EBS
MAX_ARGS = 100                                        # FND_REQUEST.SUBMIT_REQUEST argument1..100

# Placeholders allowed in EBS_CLEAR_ARGS. Dates are in the EBS canonical form YYYY/MM/DD HH24:MI:SS.
ARG_PLACEHOLDERS = ("remit_bank_acct_use_id", "bank_account_id", "cash_receipt_id", "receipt_number",
                    "receipt_date", "deposit_date", "clear_date", "gl_date", "org_id")

oracledb.defaults.fetch_decimals = True   # every NUMBER as Decimal: money never passes through a float
oracledb.defaults.fetch_lobs = False

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]{0,127}$")
_SFDC_RE = re.compile(r"\[SFDC:\s*([^\]]*?)\s*\]", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")


# ================================================================ settings
@dataclass(frozen=True)
class ClearProgram:
    """How to submit Automatic Clearing for Receipts (write mode only). All from .env."""
    app: str                  # application short name, normally AR
    program: str              # concurrent program short name (see: manage clear-program)
    args: tuple[str, ...]     # argument1..N, with {placeholders}
    user_id: int              # fnd_global.apps_initialize(user_id, resp_id, resp_appl_id)
    resp_id: int
    resp_appl_id: int
    wait_seconds: int


@dataclass(frozen=True)
class OraSettings:
    user: str
    password: str
    dsn: str
    test_db_name: str
    ebs_schema: str
    org_id: int
    allow_write: bool
    clear: ClearProgram | None     # set only in write mode
    accounts: dict                 # (bank, account digits) -> REMIT_BANK_ACCT_USE_ID

    def use_id(self, bank: str, account_no: str) -> int | None:
        return self.accounts.get((bank, "".join(ch for ch in account_no if ch.isdigit())))


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _allow_write() -> bool:
    raw = _env("ALLOW_EBS_WRITE").lower()
    if raw in ("", "false", "no", "0"):
        return False
    if raw == "true":
        return True
    raise ConfigError(f"ALLOW_EBS_WRITE must be true or false, not {raw!r}")


def _number(name: str, default: str | None = None) -> int:
    raw = _env(name) or (default or "")
    if not raw.isdigit():
        raise ConfigError(f"{name} must be a number" + (f", not {raw!r}" if raw else " (missing in .env)"))
    return int(raw)


def parse_clear_args(raw: str) -> tuple[str, ...]:
    """EBS_CLEAR_ARGS: argument1..N separated by '|'. Empty = NULL."""
    args = tuple(a.strip() for a in raw.split("|")) if raw else ()
    if len(args) > MAX_ARGS:
        raise ConfigError(f"EBS_CLEAR_ARGS has {len(args)} arguments; at most {MAX_ARGS}")
    for a in args:
        for name in _PLACEHOLDER_RE.findall(a):
            if name not in ARG_PLACEHOLDERS:
                raise ConfigError(f"EBS_CLEAR_ARGS: unknown placeholder {{{name}}}. "
                                  f"Allowed: {', '.join('{' + p + '}' for p in ARG_PLACEHOLDERS)}")
    return args


def _clear_program() -> ClearProgram:
    missing = [k for k in ("EBS_CLEAR_PROGRAM", "EBS_CLEAR_ARGS", "EBS_USER_ID", "EBS_RESP_ID",
                           "EBS_RESP_APPL_ID") if not _env(k)]
    if missing:
        raise ConfigError("ALLOW_EBS_WRITE=true needs in .env: " + ", ".join(missing)
                          + ". Get them from the Oracle team (python -m app.manage clear-program "
                            "lists the program's parameters).")
    app = _env("EBS_CLEAR_APP") or "AR"
    program = _env("EBS_CLEAR_PROGRAM")
    for label, v in (("EBS_CLEAR_APP", app), ("EBS_CLEAR_PROGRAM", program)):
        if not _NAME_RE.match(v):
            raise ConfigError(f"{label} {v!r} is not a valid short name")
    wait = _number("EBS_CLEAR_WAIT_SECONDS", "300")
    if not 10 <= wait <= 3600:
        raise ConfigError("EBS_CLEAR_WAIT_SECONDS must be 10..3600")
    return ClearProgram(app.upper(), program.upper(), parse_clear_args(_env("EBS_CLEAR_ARGS")),
                        _number("EBS_USER_ID"), _number("EBS_RESP_ID"), _number("EBS_RESP_APPL_ID"),
                        wait)


def settings() -> OraSettings:
    """All Oracle settings from .env. Raises ConfigError with what is missing or wrong."""
    values = {k: _env(k) for k in ("ORA_USER", "ORA_PASSWORD", "ORA_DSN", "ORA_TEST_DB_NAME")}
    missing = [k for k, v in values.items() if not v]
    if missing:
        raise ConfigError("Missing in .env: " + ", ".join(missing))
    if values["ORA_USER"].upper() in PRIVILEGED_USERS:
        raise ConfigError(f"ORA_USER {values['ORA_USER']} owns or administers EBS. "
                          "Use the matcher's own test user.")
    schema = _env("EBS_SCHEMA") or "APPS"
    if not _NAME_RE.match(schema):
        raise ConfigError(f"EBS_SCHEMA {schema!r} is not a valid schema name")
    write = _allow_write()
    return OraSettings(values["ORA_USER"], values["ORA_PASSWORD"], values["ORA_DSN"],
                       values["ORA_TEST_DB_NAME"].upper(), schema.upper(),
                       _number("EBS_ORG_ID", "82"), write, _clear_program() if write else None,
                       bank_accounts())


# ================================================================ connection
_pool: Any = None
_pool_settings: OraSettings | None = None
_pool_lock = threading.Lock()


def _open(s: OraSettings):
    """The one place that opens connections (tests replace it). Thin mode: no Oracle client."""
    return oracledb.create_pool(user=s.user, password=s.password, dsn=s.dsn, min=1, max=8,
                                increment=1)


def database_names(conn) -> tuple[str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT sys_context('USERENV', 'DB_NAME'), sys_context('USERENV', 'CON_NAME') "
                    "FROM dual")
        db_name, con_name = cur.fetchone()
    return (db_name or "").upper(), (con_name or "").upper()


def check_test_database(conn, s: OraSettings) -> tuple[str, str]:
    names = database_names(conn)
    if s.test_db_name not in names:
        raise ConfigError(f"ORA_DSN reaches database {names[0]} (container {names[1]}), not the TEST "
                          f"database {s.test_db_name} named in ORA_TEST_DB_NAME. Refused.")
    return names


def start(s: OraSettings | None = None) -> OraSettings:
    """Open the connection pool, or refuse: wrong settings, or ORA_DSN isn't the TEST database."""
    global _pool, _pool_settings
    s = s or settings()
    with _pool_lock:
        pool = _open(s)
        try:
            with pool.acquire() as conn:
                names = check_test_database(conn, s)
        except BaseException:
            pool.close(force=True)
            raise
        if _pool is not None:
            _pool.close(force=True)
        _pool, _pool_settings = pool, s
    log.info("Connected to Oracle TEST database %s (container %s) as %s; org_id %s; %s mode",
             names[0], names[1], s.user, s.org_id, "WRITE" if s.allow_write else "SHADOW")
    return s


def stop() -> None:
    global _pool, _pool_settings
    with _pool_lock:
        if _pool is not None:
            _pool.close(force=True)
        _pool, _pool_settings = None, None


def current_settings() -> OraSettings:
    if _pool_settings is None:
        raise ConfigError("Oracle is not connected (the server did not start properly)")
    return _pool_settings


@contextmanager
def connection() -> Iterator[Any]:
    """A pooled connection. Anything not committed is rolled back when it goes back."""
    if _pool is None:
        raise ConfigError("Oracle is not connected (the server did not start properly)")
    conn = _pool.acquire()
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        finally:
            _pool.release(conn)


def _rows(cur) -> list[dict[str, Any]]:
    names = [d[0].lower() for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


# ================================================================ reading receipts
def sfdc_id(comments: str | None) -> str | None:
    """The Salesforce ID in AR_CASH_RECEIPTS_ALL.COMMENTS, written there as [SFDC:...]."""
    m = _SFDC_RE.search(comments or "")
    return (m.group(1) or None) if m else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        value = format(value, "f")
    text = str(value).strip()
    return text or None


def _money(value: Any, what: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise SourceDataError(f"{what}: amount {value!r} is not a NUMBER")
    amount = Decimal(value)
    if amount != amount.quantize(Decimal("0.01")) or amount <= 0:
        raise SourceDataError(f"{what}: amount {amount} is not a positive amount in paisa")
    return amount.quantize(Decimal("0.01"))


def _day(value: Any, what: str, field: str, required: bool) -> date | None:
    if value is None:
        if required:
            raise SourceDataError(f"{what}: {field} is empty")
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise SourceDataError(f"{what}: {field} {value!r} is not a DATE")


def _int(value: Any, what: str, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)) or value != int(value):
        raise SourceDataError(f"{what}: {field} {value!r} is not a whole number")
    return int(value)


def payment_mode(row: dict[str, Any]) -> str:
    """EBS has no cheque/cash flag (confirmed). ONLINE CASH DEPOSIT in ATTRIBUTE8 is cash;
    otherwise a receipt with a cheque number (ATTRIBUTE7) is a cheque."""
    if (_text(row.get("mode_of_receipt")) or "").upper() == "ONLINE CASH DEPOSIT":
        return "CASH"
    return "CHEQUE" if _text(row.get("cheque_no")) else "CASH"


def receipt_from_row(row: dict[str, Any]) -> Receipt:
    rid = row.get("cash_receipt_id")
    if rid is None:
        raise SourceDataError("A receipt has no cash_receipt_id")
    what = f"EBS receipt {_text(rid)} ({_text(row.get('receipt_number')) or 'no number'})"
    status = _text(row.get("status"))
    if status not in (REMITTED, CLEARED):
        raise SourceDataError(f"{what}: unexpected status {status!r}")
    mode = payment_mode(row)
    return Receipt(
        cash_receipt_id=_int(rid, what, "cash_receipt_id"),
        receipt_number=_text(row.get("receipt_number")),
        amount=_money(row.get("amount"), what), payment_mode=mode,
        receipt_date=_day(row.get("receipt_date"), what, "receipt_date", required=True),
        deposit_date=_day(row.get("deposit_date"), what, "deposit_date", required=True),
        cheque_no=_text(row.get("cheque_no")) if mode == "CHEQUE" else None,
        remit_bank_acct_use_id=_int(row.get("remit_bank_acct_use_id"), what,
                                    "remit_bank_acct_use_id"),
        bank_account_id=_int(row.get("bank_account_id"), what, "bank_account_id"),
        status=status, sfdc_id=sfdc_id(row.get("comments")))     # SFDC id is optional


def receipt_sql(s: OraSettings, where: str) -> str:
    """The receipt query (the Oracle team's join) for the operating unit."""
    e = s.ebs_schema
    return (
        "SELECT cr.cash_receipt_id, cr.receipt_number, cr.amount, cr.currency_code, "
        "cr.receipt_date, cr.deposit_date, cr.remit_bank_acct_use_id, "
        "cr.attribute7 AS cheque_no, cr.attribute6 AS customer_bank, "
        "cr.attribute8 AS mode_of_receipt, cr.comments, ba.bank_account_id, ba.bank_account_num, "
        "ba.bank_account_type, h.status "
        f"FROM {e}.ar_cash_receipts_all cr "
        f"JOIN {e}.ar_cash_receipt_history_all h ON h.cash_receipt_id = cr.cash_receipt_id "
        " AND h.current_record_flag = 'Y' "
        f"JOIN {e}.ce_bank_acct_uses_all u ON u.bank_acct_use_id = cr.remit_bank_acct_use_id "
        f"JOIN {e}.ce_bank_accounts ba ON ba.bank_account_id = u.bank_account_id "
        "WHERE cr.org_id = :org_id AND " + where)


def receipts_for(conn, s: OraSettings, use_id: int, amount: Decimal) -> list[Receipt]:
    """REMITTED and CLEARED PKR receipts on this REMIT_BANK_ACCT_USE_ID with exactly this amount.

    Raises SourceDataError if any of them can't be read safely (then nothing is decided).
    """
    sql = receipt_sql(s, "cr.currency_code = :ccy AND h.status IN (:remitted, :cleared) "
                         "AND cr.amount = :amount AND cr.remit_bank_acct_use_id = :use_id "
                         "ORDER BY cr.cash_receipt_id")
    with conn.cursor() as cur:
        cur.execute(sql, {"org_id": s.org_id, "ccy": CURRENCY, "remitted": REMITTED,
                          "cleared": CLEARED, "amount": amount, "use_id": use_id})
        rows = _rows(cur)
    return [receipt_from_row(r) for r in rows]


def receipt_status(conn, s: OraSettings, cash_receipt_id: int) -> str | None:
    with conn.cursor() as cur:
        cur.execute(f"SELECT status FROM {s.ebs_schema}.ar_cash_receipt_history_all "
                    "WHERE cash_receipt_id = :rid AND current_record_flag = 'Y'",
                    {"rid": cash_receipt_id})
        row = cur.fetchone()
    return row[0] if row else None


def remitted_ids_on_account(conn, s: OraSettings, use_id: int) -> set[int]:
    """REMITTED receipts on one bank account: to report what else the program cleared."""
    sql = receipt_sql(s, "h.status = :remitted AND cr.remit_bank_acct_use_id = :use_id")
    with conn.cursor() as cur:
        cur.execute(f"SELECT cash_receipt_id FROM ({sql})",
                    {"org_id": s.org_id, "remitted": REMITTED, "use_id": use_id})
        return {int(r[0]) for r in cur.fetchall()}


def remitted_summary(conn, s: OraSettings, use_id: int | None = None) -> tuple[int, Decimal]:
    """Count and total of REMITTED PKR receipts: all, or on one REMIT_BANK_ACCT_USE_ID."""
    where = "cr.currency_code = :ccy AND h.status = :remitted"
    binds: dict[str, Any] = {"org_id": s.org_id, "ccy": CURRENCY, "remitted": REMITTED}
    if use_id is not None:
        where += " AND cr.remit_bank_acct_use_id = :use_id"
        binds["use_id"] = use_id
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*), SUM(amount) FROM ({receipt_sql(s, where)})", binds)
        n, total = cur.fetchone()
    return int(n), Decimal(total or 0).quantize(Decimal("0.01"))


# ================================================================ clearing (write mode)
def _canonical(d: date | None) -> str:
    return d.strftime("%Y/%m/%d 00:00:00") if d else ""


def program_arguments(args: tuple[str, ...], s: OraSettings, r: Receipt, txn: BankTxn) -> list[str | None]:
    """EBS_CLEAR_ARGS with the placeholders filled in for this receipt and bank txn."""
    values = {"remit_bank_acct_use_id": str(r.remit_bank_acct_use_id),
              "bank_account_id": str(r.bank_account_id),
              "cash_receipt_id": str(r.cash_receipt_id), "receipt_number": r.receipt_number or "",
              "receipt_date": _canonical(r.receipt_date), "deposit_date": _canonical(r.deposit_date),
              "clear_date": _canonical(txn.value_date),        # clear date = the bank's value date
              "gl_date": _canonical(txn.value_date), "org_id": str(s.org_id)}
    out = [_PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], a) for a in args]
    return [a if a != "" else None for a in out]


_account_locks: dict[int, threading.Lock] = {}
_account_locks_guard = threading.Lock()


def _account_lock(use_id: int) -> threading.Lock:
    """One clearing run per bank account at a time in this server."""
    with _account_locks_guard:
        return _account_locks.setdefault(use_id, threading.Lock())


class ClearError(Exception):
    """The clearing program could not be submitted or did not finish normally."""

    def __init__(self, message: str, details: dict[str, Any]):
        super().__init__(message)
        self.details = details


def clear_receipt(conn, s: OraSettings, r: Receipt, txn: BankTxn) -> dict[str, Any]:
    """Submit Automatic Clearing for Receipts for the receipt's bank account and date,
    wait for it, and re-read the receipt's status. Returns the details (before/after,
    request id, and any OTHER receipts on the account the run cleared).

    The program clears by bank account and date range, not by receipt: other REMITTED
    receipts on the account that meet its criteria may be cleared by the same run.
    """
    p = s.clear
    if p is None:
        raise ConfigError("Write mode is off")
    e = s.ebs_schema
    with _account_lock(r.remit_bank_acct_use_id):
        before = receipt_status(conn, s, r.cash_receipt_id)
        details: dict[str, Any] = {"cash_receipt_id": r.cash_receipt_id,
                                   "receipt_number": r.receipt_number, "status_before": before}
        if before != REMITTED:
            details["status_after"] = before
            raise ClearError(f"Receipt {r.cash_receipt_id} is {before}, no longer REMITTED: "
                             "nothing submitted", details)
        if txn.value_date is None:
            raise ClearError("The bank sent no value date: no clear date", details)
        others_before = remitted_ids_on_account(conn, s, r.remit_bank_acct_use_id) - {r.cash_receipt_id}
        args = program_arguments(p.args, s, r, txn)
        binds: dict[str, Any] = {"user_id": p.user_id, "resp_id": p.resp_id,
                                 "resp_appl_id": p.resp_appl_id, "org_id": s.org_id,
                                 "app": p.app, "prog": p.program}
        arg_sql = "".join(f", argument{i} => :a{i}" for i in range(1, len(args) + 1))
        binds.update({f"a{i}": v for i, v in enumerate(args, start=1)})
        with conn.cursor() as cur:
            req = cur.var(oracledb.DB_TYPE_NUMBER)
            msg = cur.var(str, 4000)
            cur.execute(
                "BEGIN "
                f"{e}.fnd_global.apps_initialize(:user_id, :resp_id, :resp_appl_id); "
                f"{e}.mo_global.set_policy_context('S', :org_id); "
                f"{e}.fnd_request.set_org_id(:org_id); "
                f":req := {e}.fnd_request.submit_request(application => :app, program => :prog, "
                f"description => NULL, start_time => NULL, sub_request => FALSE{arg_sql}); "
                f"IF :req = 0 THEN :msg := {e}.fnd_message.get; END IF; "
                "END;", {**binds, "req": req, "msg": msg})
            request_id = int(req.getvalue() or 0)
            if request_id == 0:
                conn.rollback()
                details["status_after"] = before
                raise ClearError(f"FND_REQUEST refused the request: {msg.getvalue() or 'no message'}",
                                 details)
            conn.commit()        # the concurrent manager only sees a committed request
            details["request_id"] = request_id
            log.info("Submitted %s.%s request %s for receipt %s, use id %s, arguments %s",
                     p.app, p.program, request_id, r.cash_receipt_id, r.remit_bank_acct_use_id, args)
            out = {k: cur.var(str, 4000) for k in ("phase", "status", "dev_phase", "dev_status", "msg")}
            ok = cur.var(str, 1)
            cur.execute(
                "DECLARE b BOOLEAN; BEGIN "
                f"b := {e}.fnd_concurrent.wait_for_request(:rid, 5, :max_wait, :phase, :status, "
                ":dev_phase, :dev_status, :msg); "
                ":ok := CASE WHEN b THEN 'Y' ELSE 'N' END; END;",
                {"rid": request_id, "max_wait": p.wait_seconds, "ok": ok, **out})
        details.update({k: v.getvalue() for k, v in out.items()})
        details["status_after"] = receipt_status(conn, s, r.cash_receipt_id)
        others_after = remitted_ids_on_account(conn, s, r.remit_bank_acct_use_id)
        details["also_cleared_by_this_run"] = sorted(others_before - others_after)
    if ok.getvalue() != "Y" or details.get("dev_phase") != "COMPLETE":
        raise ClearError(f"Request {request_id} did not complete within {p.wait_seconds}s "
                         f"(phase {details.get('dev_phase')}, status {details.get('dev_status')})",
                         details)
    if details.get("dev_status") != "NORMAL":
        raise ClearError(f"Request {request_id} completed with status {details.get('dev_status')}: "
                         f"{details.get('msg') or ''}".strip(), details)
    if details["status_after"] != CLEARED:
        raise ClearError(f"Request {request_id} completed, but receipt {r.cash_receipt_id} is "
                         f"{details['status_after']}, not CLEARED (check the program's parameters)",
                         details)
    return details


# ================================================================ read-only helpers for manage
def clear_program_info(conn, s: OraSettings) -> list[dict[str, Any]]:
    """The Automatic Clearing for Receipts program(s) and their parameters, in order."""
    e = s.ebs_schema
    with conn.cursor() as cur:
        cur.execute(f"SELECT p.concurrent_program_name, a.application_short_name, "
                    f"p.application_id, p.enabled_flag FROM {e}.fnd_concurrent_programs_vl p "
                    f"JOIN {e}.fnd_application a ON a.application_id = p.application_id "
                    "WHERE p.user_concurrent_program_name = :name", {"name": PROGRAM_NAME})
        programs = _rows(cur)
        for p in programs:
            cur.execute(f"SELECT column_seq_num, end_user_column_name, required_flag, "
                        f"default_value, enabled_flag FROM {e}.fnd_descr_flex_col_usage_vl "
                        "WHERE application_id = :app_id AND descriptive_flexfield_name = :dff "
                        "ORDER BY column_seq_num",
                        {"app_id": p["application_id"],
                         "dff": "$SRS$." + p["concurrent_program_name"]})
            p["parameters"] = _rows(cur)
    return programs
