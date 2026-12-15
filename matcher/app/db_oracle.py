"""Oracle backend (DB_BACKEND=oracle): the Oracle EBS TEST database. Never production.

All Oracle SQL lives here (db.py has the SQLite SQL). It offers the same
functions the clearing step uses from db.py, so clearing.py works on either.

  * Collection records are EBS AR cash receipts, READ with one fixed query
    (AR_CASH_RECEIPTS_ALL + current AR_CASH_RECEIPT_HISTORY_ALL row + CE bank
    account). The key is CASH_RECEIPT_ID: the matcher's "col_no" holds it.
  * Our own tables (bank_txns, decisions, review_queue, audit_log) live in
    our test user's own schema: db/oracle_schema.sql.
  * Two modes:
      shadow (default)        a unique match is recorded as WOULD_CLEAR; EBS untouched.
      write (ALLOW_EBS_WRITE=true)  clear_in_ebs() clears the receipt in EBS, in the
                              same transaction as our BANK_TXNS/AUDIT_LOG rows.
    Write mode is refused until clear_in_ebs() is implemented with the method the
    Oracle team gives us (EBS_CLEAR_API_READY below).
  * TEST only: connect() refuses privileged users (APPS, SYS, ...) and any
    database whose name is not ORA_TEST_DB_NAME.

Money: Oracle NUMBER is fetched as Decimal (never float) and bound as Decimal.
"""

import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import oracledb

from .config import ConfigError, company_accounts
from .models import BankTxn, ClearFailed, ClearOutcome, Collection, SourceDataError

REPO_ROOT = Path(__file__).resolve().parents[2]
ORACLE_SCHEMA_FILE = REPO_ROOT / "db" / "oracle_schema.sql"

OUR_TABLES = ("BANK_TXNS", "DECISIONS", "REVIEW_QUEUE", "AUDIT_LOG")

# These users can change EBS data directly. The matcher connects as its own test user.
PRIVILEGED_USERS = frozenset({"SYS", "SYSTEM", "APPS", "APPLSYS", "APPLSYSPUB", "SYSADMIN"})

RETRYABLE_ERRORS = (oracledb.IntegrityError,)

# EBS receipt statuses (AR_CASH_RECEIPT_HISTORY_ALL.STATUS)
REMITTED, CLEARED = "REMITTED", "CLEARED"
CURRENCY = "PKR"             # the matcher only auto-clears PKR

# Set to True only when clear_in_ebs() calls the Oracle team's official clearing API.
EBS_CLEAR_API_READY = False

# Fetch every NUMBER as Decimal: money must never pass through a float.
oracledb.defaults.fetch_decimals = True
oracledb.defaults.fetch_lobs = False      # CLOB columns arrive as str

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]{0,127}$")
_SFDC_RE = re.compile(r"\[SFDC:\s*([^\]]*?)\s*\]", re.IGNORECASE)


# ================================================================ settings
@dataclass(frozen=True)
class OraSettings:
    user: str
    password: str
    dsn: str
    test_db_name: str
    ebs_schema: str          # owner/synonym schema of the EBS tables, normally APPS
    org_id: int              # operating unit; 82 = KCCL OPERATING UNIT
    allow_write: bool


def _allow_write() -> bool:
    raw = os.environ.get("ALLOW_EBS_WRITE", "").strip().lower()
    if raw in ("", "false", "no", "0"):
        return False
    if raw == "true":
        return True
    raise ConfigError(f"ALLOW_EBS_WRITE must be true or false, not {raw!r}")


