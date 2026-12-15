"""SQLite database access (DB_BACKEND=sqlite, the default). All SQLite SQL lives here.

The Oracle EBS TEST backend is db_oracle.py, with the same functions for the
clearing step; app/store.py picks one. No other module contains SQL.

Portability rules:
  * Queries use standard SQL only, with named binds (:name); both sqlite3
    and python-oracledb accept that style.
  * No LIMIT, RETURNING, upserts, or SQLite date functions in queries.
    Timestamps and dates are passed in from Python.
  * Transactions use the DB-API commit()/rollback() only.
  * Only connect() and reset_database() are SQLite-specific. The conversions
    between Python and stored values (_amount_*, _date_*) are the other
    place that changes for Oracle, where amounts are NUMBER(15,2) and dates
    are DATE.

Money: stored as integer paisa in SQLite, always handled as Decimal in Python.
"""

import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import BankTxn, Collection
from .money import from_paisa, to_paisa

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_FILE = REPO_ROOT / "db" / "schema.sql"
SEED_FILE = REPO_ROOT / "db" / "seed.sql"
DEFAULT_DB_PATH = REPO_ROOT / "db" / "dev.sqlite"

# What the seed must contain. reset_database() refuses to keep a database that differs.
SEED_EXPECTED = {
    "remitted_count": 50,
    "remitted_total": Decimal("48764084.07"),
    "reversed_count": 1,
    "cleared_count": 1,
    "distinct_customers": 12,
    "ravi_rows": 4,  # 'Ravi Hardware & Cement': guards against '&' mangling
}


class SeedCheckError(RuntimeError):
    pass


# Errors where retrying the whole transaction is safe and may succeed: another
# request held the write lock, or inserted the same (bank, txn_id) first.
# (python-oracledb has exceptions with the same DB-API names.)
RETRYABLE_ERRORS = (sqlite3.OperationalError, sqlite3.IntegrityError)



def shadow_mode() -> bool:
    """The demo database really clears records (db_oracle.py may run in shadow mode)."""
    return False


# ---------------------------------------------------------------- conversions
def _amount_to_db(amount: Decimal) -> int:
    return to_paisa(amount)


def _amount_from_db(value: Any) -> Decimal:
    return from_paisa(value)


def _date_to_db(d: date | None) -> str | None:
    return d.isoformat() if d is not None else None


def _date_from_db(value: Any) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ---------------------------------------------------------------- connection
def db_path() -> Path:
    return Path(os.environ.get("SQLITE_PATH", DEFAULT_DB_PATH))


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open the database with foreign keys enforced and DB-API transactions."""
    p = Path(path) if path is not None else db_path()
    if not p.exists():
        raise FileNotFoundError(f"No database at {p}. Run: python -m app.manage reset-db")
    conn = sqlite3.connect(p, autocommit=True)
    conn.execute("PRAGMA foreign_keys = ON")      # must be set outside a transaction
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.autocommit = False                       # from here on: commit()/rollback()
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Everything inside commits together, or nothing does."""
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _existing_users(p: Path) -> list[dict[str, Any]]:
    """Users in an existing database file (kept across reset-db), or [] if none."""
    if not p.exists():
        return []
    old = sqlite3.connect(p)
    old.row_factory = sqlite3.Row
    try:
        try:
            return [dict(r) for r in old.execute(
                "SELECT username, full_name, password_hash, role, active, must_change_password, "
                "created_at FROM users")]
        except sqlite3.OperationalError:       # database from before must_change_password
            return [{**dict(r), "must_change_password": 0} for r in old.execute(
                "SELECT username, full_name, password_hash, role, active, created_at FROM users")]
    except sqlite3.Error:
        return []
    finally:
        old.close()


def reset_database(path: Path | str | None = None, keep_users: bool = True) -> dict[str, Any]:
    """Delete and rebuild the database from schema.sql + seed.sql, then self-check.

    Login accounts are carried over (keep_users); sessions are not, so everyone
    logs in again. If the self-check fails, the new file is deleted and
    SeedCheckError is raised.
    """
    p = Path(path) if path is not None else db_path()
    users = _existing_users(p) if keep_users else []
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(str(p) + suffix).unlink(missing_ok=True)
    p.parent.mkdir(parents=True, exist_ok=True)

    raw = sqlite3.connect(p, autocommit=True)
    try:
        raw.execute("PRAGMA foreign_keys = ON")
        raw.executescript(
            "BEGIN;\n" + SCHEMA_FILE.read_text(encoding="utf-8")
            + "\n" + SEED_FILE.read_text(encoding="utf-8") + "\nCOMMIT;"
        )
    except BaseException:
        raw.close()
        p.unlink(missing_ok=True)
        raise
    raw.close()

    conn = connect(p)
    try:
        stats = seed_stats(conn)
        problems = _seed_problems(conn, stats)
    finally:
        conn.close()
    if problems:
        p.unlink(missing_ok=True)
        raise SeedCheckError("Seed self-check failed; database deleted:\n  " + "\n  ".join(problems))
    if users:
        conn = connect(p)
        try:
            with transaction(conn):
                for u in users:
                    conn.execute(
                        "INSERT INTO users (username, full_name, password_hash, role, active, "
                        "must_change_password, created_at) VALUES (:username, :full_name, "
                        ":password_hash, :role, :active, :must_change_password, :created_at)", u)
        finally:
            conn.close()
    stats["users_kept"] = len(users)
    return stats


