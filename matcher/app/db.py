"""All Oracle access: Oracle EBS TEST, org 82. Never production. Creates no Oracle objects.

Read connection (ORA_USER), read-only:
  AR_CASH_RECEIPTS_ALL (org_id 82, PKR) + the current AR_CASH_RECEIPT_HISTORY_ALL
  status (REMITTED / CLEARED), for one REMIT_BANK_ACCT_USE_ID and exact amount.
  BANK_ACCOUNTS in .env maps the banks' account numbers to that use id.

Clearing connection (ORA_CLEAR_USER), write mode only:
  clear_in_ebs() locks the receipt (FOR UPDATE NOWAIT), re-checks REMITTED, calls
  ARP_CASHBOOK.clear after fnd_global.apps_initialize and mo_global.set_policy_context,
  re-reads the status, and commits; any error rolls everything back. The procedure's
  parameters are read from ALL_ARGUMENTS when the server starts, never assumed.

Write mode needs ALLOW_EBS_WRITE=true AND ORA_CLEAR_USER, ORA_CLEAR_PASSWORD and
EBS_USER_ID; otherwise the server runs in shadow mode (a unique match answers would_clear).

TEST only: every connection checks the database name against ORA_TEST_DB_NAME, and the
server refuses to start if Oracle is unreachable or is not the TEST database.

Money: Oracle NUMBER is fetched as Decimal (never float).
"""

import logging
import os
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import oracledb

from .config import ConfigError, bank_accounts
from .models import CLEARED, REMITTED, Receipt, SourceDataError

log = logging.getLogger("matcher.oracle")

PRIVILEGED_USERS = frozenset({"SYS", "SYSTEM", "APPS", "APPLSYS", "APPLSYSPUB", "SYSADMIN"})
CURRENCY = "PKR"
DEFAULT_RESP_ID = 51258       # responsibility for fnd_global.apps_initialize
DEFAULT_RESP_APPL_ID = 222    # Receivables
MODULE_NAME = "APC_MATCHER"

oracledb.defaults.fetch_decimals = True   # every NUMBER as Decimal: money never passes through a float
oracledb.defaults.fetch_lobs = False

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]{0,127}$")
_SFDC_RE = re.compile(r"\[SFDC:\s*([^\]]*?)\s*\]", re.IGNORECASE)


# ================================================================ settings
@dataclass(frozen=True)
class ClearSettings:
    user: str
    password: str = field(repr=False)
    ebs_user_id: int
    resp_id: int
    resp_appl_id: int


@dataclass(frozen=True)
class OraSettings:
    user: str
    password: str = field(repr=False)
    dsn: str
    test_db_name: str
    ebs_schema: str
    org_id: int
    accounts: dict                  # (bank, account digits) -> REMIT_BANK_ACCT_USE_ID
    clear: ClearSettings | None     # None = shadow mode
    shadow_reason: str = ""

    @property
    def mode(self) -> str:
        return "WRITE" if self.clear else "SHADOW"

    def use_id(self, bank: str, account_no: str) -> int | None:
        return self.accounts.get((bank, "".join(ch for ch in account_no if ch.isdigit())))


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _number(name: str, default: int | None = None) -> int:
    raw = _env(name)
    if not raw and default is not None:
        return default
    if not raw.isdigit():
        raise ConfigError(f"{name} must be a number" + (f", not {raw!r}" if raw else " (missing in .env)"))
    return int(raw)


def _allow_write() -> bool:
    raw = _env("ALLOW_EBS_WRITE").lower()
    if raw in ("", "false", "no", "0"):
        return False
    if raw == "true":
        return True
    raise ConfigError(f"ALLOW_EBS_WRITE must be true or false, not {raw!r}")