def settings() -> OraSettings:
    """Connection and EBS settings from .env. ORA_* are required."""
    values = {k: os.environ.get(k, "").strip()
              for k in ("ORA_USER", "ORA_PASSWORD", "ORA_DSN", "ORA_TEST_DB_NAME")}
    missing = [k for k, v in values.items() if not v]
    if missing:
        raise ConfigError("Missing in .env: " + ", ".join(missing))
    if values["ORA_USER"].upper() in PRIVILEGED_USERS:
        raise ConfigError(f"ORA_USER {values['ORA_USER']} owns or administers EBS. "
                          "Use the matcher's own test user.")
    schema = os.environ.get("EBS_SCHEMA", "").strip() or "APPS"
    if not _NAME_RE.match(schema):
        raise ConfigError(f"EBS_SCHEMA {schema!r} is not a valid schema name")
    org = os.environ.get("EBS_ORG_ID", "").strip() or "82"
    if not org.isdigit():
        raise ConfigError(f"EBS_ORG_ID must be a number, not {org!r}")
    return OraSettings(values["ORA_USER"], values["ORA_PASSWORD"], values["ORA_DSN"],
                       values["ORA_TEST_DB_NAME"].upper(), schema.upper(), int(org), _allow_write())


def check_write_mode() -> None:
    """Refuse ALLOW_EBS_WRITE=true while the clearing API is not implemented.

    Better to refuse to start than to run in shadow mode while the .env says
    records are being cleared.
    """
    if _allow_write() and not EBS_CLEAR_API_READY:
        raise ConfigError(
            "ALLOW_EBS_WRITE=true, but clear_in_ebs() has no clearing API yet (waiting for the "
            "method from the Oracle team). Set ALLOW_EBS_WRITE=false to run in shadow mode.")


def shadow_mode() -> bool:
    """True: record WOULD_CLEAR and leave EBS alone. False: clear in EBS."""
    check_write_mode()
    return not _allow_write()


# ================================================================ connection
def _now() -> datetime:
    return datetime.now(timezone.utc)


def now_utc() -> str:
    return _now().isoformat(timespec="milliseconds")


def _ts(value: str | None) -> datetime:
    """The ISO time strings clearing.py passes -> aware datetime for TIMESTAMP WITH TIME ZONE."""
    return datetime.fromisoformat(value) if value else _now()


def _open(s: OraSettings):
    """The one place that opens a connection (tests replace it). Thin mode: no Oracle client."""
    return oracledb.connect(user=s.user, password=s.password, dsn=s.dsn)


def database_names(conn) -> tuple[str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT sys_context('USERENV', 'DB_NAME'), sys_context('USERENV', 'CON_NAME') "
                    "FROM dual")
        db_name, con_name = cur.fetchone()
    return (db_name or "").upper(), (con_name or "").upper()