def _seed_problems(conn: sqlite3.Connection, stats: dict[str, Any]) -> list[str]:
    problems = [f"{k}: expected {v}, got {stats[k]}"
                for k, v in SEED_EXPECTED.items() if stats[k] != v]
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk:
        problems.append(f"foreign key violations: {len(fk)}")
    return problems


def _schema_statement(pattern: str) -> str:
    m = re.search(pattern, SCHEMA_FILE.read_text(encoding="utf-8"), re.S)
    if not m:
        raise RuntimeError(f"schema.sql has no statement matching {pattern!r}")
    return m.group(0)


DEMO_TABLES = ("review_queue", "recon_lines", "recon_runs", "collections", "bank_txns", "audit_log")


def reset_demo_data(path: Path | str | None = None, actor: str = "manage") -> dict[str, Any]:
    """DEV ONLY: put the demo data back to the fresh seed, in place, in ONE transaction.

    Unlike reset_database() the file is not deleted, so a running server keeps
    working and logins and sessions stay. The audit log is append-only, so its
    no-delete trigger is dropped and re-created inside the same transaction.
    If anything fails, including the seed self-check, everything rolls back and
    the old data is untouched. (SQLite-specific, like reset_database.)
    """
    p = Path(path) if path is not None else db_path()
    trigger = _schema_statement(r"CREATE TRIGGER audit_log_no_delete.*?END;")
    raw = sqlite3.connect(p, autocommit=True)
    raw.row_factory = sqlite3.Row
    try:
        raw.execute("PRAGMA foreign_keys = ON")
        raw.execute("PRAGMA busy_timeout = 5000")
        try:
            raw.executescript(
                "BEGIN IMMEDIATE;\nDROP TRIGGER audit_log_no_delete;\n"
                + "".join(f"DELETE FROM {t};\n" for t in DEMO_TABLES)
                + trigger + "\n" + SEED_FILE.read_text(encoding="utf-8"))
            stats = seed_stats(raw)
            problems = _seed_problems(raw, stats)
            if problems:
                raise SeedCheckError("Seed self-check failed; nothing was changed:\n  "
                                     + "\n  ".join(problems))
            add_audit(raw, actor=actor, action="DEMO_RESET", decision="NONE",
                      reason="Demo data reset to the seed (dev only)")
            raw.execute("COMMIT")
        except BaseException:
            if raw.in_transaction:
                raw.execute("ROLLBACK")
            raise
    finally:
        raw.close()
    return stats


# ---------------------------------------------------------------- reports
def remitted_summary(conn: sqlite3.Connection) -> tuple[int, Decimal]:
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(amount_paisa), 0) AS total "
        "FROM collections WHERE status = :status", {"status": "REMITTED"}).fetchone()
    return row["n"], _amount_from_db(row["total"])


def seed_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    def scalar(sql: str, **params: Any) -> Any:
        return conn.execute(sql, params).fetchone()[0]

    n, total = remitted_summary(conn)
    return {
        "remitted_count": n,
        "remitted_total": total,
        "reversed_count": scalar("SELECT COUNT(*) FROM collections WHERE status = :s", s="REVERSED"),
        "cleared_count": scalar("SELECT COUNT(*) FROM collections WHERE status = :s", s="CLEARED"),
        "distinct_customers": scalar("SELECT COUNT(DISTINCT customer) FROM collections"),
        "ravi_rows": scalar("SELECT COUNT(*) FROM collections WHERE customer = :c",
                            c="Ravi Hardware & Cement"),
    }