def settings() -> OraSettings:
    """All Oracle settings from .env. Raises ConfigError with what is missing or wrong."""
    values = {k: _env(k) for k in ("ORA_USER", "ORA_PASSWORD", "ORA_DSN", "ORA_TEST_DB_NAME")}
    missing = [k for k, v in values.items() if not v]
    if missing:
        raise ConfigError("Missing in .env: " + ", ".join(missing))
    if values["ORA_USER"].upper() in PRIVILEGED_USERS:
        raise ConfigError(f"ORA_USER {values['ORA_USER']} owns or administers EBS. "
                          "Use a read-only user for ORA_USER.")
    schema = _env("EBS_SCHEMA") or "APPS"
    if not _NAME_RE.match(schema):
        raise ConfigError(f"EBS_SCHEMA {schema!r} is not a valid schema name")

    clear, reason = None, ""
    if _allow_write():
        need = [k for k in ("ORA_CLEAR_USER", "ORA_CLEAR_PASSWORD", "EBS_USER_ID") if not _env(k)]
        if need:
            reason = "ALLOW_EBS_WRITE=true but " + ", ".join(need) + " not set"
        else:
            clear = ClearSettings(_env("ORA_CLEAR_USER"), _env("ORA_CLEAR_PASSWORD"),
                                  _number("EBS_USER_ID"), _number("EBS_RESP_ID", DEFAULT_RESP_ID),
                                  _number("EBS_RESP_APPL_ID", DEFAULT_RESP_APPL_ID))
    else:
        reason = "ALLOW_EBS_WRITE is not true"
    return OraSettings(values["ORA_USER"], values["ORA_PASSWORD"], values["ORA_DSN"],
                       values["ORA_TEST_DB_NAME"].upper(), schema.upper(),
                       _number("EBS_ORG_ID", 82), bank_accounts(), clear, reason)


# ================================================================ connections
_lock = threading.Lock()
_state: dict[str, Any] = {"read": None, "clear": None, "settings": None, "clear_call": None}


def _open(user: str, password: str, dsn: str):
    """The one place that opens connections (tests replace it). Thin mode: no Oracle client."""
    return oracledb.create_pool(user=user, password=password, dsn=dsn, min=1, max=8, increment=1)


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


def _verified_pool(user: str, password: str, s: OraSettings):
    pool = _open(user, password, s.dsn)
    try:
        with pool.acquire() as conn:
            names = check_test_database(conn, s)
    except BaseException:
        pool.close(force=True)
        raise
    return pool, names


def start(s: OraSettings | None = None) -> OraSettings:
    """Connect, or refuse: wrong settings, Oracle unreachable, or not the TEST database.
    In write mode also connect the clearing user and read ARP_CASHBOOK.clear's parameters."""
    s = s or settings()
    with _lock:
        stop_locked()
        read, names = _verified_pool(s.user, s.password, s)
        _state.update(read=read, settings=s)
        if s.clear:
            try:
                clear, _ = _verified_pool(s.clear.user, s.clear.password, s)
                _state["clear"] = clear
                with clear.acquire() as conn:
                    _state["clear_call"] = clear_call(cashbook_clear_arguments(conn, s))
            except BaseException:
                stop_locked()
                raise
    log.info("Connected to Oracle TEST database %s (container %s) as %s; org_id %s; %s mode%s",
             names[0], names[1], s.user, s.org_id, s.mode,
             f" (clearing as {s.clear.user})" if s.clear else f" ({s.shadow_reason})")
    return s


def stop_locked() -> None:
    for k in ("read", "clear"):
        if _state[k] is not None:
            _state[k].close(force=True)
    _state.update(read=None, clear=None, settings=None, clear_call=None)


def stop() -> None:
    with _lock:
        stop_locked()


def current_settings() -> OraSettings:
    if _state["settings"] is None:
        raise ConfigError("Oracle is not connected (the server did not start properly)")
    return _state["settings"]


@contextmanager
def connection(kind: str = "read") -> Iterator[Any]:
    """A pooled connection. Anything not committed is rolled back when it goes back."""
    pool = _state[kind]
    if pool is None:
        raise ConfigError(f"Oracle {kind} connection is not open")
    conn = pool.acquire()
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        finally:
            pool.release(conn)