def connect(s: OraSettings | None = None):
    """Connect to the EBS TEST database, or refuse.

    Refused if the database actually reached (DB_NAME, or CON_NAME for a
    pluggable database) is not ORA_TEST_DB_NAME. Checking the database itself,
    not the DSN text, is what stops a production DSN pasted by mistake.
    """
    s = s or settings()
    check_write_mode()
    conn = _open(s)
    try:
        names = database_names(conn)
        if s.test_db_name not in names:
            raise ConfigError(
                f"Connected database is {names[0]} (container {names[1]}), not the TEST database "
                f"{s.test_db_name} named in ORA_TEST_DB_NAME. Disconnected; nothing was read.")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn) -> Iterator[Any]:
    """Everything inside commits together (our rows AND an EBS clear), or nothing does."""
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _rows(cur) -> list[dict[str, Any]]:
    names = [d[0].lower() for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def _cut(text: str | None, limit: int) -> str | None:
    """Free text is shortened to fit its column rather than failing the whole transaction."""
    if text is None or len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


# ================================================================ EBS receipts (read)
def _money(value: Any, what: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise SourceDataError(f"{what}: amount {value!r} is not a NUMBER")
    amount = Decimal(value)
    if amount != amount.quantize(Decimal("0.01")) or amount <= 0:
        raise SourceDataError(f"{what}: amount {amount} is not a positive amount in paisa")
    return amount.quantize(Decimal("0.01"))


def _sum(value: Any) -> Decimal:
    if value is None:
        return Decimal("0.00")
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise SourceDataError(f"Total {value!r} is not a NUMBER")
    return Decimal(value).quantize(Decimal("0.01"))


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


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Decimal):          # a NUMBER column (e.g. cash_receipt_id)
        value = format(value, "f")
    text = str(value).strip()
    return text or None


def sfdc_id(comments: str | None) -> str | None:
    """The Salesforce ID from AR_CASH_RECEIPTS_ALL.COMMENTS, written there as [SFDC:...]."""
    m = _SFDC_RE.search(comments or "")
    return (m.group(1) or None) if m else None


def digits(account: str | None) -> str:
    """Account numbers compared as digits only (EBS may store dashes or spaces)."""
    return re.sub(r"[^0-9]", "", account or "")


def _receipt_sql(s: OraSettings, where: str) -> str:
    """The receipt query (the Oracle team's join), plus the conditions the matcher needs:
    operating unit, PKR, and the PMT payment schedule's due date as the maturity date."""
    e = s.ebs_schema
    return (
        "SELECT cr.cash_receipt_id, cr.receipt_number, cr.amount, cr.currency_code, "
        "cr.receipt_date, cr.attribute7 AS cheque_no, cr.attribute6 AS customer_bank, "
        "cr.attribute8 AS mode_of_receipt, cr.comments, ba.bank_account_num, "
        "ba.bank_account_type, h.status, "
        f"(SELECT MIN(ps.due_date) FROM {e}.ar_payment_schedules_all ps "
        " WHERE ps.cash_receipt_id = cr.cash_receipt_id AND ps.class = 'PMT') AS maturity_date "
        f"FROM {e}.ar_cash_receipts_all cr "
        f"JOIN {e}.ar_cash_receipt_history_all h ON h.cash_receipt_id = cr.cash_receipt_id "
        " AND h.current_record_flag = 'Y' "
        f"JOIN {e}.ce_bank_acct_uses_all u ON u.bank_acct_use_id = cr.remit_bank_acct_use_id "
        f"JOIN {e}.ce_bank_accounts ba ON ba.bank_account_id = u.bank_account_id "
        "WHERE cr.org_id = :org_id AND " + where)


def _payment_mode(row: dict[str, Any]) -> str:
    """EBS has no cheque/cash flag (confirmed). ONLINE CASH DEPOSIT in ATTRIBUTE8 is cash;
    otherwise a receipt with a cheque number (ATTRIBUTE7) is a cheque."""
    if (_text(row.get("mode_of_receipt")) or "").upper() == "ONLINE CASH DEPOSIT":
        return "CASH"
    return "CHEQUE" if _text(row.get("cheque_no")) else "CASH"


def _collection(row: dict[str, Any], bank: str, account_type: str) -> Collection:
    rid = _text(row["cash_receipt_id"])
    if rid is None:
        raise SourceDataError("A receipt has no cash_receipt_id")
    what = f"EBS receipt {rid} ({_text(row.get('receipt_number')) or 'no number'})"
    status = _text(row["status"])
    if status not in (REMITTED, CLEARED):
        raise SourceDataError(f"{what}: unexpected status {status!r}")
    mode = _payment_mode(row)
    return Collection(
        col_no=rid, customer="",
        amount=_money(row["amount"], what), payment_mode=mode,
        receipt_date=_day(row["receipt_date"], what, "receipt_date", required=True),
        maturity_date=_day(row["maturity_date"], what, "maturity_date (PMT due date)",
                           required=mode == "CHEQUE"),
        cheque_no=_text(row["cheque_no"]) if mode == "CHEQUE" else None,
        bank_ref=None,                      # no bank reference column exists in EBS (confirmed)
        remit_bank=bank, remit_account=digits(_text(row["bank_account_num"])),
        account_type=account_type, status=status, customer_bank=_text(row.get("customer_bank")))


def collections_for_account(conn, bank: str, account_no: str) -> list[Collection]:
    """EBS receipts (REMITTED, and CLEARED for the returned-cheque rule) on one company account.

    In shadow mode a receipt we already decided WOULD_CLEAR counts as CLEARED, so it
    can't be matched twice. Raises SourceDataError if any receipt can't be read safely:
    the bank txn then goes to review rather than being decided on partial data.
    """
    account_type = company_accounts().get((bank, account_no))
    if account_type is None:
        return []                         # not our account: the engine reports NO_MATCH
    s = settings()
    sql = _receipt_sql(s, "cr.currency_code = :ccy AND h.status IN (:remitted, :cleared) "
                          "AND REGEXP_REPLACE(ba.bank_account_num, '[^0-9]', '') = :account")
    with conn.cursor() as cur:
        cur.execute(sql, {"org_id": s.org_id, "ccy": CURRENCY, "remitted": REMITTED,
                          "cleared": CLEARED, "account": account_no})
        rows = _rows(cur)
    records = [_collection(r, bank, account_type) for r in rows]
    if shadow_mode():
        done = would_clear_ids(conn, [c.col_no for c in records if c.status == REMITTED])
        records = [replace(c, status=CLEARED) if c.col_no in done else c for c in records]
    return records


def list_remitted(conn, limit: int = 50, account: str | None = None) -> tuple[list[dict], int, Decimal]:
    """The newest REMITTED receipts (up to limit), with the count and total of all of them."""
    s = settings()
    where = "cr.currency_code = :ccy AND h.status = :remitted"
    binds: dict[str, Any] = {"org_id": s.org_id, "ccy": CURRENCY, "remitted": REMITTED}
    if account:
        where += " AND REGEXP_REPLACE(ba.bank_account_num, '[^0-9]', '') = :account"
        binds["account"] = digits(account)
    sql = _receipt_sql(s, where)
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*), SUM(amount) FROM ({sql})", binds)
        n, total = cur.fetchone()
        cur.execute(sql + " ORDER BY cr.receipt_date DESC, cr.cash_receipt_id DESC "
                          "FETCH FIRST :n ROWS ONLY", {**binds, "n": limit})
        rows = _rows(cur)
    for r in rows:
        r["sfdc_id"] = sfdc_id(r.get("comments"))
        r["payment_mode"] = _payment_mode(r)
    return rows, int(n), _sum(total)