def report(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """The data checks shown by `python -m app.manage check`."""
    def rows(sql: str, **params: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]

    by_status = rows("SELECT status, COUNT(*) AS n FROM collections GROUP BY status ORDER BY status")
    by_account = rows(
        "SELECT remit_bank, account_type, COUNT(*) AS n, SUM(amount_paisa) AS total "
        "FROM collections WHERE status = :s GROUP BY remit_bank, account_type "
        "ORDER BY remit_bank, account_type", s="REMITTED")
    for r in by_account:
        r["total"] = _amount_from_db(r["total"])
    by_mode = rows(
        "SELECT payment_mode, COUNT(*) AS n, "
        "SUM(CASE WHEN bank_ref IS NULL THEN 1 ELSE 0 END) AS no_bank_ref "
        "FROM collections WHERE status = :s GROUP BY payment_mode ORDER BY payment_mode", s="REMITTED")
    ambiguous = rows(
        "SELECT remit_bank, remit_account, amount_paisa, receipt_date, COUNT(*) AS n "
        "FROM collections WHERE status = :s "
        "GROUP BY remit_bank, remit_account, amount_paisa, receipt_date "
        "HAVING COUNT(*) > 1 ORDER BY remit_bank", s="REMITTED")
    for r in ambiguous:
        r["amount"] = _amount_from_db(r.pop("amount_paisa"))
        r["col_nos"] = [x["col_no"] for x in conn.execute(
            "SELECT col_no FROM collections WHERE status = :s AND remit_account = :a "
            "AND amount_paisa = :p AND receipt_date = :d ORDER BY col_no",
            {"s": "REMITTED", "a": r["remit_account"], "p": _amount_to_db(r["amount"]),
             "d": r["receipt_date"]})]
    tables = [{"table": t, "n": conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]}
              for t in ("bank_txns", "review_queue", "audit_log")]
    return {"by_status": by_status, "by_account": by_account, "by_mode": by_mode,
            "ambiguous": ambiguous, "tables": tables}


# ---------------------------------------------------------------- bank txns
def get_bank_txn(conn: sqlite3.Connection, bank: str, txn_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM bank_txns WHERE bank = :bank AND txn_id = :txn_id",
        {"bank": bank, "txn_id": txn_id}).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["amount"] = _amount_from_db(d.pop("amount_paisa"))
    d["value_date"] = _date_from_db(d["value_date"])
    return d


def insert_bank_txn(conn: sqlite3.Connection, txn: BankTxn, received_at: str,
                    source: str = "WEBHOOK") -> None:
    conn.execute(
        "INSERT INTO bank_txns (txn_id, bank, account_no, account_type, amount_paisa, currency, "
        "txn_type, cheque_no, drawee_bank, value_date, txn_time, narration, raw_payload, received_at, "
        "source) "
        "VALUES (:txn_id, :bank, :account_no, :account_type, :amount, :currency, :txn_type, "
        ":cheque_no, :drawee_bank, :value_date, :txn_time, :narration, :raw_payload, :received_at, "
        ":source)",
        {"txn_id": txn.txn_id, "bank": txn.bank, "account_no": txn.account_no,
         "account_type": txn.account_type, "amount": _amount_to_db(txn.amount),
         "currency": txn.currency, "txn_type": txn.txn_type, "cheque_no": txn.cheque_no,
         "drawee_bank": txn.drawee_bank, "value_date": _date_to_db(txn.value_date),
         "txn_time": txn.txn_time, "narration": txn.narration, "raw_payload": txn.raw_payload,
         "received_at": received_at, "source": source})


def set_bank_txn_match(conn: sqlite3.Connection, bank: str, txn_id: str,
                       match_status: str, match_reason: str) -> None:
    cur = conn.execute(
        "UPDATE bank_txns SET match_status = :st, match_reason = :reason "
        "WHERE bank = :bank AND txn_id = :txn_id",
        {"st": match_status, "reason": match_reason, "bank": bank, "txn_id": txn_id})
    if cur.rowcount != 1:
        raise RuntimeError(f"bank txn {bank}/{txn_id} not found")


# ---------------------------------------------------------------- collections
_COLLECTION_COLS = ("col_no, customer, amount_paisa, payment_mode, receipt_date, maturity_date, "
                    "cheque_no, bank_ref, remit_bank, remit_account, account_type, status, customer_bank")


def _collection(row: sqlite3.Row) -> Collection:
    return Collection(
        col_no=row["col_no"], customer=row["customer"],
        amount=_amount_from_db(row["amount_paisa"]), payment_mode=row["payment_mode"],
        receipt_date=_date_from_db(row["receipt_date"]),
        maturity_date=_date_from_db(row["maturity_date"]),
        cheque_no=row["cheque_no"], bank_ref=row["bank_ref"], remit_bank=row["remit_bank"],
        remit_account=row["remit_account"], account_type=row["account_type"],
        status=row["status"], customer_bank=row["customer_bank"])


def collections_for_account(conn: sqlite3.Connection, bank: str, account_no: str) -> list[Collection]:
    """All collections (any status) remitted to one company bank account."""
    rows = conn.execute(
        f"SELECT {_COLLECTION_COLS} FROM collections "
        "WHERE remit_bank = :bank AND remit_account = :account ORDER BY col_no",
        {"bank": bank, "account": account_no}).fetchall()
    return [_collection(r) for r in rows]


def remitted_collections(conn: sqlite3.Connection) -> list[Collection]:
    rows = conn.execute(
        f"SELECT {_COLLECTION_COLS} FROM collections WHERE status = :s ORDER BY col_no",
        {"s": "REMITTED"}).fetchall()
    return [_collection(r) for r in rows]