def _rows(cur) -> list[dict[str, Any]]:
    names = [d[0].lower() for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


# ================================================================ reading receipts
def sfdc_id(comments: str | None) -> str | None:
    """The Salesforce ID in COMMENTS ([SFDC:...]), if any. Never required."""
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
        receipt_date=_day(row.get("receipt_date"), what, "receipt_date"),
        deposit_date=_day(row.get("deposit_date"), what, "deposit_date"),
        cheque_no=_text(row.get("cheque_no")) if mode == "CHEQUE" else None,
        remit_bank_acct_use_id=_int(row.get("remit_bank_acct_use_id"), what,
                                    "remit_bank_acct_use_id"),
        status=status, sfdc_id=sfdc_id(row.get("comments")))


def receipt_sql(s: OraSettings, where: str) -> str:
    """AR_CASH_RECEIPTS_ALL (org, PKR) + the current history row's status."""
    e = s.ebs_schema
    return (
        "SELECT cr.cash_receipt_id, cr.receipt_number, cr.amount, cr.currency_code, "
        "cr.receipt_date, cr.deposit_date, cr.remit_bank_acct_use_id, "
        "cr.attribute7 AS cheque_no, cr.attribute8 AS mode_of_receipt, cr.comments, h.status "
        f"FROM {e}.ar_cash_receipts_all cr "
        f"JOIN {e}.ar_cash_receipt_history_all h ON h.cash_receipt_id = cr.cash_receipt_id "
        " AND h.current_record_flag = 'Y' "
        "WHERE cr.org_id = :org_id AND cr.currency_code = :ccy AND " + where)


def receipts_for(conn, s: OraSettings, use_id: int, amount: Decimal) -> list[Receipt]:
    """REMITTED and CLEARED receipts on this REMIT_BANK_ACCT_USE_ID with exactly this amount.

    Raises SourceDataError if any of them can't be read safely (then nothing is decided).
    """
    sql = receipt_sql(s, "h.status IN (:remitted, :cleared) AND cr.amount = :amount "
                         "AND cr.remit_bank_acct_use_id = :use_id ORDER BY cr.cash_receipt_id")
    with conn.cursor() as cur:
        cur.execute(sql, {"org_id": s.org_id, "ccy": CURRENCY, "remitted": REMITTED,
                          "cleared": CLEARED, "amount": amount, "use_id": use_id})
        return [receipt_from_row(r) for r in _rows(cur)]


def remitted_receipts(conn, s: OraSettings, limit: int = 1000) -> list[dict[str, Any]]:
    """All REMITTED receipts in the org (rows as read; for the shadow test)."""
    sql = receipt_sql(s, "h.status = :remitted ORDER BY cr.deposit_date, cr.cash_receipt_id "
                         "FETCH FIRST :n ROWS ONLY")
    with conn.cursor() as cur:
        cur.execute(sql, {"org_id": s.org_id, "ccy": CURRENCY, "remitted": REMITTED, "n": limit})
        return _rows(cur)


def remitted_summary(conn, s: OraSettings, use_id: int | None = None) -> tuple[int, Decimal]:
    """Count and total of REMITTED receipts: all, or on one REMIT_BANK_ACCT_USE_ID."""
    where = "h.status = :remitted"
    binds: dict[str, Any] = {"org_id": s.org_id, "ccy": CURRENCY, "remitted": REMITTED}
    if use_id is not None:
        where += " AND cr.remit_bank_acct_use_id = :use_id"
        binds["use_id"] = use_id
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*), SUM(amount) FROM ({receipt_sql(s, where)})", binds)
        n, total = cur.fetchone()
    return int(n), Decimal(total or 0).quantize(Decimal("0.01"))