def remitted_summary(conn) -> tuple[int, Decimal]:
    """Count and total of REMITTED PKR receipts in the operating unit (all accounts)."""
    _, n, total = list_remitted(conn, limit=1)
    return n, total


def remitted_by_account(conn) -> list[dict[str, Any]]:
    """Count and total of REMITTED receipts for each company account in COMPANY_ACCOUNTS."""
    out = []
    for (bank, acct), typ in company_accounts().items():
        _, n, total = list_remitted(conn, limit=1, account=acct)
        out.append({"bank": bank, "account_no": acct, "account_type": typ, "n": n, "total": total})
    return out


def find_receipts(conn, key: str) -> list[dict[str, Any]]:
    """Receipts by CASH_RECEIPT_ID (all digits) or RECEIPT_NUMBER, any status or currency."""
    s = settings()
    where = "(cr.receipt_number = :key" + (" OR cr.cash_receipt_id = :rid)" if key.isdigit() else ")")
    binds: dict[str, Any] = {"org_id": s.org_id, "key": key}
    if key.isdigit():
        binds["rid"] = int(key)
    with conn.cursor() as cur:
        cur.execute(_receipt_sql(s, where) + " ORDER BY cr.cash_receipt_id", binds)
        rows = _rows(cur)
    for r in rows:
        r["sfdc_id"] = sfdc_id(r.get("comments"))
        r["payment_mode"] = _payment_mode(r)
    return rows


def receipt_history(conn, cash_receipt_id: int) -> list[dict[str, Any]]:
    e = settings().ebs_schema
    with conn.cursor() as cur:
        cur.execute(f"SELECT status, current_record_flag, gl_date, trx_date, amount, creation_date "
                    f"FROM {e}.ar_cash_receipt_history_all WHERE cash_receipt_id = :rid "
                    "ORDER BY cash_receipt_history_id", {"rid": cash_receipt_id})
        return _rows(cur)