def find_collection(conn: sqlite3.Connection, col_no: str) -> Collection | None:
    row = conn.execute(f"SELECT {_COLLECTION_COLS} FROM collections WHERE col_no = :c",
                       {"c": col_no}).fetchone()
    return _collection(row) if row else None


def get_collection(conn: sqlite3.Connection, col_no: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM collections WHERE col_no = :c", {"c": col_no}).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["amount"] = _amount_from_db(d.pop("amount_paisa"))
    return d


def clear_collection(conn: sqlite3.Connection, col_no: str, bank: str, txn_id: str,
                     cleared_by: str, cleared_at: str, *, value_date: date | None = None,
                     amount: Decimal | None = None) -> int:
    """Mark one record CLEARED. Only succeeds if it is still REMITTED.

    Returns the number of rows changed (1, or 0 if someone else changed it first).
    """
    cur = conn.execute(
        "UPDATE collections SET status = :cleared, cleared_at = :at, cleared_by = :by, "
        "matched_bank = :bank, matched_txn_id = :txn_id "
        "WHERE col_no = :col_no AND status = :remitted",
        {"cleared": "CLEARED", "at": cleared_at, "by": cleared_by, "bank": bank,
         "txn_id": txn_id, "col_no": col_no, "remitted": "REMITTED"})
    return cur.rowcount


# ---------------------------------------------------------------- review + audit
def add_review(conn: sqlite3.Connection, *, bank: str, txn_id: str, reason_code: str,
               reason_detail: str, candidates: tuple[str, ...] | list[str],
               priority: str = "NORMAL", col_no: str | None = None,
               created_at: str | None = None) -> None:
    conn.execute(
        "INSERT INTO review_queue (bank, txn_id, priority, reason_code, reason_detail, "
        "candidate_cols, col_no, status, created_at) "
        "VALUES (:bank, :txn_id, :priority, :code, :detail, :cands, :col_no, :status, :at)",
        {"bank": bank, "txn_id": txn_id, "priority": priority, "code": reason_code,
         "detail": reason_detail, "cands": json.dumps(list(candidates)), "col_no": col_no,
         "status": "OPEN", "at": created_at or now_utc()})


def reviews_for_txn(conn: sqlite3.Connection, bank: str, txn_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM review_queue WHERE bank = :bank AND txn_id = :txn_id ORDER BY review_id",
        {"bank": bank, "txn_id": txn_id}).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["candidate_cols"] = json.loads(d["candidate_cols"])
        out.append(d)
    return out


def add_audit(conn: sqlite3.Connection, *, actor: str, action: str, bank: str | None = None,
              txn_id: str | None = None, col_no: str | None = None, decision: str | None = None,
              reason: str | None = None, raw_message: str | None = None,
              details: dict[str, Any] | None = None, event_time: str | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log (event_time, actor, action, bank, txn_id, col_no, decision, "
        "reason, raw_message, details) "
        "VALUES (:at, :actor, :action, :bank, :txn_id, :col_no, :decision, :reason, :raw, :details)",
        {"at": event_time or now_utc(), "actor": actor, "action": action, "bank": bank,
         "txn_id": txn_id, "col_no": col_no, "decision": decision, "reason": reason,
         "raw": raw_message, "details": json.dumps(details, default=str) if details else None})


def audit_for_txn(conn: sqlite3.Connection, bank: str, txn_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM audit_log WHERE bank = :bank AND txn_id = :txn_id ORDER BY audit_id",
        {"bank": bank, "txn_id": txn_id}).fetchall()
    return [dict(r) for r in rows]


def audit_by_action(conn: sqlite3.Connection, action: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM audit_log WHERE action = :a ORDER BY audit_id",
                        {"a": action}).fetchall()
    return [dict(r) for r in rows]


def count_rows(conn: sqlite3.Connection, table: str) -> int:
    if table not in {"bank_txns", "review_queue", "audit_log", "collections"}:
        raise ValueError(table)
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ================================================================ review page
# ---------------------------------------------------------------- users + sessions
def create_user(conn: sqlite3.Connection, *, username: str, full_name: str, password_hash: str,
                role: str, created_at: str, must_change_password: bool = False) -> None:
    conn.execute(
        "INSERT INTO users (username, full_name, password_hash, role, active, must_change_password, "
        "created_at) VALUES (:u, :n, :h, :r, 1, :m, :at)",
        {"u": username, "n": full_name, "h": password_hash, "r": role,
         "m": 1 if must_change_password else 0, "at": created_at})


def set_password_hash(conn: sqlite3.Connection, username: str, password_hash: str,
                      must_change_password: bool = False) -> int:
    """Replace a user's password hash. Returns rows changed (0 = no such user)."""
    return conn.execute(
        "UPDATE users SET password_hash = :h, must_change_password = :m WHERE username = :u",
        {"h": password_hash, "m": 1 if must_change_password else 0, "u": username}).rowcount


def delete_other_sessions(conn: sqlite3.Connection, username: str, keep_token_hash: str) -> int:
    return conn.execute("DELETE FROM sessions WHERE username = :u AND token_hash <> :t",
                        {"u": username, "t": keep_token_hash}).rowcount


def delete_sessions_for_user(conn: sqlite3.Connection, username: str) -> int:
    """Log a user out everywhere."""
    return conn.execute("DELETE FROM sessions WHERE username = :u", {"u": username}).rowcount


def get_user(conn: sqlite3.Connection, username: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM users WHERE username = :u", {"u": username}).fetchone()
    return dict(row) if row else None


def create_session(conn: sqlite3.Connection, *, token_hash: str, username: str, csrf_token: str,
                   created_at: str, expires_at: str) -> None:
    conn.execute(
        "INSERT INTO sessions (token_hash, username, csrf_token, created_at, expires_at) "
        "VALUES (:t, :u, :c, :at, :exp)",
        {"t": token_hash, "u": username, "c": csrf_token, "at": created_at, "exp": expires_at})


def get_session(conn: sqlite3.Connection, token_hash: str, now: str) -> dict[str, Any] | None:
    """A live session for an active user, or None."""
    row = conn.execute(
        "SELECT s.token_hash, s.csrf_token, s.expires_at, u.username, u.full_name, u.role, "
        "u.must_change_password "
        "FROM sessions s JOIN users u ON u.username = s.username "
        "WHERE s.token_hash = :t AND s.expires_at > :now AND u.active = 1",
        {"t": token_hash, "now": now}).fetchone()
    return dict(row) if row else None


def delete_session(conn: sqlite3.Connection, token_hash: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = :t", {"t": token_hash})


def delete_expired_sessions(conn: sqlite3.Connection, now: str) -> None:
    conn.execute("DELETE FROM sessions WHERE expires_at <= :now", {"now": now})


def count_failed_logins(conn: sqlite3.Connection, username: str, since: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action = :a AND actor = :u AND event_time >= :since",
        {"a": "LOGIN_FAILED", "u": username, "since": since}).fetchone()[0]


# ---------------------------------------------------------------- dashboard
def dashboard_totals(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    """Totals for one day (start <= t < end, UTC ISO strings), per bank and CD/PLS."""
    p = {"start": start, "end": end}
    out: dict[tuple[str, str], dict[str, Any]] = {}

    def cell(bank: str, acct: str | None) -> dict[str, Any]:
        key = (bank, acct or "?")
        return out.setdefault(key, {"bank": key[0], "account_type": key[1],
                                    "auto_n": 0, "auto_amt": Decimal("0.00"),
                                    "manual_n": 0, "manual_amt": Decimal("0.00"),
                                    "review_n": 0, "review_amt": Decimal("0.00"), "review_open": 0})

    for r in conn.execute(
            "SELECT remit_bank, account_type, "
            "SUM(CASE WHEN cleared_by = 'AUTO' THEN 1 ELSE 0 END) AS auto_n, "
            "SUM(CASE WHEN cleared_by = 'AUTO' THEN amount_paisa ELSE 0 END) AS auto_p, "
            "SUM(CASE WHEN cleared_by <> 'AUTO' THEN 1 ELSE 0 END) AS manual_n, "
            "SUM(CASE WHEN cleared_by <> 'AUTO' THEN amount_paisa ELSE 0 END) AS manual_p "
            "FROM collections WHERE cleared_at >= :start AND cleared_at < :end "
            "GROUP BY remit_bank, account_type", p):
        c = cell(r["remit_bank"], r["account_type"])
        c["auto_n"], c["auto_amt"] = r["auto_n"], _amount_from_db(r["auto_p"])
        c["manual_n"], c["manual_amt"] = r["manual_n"], _amount_from_db(r["manual_p"])

    for r in conn.execute(
            "SELECT rq.bank, bt.account_type, COUNT(*) AS n, SUM(bt.amount_paisa) AS p, "
            "SUM(CASE WHEN rq.status = 'OPEN' THEN 1 ELSE 0 END) AS open_n "
            "FROM review_queue rq JOIN bank_txns bt ON bt.bank = rq.bank AND bt.txn_id = rq.txn_id "
            "WHERE rq.created_at >= :start AND rq.created_at < :end "
            "GROUP BY rq.bank, bt.account_type", p):
        c = cell(r["bank"], r["account_type"])
        c["review_n"], c["review_amt"], c["review_open"] = r["n"], _amount_from_db(r["p"]), r["open_n"]

    rejected = {r["bank"]: r["n"] for r in conn.execute(
        "SELECT bank, COUNT(*) AS n FROM audit_log "
        "WHERE action = 'REJECTED' AND event_time >= :start AND event_time < :end GROUP BY bank", p)}
    open_total = conn.execute("SELECT COUNT(*) FROM review_queue WHERE status = 'OPEN'").fetchone()[0]
    open_high = conn.execute("SELECT COUNT(*) FROM review_queue WHERE status = 'OPEN' "
                             "AND priority = 'HIGH'").fetchone()[0]
    return {"rows": [out[k] for k in sorted(out)], "rejected": rejected,
            "open_total": open_total, "open_high": open_high}


# ---------------------------------------------------------------- review queue
_REVIEW_SELECT = (
    "SELECT rq.*, bt.account_no, bt.account_type, bt.amount_paisa, bt.currency, bt.txn_type, "
    "bt.cheque_no, bt.drawee_bank, bt.value_date, bt.txn_time, bt.narration, bt.raw_payload, "
    "bt.received_at, bt.match_status, bt.source, c.status AS col_status "
    "FROM review_queue rq JOIN bank_txns bt ON bt.bank = rq.bank AND bt.txn_id = rq.txn_id "
    "LEFT JOIN collections c ON c.col_no = rq.col_no ")


def _review(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["amount"] = _amount_from_db(d.pop("amount_paisa"))
    d["candidate_cols"] = json.loads(d["candidate_cols"])
    return d


def list_reviews(conn: sqlite3.Connection, status: str | None = "OPEN") -> list[dict[str, Any]]:
    """HIGH priority first, then oldest first."""
    where, params = "", {}
    if status:
        where, params = "WHERE rq.status = :st ", {"st": status}
    rows = conn.execute(
        _REVIEW_SELECT + where +
        "ORDER BY CASE rq.priority WHEN 'HIGH' THEN 0 ELSE 1 END, rq.created_at, rq.review_id",
        params).fetchall()
    return [_review(r) for r in rows]


def get_review(conn: sqlite3.Connection, review_id: int) -> dict[str, Any] | None:
    row = conn.execute(_REVIEW_SELECT + "WHERE rq.review_id = :id", {"id": review_id}).fetchone()
    return _review(row) if row else None


def claim_review(conn: sqlite3.Connection, review_id: int, *, resolution: str, resolved_by: str,
                 resolved_at: str, note: str, resolved_col_no: str | None = None) -> int:
    """Resolve an OPEN item. Returns 1, or 0 if it was not OPEN (already resolved)."""
    return conn.execute(
        "UPDATE review_queue SET status = 'RESOLVED', resolution = :res, resolved_by = :by, "
        "resolved_at = :at, resolution_note = :note, resolved_col_no = :col "
        "WHERE review_id = :id AND status = 'OPEN'",
        {"res": resolution, "by": resolved_by, "at": resolved_at, "note": note,
         "col": resolved_col_no, "id": review_id}).rowcount


def manual_candidates(conn: sqlite3.Connection, bank: str, account_no: str, account_type: str | None,
                      amount: Decimal) -> list[dict[str, Any]]:
    """REMITTED records a person may clear this credit against: same bank, account,
    account type and EXACTLY equal amount (date, cheque no and reference are for the
    person to judge)."""
    rows = conn.execute(
        "SELECT * FROM collections WHERE status = 'REMITTED' AND remit_bank = :b "
        "AND remit_account = :a AND account_type = :t AND amount_paisa = :p ORDER BY col_no",
        {"b": bank, "a": account_no, "t": account_type, "p": _amount_to_db(amount)}).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["amount"] = _amount_from_db(d.pop("amount_paisa"))
        out.append(d)
    return out


def record_reversal(conn: sqlite3.Connection, col_no: str, *, reversed_by: str, reversed_at: str,
                    reversal_ref: str) -> int:
    """Mark a CLEARED or REMITTED record REVERSED, with the Oracle reversal reference.

    Returns rows changed: 0 if it is already REVERSED (a double submit changes nothing).
    The clearing details (cleared_at, matched txn) are kept as history.
    """
    return conn.execute(
        "UPDATE collections SET status = 'REVERSED', reversed_at = :at, reversed_by = :by, "
        "reversal_ref = :ref WHERE col_no = :c AND status IN ('CLEARED','REMITTED')",
        {"c": col_no, "at": reversed_at, "by": reversed_by, "ref": reversal_ref}).rowcount


def collection_cleared_by_txn(conn: sqlite3.Connection, bank: str, txn_id: str) -> str | None:
    row = conn.execute("SELECT col_no FROM collections WHERE matched_bank = :b AND matched_txn_id = :t",
                       {"b": bank, "t": txn_id}).fetchone()
    return row["col_no"] if row else None


# ---------------------------------------------------------------- read-only searches
_MAX_ROWS = 300


def _filters(col_expr: str, txn_expr: str, amount_exprs: list[str], time_expr: str, *,
             col_no: str | None, txn_id: str | None, amount: Decimal | None,
             start: str | None, end: str | None) -> tuple[str, dict[str, Any]]:
    """Build a WHERE clause from fixed SQL fragments; user input only ever goes into binds."""
    parts, params = [], {}
    if col_no:
        parts.append(f"{col_expr} = :col_no")
        params["col_no"] = col_no.strip().upper()
    if txn_id:
        parts.append(f"{txn_expr} = :txn_id")
        params["txn_id"] = txn_id.strip()
    if amount is not None:
        parts.append("(" + " OR ".join(f"{e} = :paisa" for e in amount_exprs) + ")")
        params["paisa"] = _amount_to_db(amount)
    if start and end:
        parts.append(f"{time_expr} >= :start AND {time_expr} < :end")
        params.update(start=start, end=end)
    return ("WHERE " + " AND ".join(parts) + " ") if parts else "", params


def search_cleared(conn: sqlite3.Connection, **f: Any) -> list[dict[str, Any]]:
    where, params = _filters("c.col_no", "c.matched_txn_id", ["c.amount_paisa"], "c.cleared_at", **f)
    base = "WHERE c.cleared_at IS NOT NULL " if not where else where + "AND c.cleared_at IS NOT NULL "
    cur = conn.execute(
        "SELECT c.*, bt.value_date AS txn_value_date FROM collections c "
        "LEFT JOIN bank_txns bt ON bt.bank = c.matched_bank AND bt.txn_id = c.matched_txn_id "
        + base + "ORDER BY c.cleared_at DESC, c.col_no", params)
    out = []
    for r in cur.fetchmany(_MAX_ROWS):
        d = dict(r)
        d["amount"] = _amount_from_db(d.pop("amount_paisa"))
        out.append(d)
    return out


def search_audit(conn: sqlite3.Connection, **f: Any) -> list[dict[str, Any]]:
    where, params = _filters("a.col_no", "a.txn_id", ["bt.amount_paisa", "c.amount_paisa"],
                             "a.event_time", **f)
    cur = conn.execute(
        "SELECT a.*, bt.amount_paisa AS txn_paisa, c.amount_paisa AS col_paisa FROM audit_log a "
        "LEFT JOIN bank_txns bt ON bt.bank = a.bank AND bt.txn_id = a.txn_id "
        "LEFT JOIN collections c ON c.col_no = a.col_no "
        + where + "ORDER BY a.audit_id DESC", params)
    out = []
    for r in cur.fetchmany(_MAX_ROWS):
        d = dict(r)
        paisa = d.pop("txn_paisa") if d["txn_paisa"] is not None else d["col_paisa"]
        d.pop("col_paisa")
        d["amount"] = _amount_from_db(paisa) if paisa is not None else None
        out.append(d)
    return out



# ================================================================ test bank (dev)
def collections_for_picker(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT col_no, customer, amount_paisa, status, remit_bank, account_type "
                        "FROM collections ORDER BY col_no").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["amount"] = _amount_from_db(d.pop("amount_paisa"))
        out.append(d)
    return out


# ================================================================ reconciliation
def bank_txns_for_day(conn: sqlite3.Connection, bank: str, account_no: str, day: date,
                      source: str | None = None) -> list[dict[str, Any]]:
    """Bank txns on one account with this value date (optionally only one source)."""
    sql = ("SELECT * FROM bank_txns WHERE bank = :b AND account_no = :a AND value_date = :d ")
    params: dict[str, Any] = {"b": bank, "a": account_no, "d": _date_to_db(day)}
    if source:
        sql += "AND source = :src "
        params["src"] = source
    out = []
    for r in conn.execute(sql + "ORDER BY received_at, id", params).fetchall():
        d = dict(r)
        d["amount"] = _amount_from_db(d.pop("amount_paisa"))
        d["value_date"] = _date_from_db(d["value_date"])
        out.append(d)
    return out


def review_exists(conn: sqlite3.Connection, bank: str, txn_id: str, reason_code: str) -> bool:
    """Any review item (open or resolved) with this reason for this bank txn."""
    return conn.execute(
        "SELECT COUNT(*) FROM review_queue WHERE bank = :b AND txn_id = :t AND reason_code = :r",
        {"b": bank, "t": txn_id, "r": reason_code}).fetchone()[0] > 0


def insert_recon_run(conn: sqlite3.Connection, *, bank: str, account_no: str, account_type: str,
                     statement_date: date, file_name: str, file_sha256: str, imported_at: str,
                     imported_by: str, lines_n: int, credits_n: int, credits_total: Decimal) -> int:
    cur = conn.execute(
        "INSERT INTO recon_runs (bank, account_no, account_type, statement_date, file_name, "
        "file_sha256, imported_at, imported_by, lines_n, credits_n, credits_paisa, matched_n, "
        "differences_n) VALUES (:b, :a, :t, :d, :f, :sha, :at, :by, :n, :cn, :cp, 0, 0)",
        {"b": bank, "a": account_no, "t": account_type, "d": _date_to_db(statement_date),
         "f": file_name, "sha": file_sha256, "at": imported_at, "by": imported_by, "n": lines_n,
         "cn": credits_n, "cp": _amount_to_db(credits_total)})
    return cur.lastrowid  # Oracle: RETURNING run_id INTO :id


def insert_recon_line(conn: sqlite3.Connection, *, run_id: int, line_no: int | None, txn_ref: str,
                      value_date: date | None, line_type: str, amount: Decimal,
                      cheque_no: str | None, description: str | None, result: str,
                      detail: str | None) -> None:
    conn.execute(
        "INSERT INTO recon_lines (run_id, line_no, txn_ref, value_date, line_type, amount_paisa, "
        "cheque_no, description, result, detail) "
        "VALUES (:run, :no, :ref, :vd, :lt, :p, :chq, :desc, :res, :detail)",
        {"run": run_id, "no": line_no, "ref": txn_ref, "vd": _date_to_db(value_date),
         "lt": line_type, "p": _amount_to_db(amount), "chq": cheque_no, "desc": description,
         "res": result, "detail": detail})


def finish_recon_run(conn: sqlite3.Connection, run_id: int, matched_n: int, differences_n: int) -> None:
    conn.execute("UPDATE recon_runs SET matched_n = :m, differences_n = :d WHERE run_id = :r",
                 {"m": matched_n, "d": differences_n, "r": run_id})


def _run(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["credits_total"] = _amount_from_db(d.pop("credits_paisa"))
    d["statement_date"] = _date_from_db(d["statement_date"])
    return d


def get_recon_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM recon_runs WHERE run_id = :r", {"r": run_id}).fetchone()
    return _run(row) if row else None


def latest_recon_runs(conn: sqlite3.Connection, day: date) -> dict[tuple[str, str], dict[str, Any]]:
    """The most recent import per (bank, account) for a statement date."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM recon_runs WHERE statement_date = :d ORDER BY run_id",
                          {"d": _date_to_db(day)}).fetchall():
        out[(r["bank"], r["account_no"])] = _run(r)    # later runs replace earlier ones
    return out


def recon_lines_for_run(conn: sqlite3.Connection, run_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM recon_lines WHERE run_id = :r "
        "ORDER BY CASE WHEN line_no IS NULL THEN 1 ELSE 0 END, line_no, line_id",
        {"r": run_id}).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["amount"] = _amount_from_db(d.pop("amount_paisa"))
        out.append(d)
    return out


def recon_review_items(conn: sqlite3.Connection, bank: str, txn_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Reconciliation review items (RECON_*) for these bank txns, by txn_id."""
    out: dict[str, list[dict[str, Any]]] = {}
    for t in txn_ids:
        rows = conn.execute(
            "SELECT review_id, reason_code, status FROM review_queue "
            "WHERE bank = :b AND txn_id = :t AND reason_code LIKE 'RECON%' ORDER BY review_id",
            {"b": bank, "t": t}).fetchall()
        if rows:
            out[t] = [dict(r) for r in rows]
    return out


def account_day_totals(conn: sqlite3.Connection, bank: str, account_no: str, day: date) -> dict[str, Any]:
    """System side for one account and value date, live (so it moves as finance acts).

    cleared: records CLEARED against a credit on this account with this value date.
    review / not_ours: credits that are waiting in review or were marked not ours.
    """
    p = {"b": bank, "a": account_no, "d": _date_to_db(day)}
    c = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(c.amount_paisa), 0) AS p FROM collections c "
        "JOIN bank_txns bt ON bt.bank = c.matched_bank AND bt.txn_id = c.matched_txn_id "
        "WHERE c.status = 'CLEARED' AND bt.bank = :b AND bt.account_no = :a AND bt.value_date = :d",
        p).fetchone()
    by_status = {r["match_status"]: (r["n"], _amount_from_db(r["p"])) for r in conn.execute(
        "SELECT match_status, COUNT(*) AS n, SUM(amount_paisa) AS p FROM bank_txns "
        "WHERE bank = :b AND account_no = :a AND value_date = :d AND txn_type = 'CREDIT' "
        "GROUP BY match_status", p)}
    zero = (0, Decimal("0.00"))
    return {"cleared_n": c["n"], "cleared_total": _amount_from_db(c["p"]),
            "review_n": by_status.get("REVIEW", zero)[0], "review_total": by_status.get("REVIEW", zero)[1],
            "not_ours_n": by_status.get("IGNORED", zero)[0],
            "not_ours_total": by_status.get("IGNORED", zero)[1]}


def open_recon_count(conn: sqlite3.Connection, run_id: int, bank: str) -> int:
    """Open RECON_* review items for the bank txns named in one run."""
    return conn.execute(
        "SELECT COUNT(*) FROM review_queue rq WHERE rq.bank = :b AND rq.status = 'OPEN' "
        "AND rq.reason_code LIKE 'RECON%' AND rq.txn_id IN "
        "(SELECT txn_ref FROM recon_lines WHERE run_id = :r)", {"b": bank, "r": run_id}).fetchone()[0]