# ================================================================ ARP_CASHBOOK.clear
# Values for the procedure's parameters, by name. Every IN parameter of the overload used
# must be listed here (or have a default); otherwise write mode refuses to start.
#   amount cleared = the receipt amount; trx/GL/value date = the bank's value date.
def _clear_values(cash_receipt_id: int, value_date: date, amount: Decimal) -> dict[str, Any]:
    return {"P_CR_ID": cash_receipt_id, "P_TRX_DATE": value_date, "P_GL_DATE": value_date,
            "P_ACTUAL_VALUE_DATE": value_date, "P_EXCHANGE_DATE": None,
            "P_EXCHANGE_RATE_TYPE": None, "P_EXCHANGE_RATE": None, "P_BANK_CURRENCY": CURRENCY,
            "P_AMOUNT_CLEARED": amount, "P_AMOUNT_FACTORED": Decimal("0"),
            "P_MODULE_NAME": MODULE_NAME, "P_MODULE_VERSION": "1.0"}


KNOWN_IN = frozenset(_clear_values(0, date.min, Decimal(0)))
REQUIRED_IN = frozenset({"P_CR_ID", "P_AMOUNT_CLEARED", "P_GL_DATE"})


@dataclass(frozen=True)
class ClearCall:
    overload: str | None
    in_args: tuple[str, ...]      # passed by name, in the procedure's order
    out_args: tuple[str, ...]     # bound as NUMBER/VARCHAR2 outputs and reported


def cashbook_clear_arguments(conn, s: OraSettings) -> list[dict[str, Any]]:
    """ARP_CASHBOOK.clear's parameters, as ALL_ARGUMENTS lists them (top level only)."""
    with conn.cursor() as cur:
        cur.execute("SELECT overload, position, argument_name, in_out, data_type, defaulted "
                    "FROM all_arguments WHERE owner = :owner AND package_name = 'ARP_CASHBOOK' "
                    "AND object_name = 'CLEAR' AND data_level = 0 ORDER BY overload, position",
                    {"owner": s.ebs_schema})
        return _rows(cur)


def clear_call(args: list[dict[str, Any]]) -> ClearCall:
    """Pick the one overload whose every IN parameter we know how to fill. Else refuse."""
    if not args:
        raise ConfigError("ALL_ARGUMENTS shows no ARP_CASHBOOK.CLEAR for EBS_SCHEMA (missing, or "
                          "ORA_CLEAR_USER has no EXECUTE on it). Write mode refused.")
    overloads: dict[Any, list[dict]] = {}
    for a in args:
        overloads.setdefault(a.get("overload"), []).append(a)
    usable, problems = [], []
    for ov, params in overloads.items():
        if any(p.get("argument_name") is None for p in params):
            problems.append(f"overload {ov}: is a function")
            continue
        ins = [p for p in params if p["in_out"] == "IN"]
        outs = [p for p in params if p["in_out"] == "OUT"]
        unknown = [p["argument_name"] for p in ins
                   if p["argument_name"] not in KNOWN_IN and p.get("defaulted") != "Y"]
        bad = [p["argument_name"] for p in params if p["in_out"] not in ("IN", "OUT")]
        bad += [p["argument_name"] for p in outs if p["data_type"] not in ("NUMBER", "VARCHAR2")]
        missing = REQUIRED_IN - {p["argument_name"] for p in ins}
        if unknown or bad or missing:
            problems.append(f"overload {ov}: unknown {unknown}, unsupported {bad}, missing {sorted(missing)}")
            continue
        usable.append(ClearCall(ov, tuple(p["argument_name"] for p in ins if p["argument_name"] in KNOWN_IN),
                                tuple(f"{p['argument_name']}:{p['data_type']}" for p in outs)))
    if len(usable) != 1:
        raise ConfigError(f"ARP_CASHBOOK.CLEAR: {len(usable)} usable overload(s) "
                          f"({'; '.join(problems) or 'several match'}). Write mode refused.")
    return usable[0]


class ClearError(Exception):
    """Clearing failed and was rolled back (nothing changed in EBS)."""

    def __init__(self, message: str, details: dict[str, Any]):
        super().__init__(message)
        self.details = details