def our_rows_for_receipt(conn, cash_receipt_id: int) -> dict[str, list[dict[str, Any]]]:
    """Our decisions and audit rows about one receipt."""
    with conn.cursor() as cur:
        cur.execute("SELECT decided_at, bank, txn_id, mode_name, outcome, reason_code, "
                    "ebs_status_before, ebs_status_after FROM decisions "
                    "WHERE cash_receipt_id = :rid ORDER BY decided_at", {"rid": cash_receipt_id})
        decisions = _rows(cur)
        cur.execute("SELECT event_time, actor, action, bank, txn_id, decision, reason FROM audit_log "
                    "WHERE cash_receipt_id = :rid ORDER BY audit_id", {"rid": cash_receipt_id})
        audit = _rows(cur)
    return {"decisions": decisions, "audit": audit}


# ================================================================ clearing in EBS (write mode)
def _lock_receipt(conn, cash_receipt_id: int) -> dict[str, Any] | None:
    """Lock the receipt row and read its current status, receipt number and SFDC id."""
    e = settings().ebs_schema
    with conn.cursor() as cur:
        cur.execute(f"SELECT cr.receipt_number, cr.comments, h.status "
                    f"FROM {e}.ar_cash_receipts_all cr "
                    f"JOIN {e}.ar_cash_receipt_history_all h ON h.cash_receipt_id = cr.cash_receipt_id "
                    " AND h.current_record_flag = 'Y' "
                    "WHERE cr.cash_receipt_id = :rid FOR UPDATE OF cr.cash_receipt_id WAIT 10",
                    {"rid": cash_receipt_id})
        rows = _rows(cur)
    return rows[0] if rows else None


def receipt_status(conn, cash_receipt_id: int) -> str | None:
    e = settings().ebs_schema
    with conn.cursor() as cur:
        cur.execute(f"SELECT status FROM {e}.ar_cash_receipt_history_all "
                    "WHERE cash_receipt_id = :rid AND current_record_flag = 'Y'",
                    {"rid": cash_receipt_id})
        row = cur.fetchone()
    return row[0] if row else None


def clear_in_ebs(conn, cash_receipt_id: int, value_date: date | None, amount: Decimal) -> None:
    """Clear one receipt in EBS with the standard AR clearing API, on THIS connection.

    NOT IMPLEMENTED: waiting for the method from the Oracle team. When it arrives:
      * call it here with cur.callproc(...), passing cash_receipt_id, value_date
        (the clearing/value date) and amount;
      * the API must NOT commit (p_commit => FND_API.G_FALSE): the caller commits it
        together with our BANK_TXNS/AUDIT_LOG rows, or rolls it all back;
      * raise on any API error (x_return_status <> 'S'), with its messages;
      * the Oracle team must also say what session setup the API needs
        (fnd_global.apps_initialize user/responsibility, mo_global org context);
      * then set EBS_CLEAR_API_READY = True.
    """
    raise NotImplementedError(
        "clear_in_ebs: no AR clearing API yet (waiting for the method from the Oracle team)")


def clear_collection(conn, col_no: str, bank: str, txn_id: str, cleared_by: str, cleared_at: str,
                     *, value_date: date | None = None, amount: Decimal | None = None) -> ClearOutcome:
    """Write mode: clear EBS receipt col_no (= CASH_RECEIPT_ID) inside the caller's transaction.

    1. Lock the receipt and re-read its status. Not REMITTED -> changed 0 (goes to review).
    2. SAVEPOINT, clear_in_ebs(), re-read the status: it must now be CLEARED.
    3. Any error: ROLLBACK TO SAVEPOINT (EBS back as it was) and raise ClearFailed, so the
       bank txn is still saved, as a HIGH review item with the error.
    The caller commits the clear with our rows; if anything later fails, all of it rolls back.
    """
    rid = int(col_no)
    locked = _lock_receipt(conn, rid)
    before = _text(locked["status"]) if locked else None
    ebs = {"cash_receipt_id": rid,
           "receipt_number": _text(locked["receipt_number"]) if locked else None,
           "sfdc_id": sfdc_id(locked["comments"]) if locked else None,
           "status_before": before}
    if before != REMITTED:
        return ClearOutcome(0, {**ebs, "status_after": before})
    with conn.cursor() as cur:
        cur.execute("SAVEPOINT apc_before_clear")
    try:
        clear_in_ebs(conn, rid, value_date, amount)
        after = receipt_status(conn, rid)
        if after != CLEARED:
            raise ClearFailed(f"status after clearing is {after!r}, expected CLEARED")
    except Exception as exc:  # noqa: BLE001
        with conn.cursor() as cur:
            cur.execute("ROLLBACK TO SAVEPOINT apc_before_clear")
        raise ClearFailed(f"EBS clearing of receipt {rid} failed and was undone: {exc}") from exc
    return ClearOutcome(1, {**ebs, "status_after": after})