def _lock_receipt(cur, s: OraSettings, rid: int) -> dict[str, Any] | None:
    e = s.ebs_schema
    cur.execute(f"SELECT cr.receipt_number, cr.amount, h.status FROM {e}.ar_cash_receipts_all cr "
                f"JOIN {e}.ar_cash_receipt_history_all h ON h.cash_receipt_id = cr.cash_receipt_id "
                " AND h.current_record_flag = 'Y' "
                "WHERE cr.cash_receipt_id = :rid AND cr.org_id = :org_id "
                "FOR UPDATE OF cr.cash_receipt_id NOWAIT", {"rid": rid, "org_id": s.org_id})
    rows = _rows(cur)
    return rows[0] if rows else None


def _status(cur, s: OraSettings, rid: int) -> str | None:
    cur.execute(f"SELECT status FROM {s.ebs_schema}.ar_cash_receipt_history_all "
                "WHERE cash_receipt_id = :rid AND current_record_flag = 'Y'", {"rid": rid})
    row = cur.fetchone()
    return row[0] if row else None


def clear_in_ebs(cash_receipt_id: int, value_date: date, amount: Decimal) -> dict[str, Any]:
    """Clear one receipt in EBS on the clearing connection, all or nothing.

    Lock (NOWAIT) -> re-check REMITTED and amount -> apps_initialize + org context ->
    ARP_CASHBOOK.clear -> re-read status (must be CLEARED) -> COMMIT.
    Any error: ROLLBACK and ClearError (EBS unchanged). Returns status before/after.
    """
    s = current_settings()
    call: ClearCall | None = _state["clear_call"]
    if s.clear is None or call is None:
        raise ConfigError("Write mode is off")
    e = s.ebs_schema
    details: dict[str, Any] = {"cash_receipt_id": cash_receipt_id, "receipt_number": None,
                               "status_before": None, "status_after": None}
    with connection("clear") as conn:
        try:
            with conn.cursor() as cur:
                try:
                    locked = _lock_receipt(cur, s, cash_receipt_id)
                except oracledb.DatabaseError as exc:
                    if "ORA-00054" in str(exc):
                        raise ClearError(f"Receipt {cash_receipt_id} is locked by another session; "
                                         "nothing changed", details) from exc
                    raise
                if locked is None:
                    raise ClearError(f"Receipt {cash_receipt_id} not found in org {s.org_id}", details)
                details.update(receipt_number=locked["receipt_number"], status_before=locked["status"],
                               status_after=locked["status"])
                if locked["status"] != REMITTED:
                    raise ClearError(f"Receipt {cash_receipt_id} is {locked['status']}, not REMITTED; "
                                     "nothing changed", details)
                if Decimal(locked["amount"]) != amount:
                    raise ClearError(f"Receipt amount {locked['amount']} differs from {amount}; "
                                     "nothing changed", details)
                values = _clear_values(cash_receipt_id, value_date, amount)
                binds: dict[str, Any] = {f"i_{n.lower()}": values[n] for n in call.in_args}
                outs = {}
                for spec in call.out_args:
                    name, dtype = spec.split(":")
                    outs[name] = cur.var(oracledb.DB_TYPE_NUMBER if dtype == "NUMBER" else str, 4000)
                    binds[f"o_{name.lower()}"] = outs[name]
                named = ", ".join([f"{n.lower()} => :i_{n.lower()}" for n in call.in_args]
                                  + [f"{n.lower()} => :o_{n.lower()}" for n in outs])
                cur.execute(
                    "BEGIN "
                    f"{e}.fnd_global.apps_initialize(:user_id, :resp_id, :resp_appl_id); "
                    f"{e}.mo_global.set_policy_context('S', :org_id); "
                    f"{e}.arp_cashbook.clear({named}); "
                    "END;",
                    {**binds, "user_id": s.clear.ebs_user_id, "resp_id": s.clear.resp_id,
                     "resp_appl_id": s.clear.resp_appl_id, "org_id": s.org_id})
                after = _status(cur, s, cash_receipt_id)
                details.update({n.lower(): _text(v.getvalue()) for n, v in outs.items()})
                if after != CLEARED:
                    details["status_after"] = after
                    raise ClearError(f"ARP_CASHBOOK.clear ran but the status is {after!r}, not "
                                     "CLEARED; rolled back", details)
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