# ================================================================ our own tables
def get_bank_txn(conn, bank: str, txn_id: str) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM bank_txns WHERE bank = :bank AND txn_id = :txn_id",
                    {"bank": bank, "txn_id": txn_id})
        rows = _rows(cur)
    if not rows:
        return None
    d = rows[0]
    d["amount"] = _money(d["amount"], f"bank txn {bank}/{txn_id}")
    d["value_date"] = d["value_date"].date() if d["value_date"] is not None else None
    return d


def insert_bank_txn(conn, txn: BankTxn, received_at: str, source: str = "WEBHOOK") -> None:
    with conn.cursor() as cur:
        cur.setinputsizes(raw_payload=oracledb.DB_TYPE_CLOB)
        cur.execute(
            "INSERT INTO bank_txns (txn_id, bank, account_no, account_type, amount, currency, "
            "txn_type, cheque_no, drawee_bank, value_date, txn_time, narration, raw_payload, "
            "received_at, source) "
            "VALUES (:txn_id, :bank, :account_no, :account_type, :amount, :currency, :txn_type, "
            ":cheque_no, :drawee_bank, :value_date, :txn_time, :narration, :raw_payload, "
            ":received_at, :source)",
            {"txn_id": txn.txn_id, "bank": txn.bank, "account_no": txn.account_no,
             "account_type": txn.account_type, "amount": txn.amount, "currency": txn.currency,
             "txn_type": txn.txn_type, "cheque_no": txn.cheque_no,
             "drawee_bank": _cut(txn.drawee_bank, 100), "value_date": txn.value_date,
             "txn_time": _cut(txn.txn_time, 40), "narration": _cut(txn.narration, 400),
             "raw_payload": txn.raw_payload, "received_at": _ts(received_at), "source": source})


def set_bank_txn_match(conn, bank: str, txn_id: str, match_status: str, match_reason: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE bank_txns SET match_status = :st, match_reason = :reason "
                    "WHERE bank = :bank AND txn_id = :txn_id",
                    {"st": match_status, "reason": _cut(match_reason, 1000), "bank": bank,
                     "txn_id": txn_id})
        if cur.rowcount != 1:
            raise RuntimeError(f"bank txn {bank}/{txn_id} not found")


def _rid(col_no: str | None) -> int | None:
    return int(col_no) if col_no is not None else None


def would_clear_ids(conn, ids: list[str]) -> set[str]:
    """Of these receipt ids, the ones already decided WOULD_CLEAR (shadow mode)."""
    found: set[str] = set()
    with conn.cursor() as cur:
        for i in range(0, len(ids), 500):              # IN-list limit is 1000
            chunk = ids[i:i + 500]
            binds = {f"r{n}": int(v) for n, v in enumerate(chunk)}
            cur.execute("SELECT cash_receipt_id FROM decisions WHERE outcome = 'WOULD_CLEAR' "
                        "AND cash_receipt_id IN (" + ", ".join(f":{k}" for k in binds) + ")", binds)
            found.update(_text(r[0]) for r in cur.fetchall())
    return found


def record_decision(conn, *, bank: str, txn_id: str, outcome: str, amount: Decimal,
                    reason_code: str, reason_detail: str, candidates: tuple[str, ...] | list[str],
                    col_no: str | None, decided_at: str, ebs: dict | None = None) -> None:
    ebs = ebs or {}
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO decisions (bank, txn_id, mode_name, outcome, cash_receipt_id, amount, "
            "reason_code, reason_detail, candidate_ids, ebs_status_before, ebs_status_after, decided_at) "
            "VALUES (:bank, :txn_id, :mode, :outcome, :rid, :amount, :code, :detail, :cands, "
            ":before, :after, :at)",
            {"bank": bank, "txn_id": txn_id, "mode": "SHADOW" if shadow_mode() else "WRITE",
             "outcome": outcome, "rid": _rid(col_no), "amount": amount, "code": reason_code,
             "detail": _cut(reason_detail, 1000), "cands": json.dumps(list(candidates)),
             "before": ebs.get("status_before"), "after": ebs.get("status_after"),
             "at": _ts(decided_at)})


def add_review(conn, *, bank: str, txn_id: str, reason_code: str, reason_detail: str,
               candidates: tuple[str, ...] | list[str], priority: str = "NORMAL",
               col_no: str | None = None, created_at: str | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO review_queue (bank, txn_id, priority, reason_code, reason_detail, "
            "candidate_ids, cash_receipt_id, status, created_at) "
            "VALUES (:bank, :txn_id, :priority, :code, :detail, :cands, :rid, :status, :at)",
            {"bank": bank, "txn_id": txn_id, "priority": priority, "code": reason_code,
             "detail": _cut(reason_detail, 2000), "cands": json.dumps(list(candidates)),
             "rid": _rid(col_no), "status": "OPEN", "at": _ts(created_at)})


def add_audit(conn, *, actor: str, action: str, bank: str | None = None, txn_id: str | None = None,
              col_no: str | None = None, decision: str | None = None, reason: str | None = None,
              raw_message: str | None = None, details: dict[str, Any] | None = None,
              event_time: str | None = None) -> None:
    with conn.cursor() as cur:
        cur.setinputsizes(raw=oracledb.DB_TYPE_CLOB, details=oracledb.DB_TYPE_CLOB)
        cur.execute(
            "INSERT INTO audit_log (event_time, actor, action, bank, txn_id, cash_receipt_id, decision, "
            "reason, raw_message, details) "
            "VALUES (:at, :actor, :action, :bank, :txn_id, :rid, :decision, :reason, :raw, :details)",
            {"at": _ts(event_time), "actor": actor, "action": action, "bank": bank,
             "txn_id": txn_id, "rid": _rid(col_no), "decision": decision,
             "reason": _cut(reason, 2000), "raw": raw_message,
             "details": json.dumps(details, default=str) if details else None})


def recent_decisions(conn, since: datetime) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute("SELECT decided_at, bank, txn_id, mode_name, outcome, cash_receipt_id, amount, "
                    "reason_code, ebs_status_before, ebs_status_after "
                    "FROM decisions WHERE decided_at >= :since ORDER BY decided_at",
                    {"since": since})
        return _rows(cur)


# ================================================================ setup and checks
def missing_tables(conn) -> list[str]:
    """Which of our tables don't exist yet in the connected user's schema."""
    with conn.cursor() as cur:
        cur.execute("SELECT table_name FROM user_tables")
        have = {r[0] for r in cur.fetchall()}
    return [t for t in OUR_TABLES if t not in have]


def schema_statements(path: Path = ORACLE_SCHEMA_FILE) -> list[str]:
    """The statements of oracle_schema.sql: separated by lines holding only '/'."""
    out = []
    for chunk in re.split(r"^[ \t]*/[ \t]*$", path.read_text(encoding="utf-8"), flags=re.M):
        code = [ln for ln in chunk.splitlines() if ln.strip() and not ln.strip().startswith("--")]
        if code:
            out.append("\n".join(code))
    return out


def create_schema(conn) -> list[str]:
    """Create our tables. Refuses if any of them already exists (never drops anything)."""
    present = [t for t in OUR_TABLES if t not in missing_tables(conn)]
    if present:
        raise ConfigError("Already present in this schema: " + ", ".join(present)
                          + ". Nothing was changed.")
    done = []
    with conn.cursor() as cur:
        for stmt in schema_statements():
            cur.execute(stmt)
            done.append(" ".join(stmt.split()[:3]))
    return done
