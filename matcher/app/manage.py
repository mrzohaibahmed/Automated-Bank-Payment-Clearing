"""Command line:
  python -m app.manage reset-db
  python -m app.manage check
  python -m app.manage make-env
  python -m app.manage create-user USERNAME --role VIEWER|APPROVER --name "Full Name" [--temporary]
  python -m app.manage set-password USERNAME [--temporary]
      --temporary: generate a temporary password (printed once); the user must
      choose their own password at their next login
  python -m app.manage reconcile --date 2026-12-11 [--dir FOLDER] [--file F.csv ...]
      import that day's bank statements (default folder: statements/<date>) and
      print the per-account reconciliation
  python -m app.manage check-oracle
      connect to the Oracle EBS TEST database (settings in .env) and show the
      count and total of REMITTED receipts, and the mode (shadow / write)
  python -m app.manage create-oracle-schema
      create our own tables (db/oracle_schema.sql) in the Oracle test user's schema
  python -m app.manage list-remitted [--account NUMBER] [--limit N]
      the newest REMITTED receipts in EBS, with count and total
  python -m app.manage show-receipt CASH_RECEIPT_ID_OR_RECEIPT_NUMBER
      one receipt: its fields, EBS status history and the matcher's decisions on it
  python -m app.manage shadow-report [--days N]
      the matcher's decisions (WOULD_CLEAR / CLEARED / REVIEW) recorded in Oracle
"""

import sys
from decimal import Decimal

from . import db


def reset_db() -> int:
    try:
        stats = db.reset_database()
    except db.SeedCheckError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Database rebuilt: {db.db_path()}")
    print(f"Seed self-check passed: {stats['remitted_count']} REMITTED, "
          f"total {stats['remitted_total']:,}, {stats['reversed_count']} REVERSED, "
          f"{stats['cleared_count']} CLEARED")
    if stats.get("users_kept"):
        print(f"Kept {stats['users_kept']} login account(s); everyone must log in again.")
    return 0


def check() -> int:
    conn = db.connect()
    try:
        r = db.report(conn)
    finally:
        conn.close()
    print("1. Records by status (expect CLEARED 1, REMITTED 50, REVERSED 1)")
    for row in r["by_status"]:
        print(f"   {row['status']:<9} {row['n']:>3}")
    print("2. REMITTED by bank and account type (expect 12 rows)")
    for row in r["by_account"]:
        print(f"   {row['remit_bank']:<7} {row['account_type']:<4} {row['n']:>3} {row['total']:>16,}")
    print("3. REMITTED by payment mode")
    for row in r["by_mode"]:
        print(f"   {row['payment_mode']:<7} {row['n']:>3}  no bank_ref: {row['no_bank_ref']}")
    print("4. Ambiguous groups (same account + amount + receipt date)")
    for row in r["ambiguous"]:
        print(f"   {row['remit_bank']:<7} {row['remit_account']} {row['amount']:>14,} "
              f"{row['receipt_date']}  {', '.join(row['col_nos'])}")
    print("5. Other tables")
    for row in r["tables"]:
        print(f"   {row['table']:<13} {row['n']:>3}")
    return 0


def make_env() -> int:
    """Create .env with a random secret per bank. Never overwrites an existing file."""
    import secrets

    from .config import BANK_SLUGS, ENV_FILE, secret_env_name

    if ENV_FILE.exists():
        print(f"{ENV_FILE} already exists; not overwritten. Delete it first to regenerate.",
              file=sys.stderr)
        return 1
    lines = ["# Per-bank webhook secrets (HMAC-SHA256). Keep private; never commit.",
             "# Each bank must be given its own secret through a secure channel."]
    lines += [f"{secret_env_name(code)}={secrets.token_hex(32)}" for code in BANK_SLUGS.values()]
    lines += ["", "# dev = development laptop: switches on the Test Bank page and Reset demo data.",
              "# On any production or shared server, delete this line (unset = production).",
              "APP_ENV=dev", "",
              "# Database: sqlite (demo, default) or oracle (EBS TEST database, shadow mode).",
              "DB_BACKEND=sqlite", "",
              "# Oracle EBS TEST only - never production. See README, 'Oracle backend'.",
              "ORA_USER=", "ORA_PASSWORD=", "ORA_DSN=", "ORA_TEST_DB_NAME=",
              "# true = clear in EBS TEST (refused until the clearing API is wired in)",
              "ALLOW_EBS_WRITE=false", "EBS_SCHEMA=APPS", "EBS_ORG_ID=82", "COMPANY_ACCOUNTS="]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Created {ENV_FILE} with a random secret for each of the {len(BANK_SLUGS)} banks.")
    return 0


def create_user(argv: list[str]) -> int:
    """Create a login. The password is typed twice (hidden), or read from stdin if piped."""
    import argparse
    import getpass
    import re
    import sqlite3

    from . import auth

    p = argparse.ArgumentParser(prog="python -m app.manage create-user")
    p.add_argument("username", help="lowercase letters, digits, . _ - (max 40)")
    p.add_argument("--role", required=True, choices=auth.ROLES)
    p.add_argument("--name", required=True, help="full name shown on the page")
    p.add_argument("--temporary", action="store_true",
                   help="generate a temporary password; it must be changed at first login")
    a = p.parse_args(argv)
    username = a.username.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9._-]{0,39}", username):
        print("Username must start with a letter and use only a-z 0-9 . _ - (max 40).", file=sys.stderr)
        return 2
    if a.temporary:
        pw = auth.temporary_password()
    elif sys.stdin.isatty():
        pw = getpass.getpass(f"Password for {username} (min {auth.MIN_PASSWORD_LENGTH} chars): ")
        if getpass.getpass("Repeat password: ") != pw:
            print("Passwords don't match.", file=sys.stderr)
            return 2
    else:
        pw = sys.stdin.readline().rstrip("\r\n")
    try:
        hashed = auth.hash_password(pw)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    conn = db.connect()
    try:
        with db.transaction(conn):
            db.create_user(conn, username=username, full_name=a.name.strip(), password_hash=hashed,
                           role=a.role, created_at=db.now_utc(), must_change_password=a.temporary)
            db.add_audit(conn, actor="manage", action="SEED", decision="NONE",
                         reason=f"User {username} created with role {a.role}"
                                + (" (temporary password)" if a.temporary else ""))
    except sqlite3.IntegrityError:
        print(f"User {username} already exists.", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"Created {a.role} {username} ({a.name.strip()}).")
    if a.temporary:
        print(f"Temporary password: {pw}")
        print("It is shown only now. The user must choose their own password at first login.")
    return 0


def _read_new_password(username: str) -> str | None:
    """Typed twice (hidden) at a keyboard, or one line from stdin if piped. None = mismatch."""
    import getpass

    from . import auth
    if sys.stdin.isatty():
        pw = getpass.getpass(f"New password for {username} (min {auth.MIN_PASSWORD_LENGTH} chars): ")
        if getpass.getpass("Repeat password: ") != pw:
            return None
        return pw
    return sys.stdin.readline().rstrip("\r\n")


def set_password(argv: list[str]) -> int:
    """Change a user's password and log them out everywhere."""
    import argparse

    from . import auth

    p = argparse.ArgumentParser(prog="python -m app.manage set-password")
    p.add_argument("username")
    p.add_argument("--temporary", action="store_true",
                   help="generate a temporary password; it must be changed at next login")
    a = p.parse_args(argv)
    username = a.username.strip().lower()
    conn = db.connect()
    try:
        if db.get_user(conn, username) is None:
            print(f"No user {username}.", file=sys.stderr)
            return 1
    finally:
        conn.close()
    pw = auth.temporary_password() if a.temporary else _read_new_password(username)
    if pw is None:
        print("Passwords don't match. Nothing was changed.", file=sys.stderr)
        return 2
    try:
        hashed = auth.hash_password(pw)
    except ValueError as exc:
        print(f"{exc}. Nothing was changed.", file=sys.stderr)
        return 2
    conn = db.connect()
    try:
        with db.transaction(conn):
            if db.set_password_hash(conn, username, hashed, must_change_password=a.temporary) != 1:
                print(f"No user {username}.", file=sys.stderr)
                return 1
            ended = db.delete_sessions_for_user(conn, username)
            db.add_audit(conn, actor="manage", action="PASSWORD_CHANGED", decision="NONE",
                         reason=f"Password changed for user {username}"
                                + (" (temporary; must change at next login)" if a.temporary else "")
                                + f"; {ended} session(s) ended")
    finally:
        conn.close()
    if a.temporary:
        print(f"Temporary password for {username}: {pw}")
        print("It is shown only now. They must choose their own password at next login.")
    else:
        print(f"Password changed for {username}. They must log in again with the new password.")
    return 0


def reconcile(argv: list[str]) -> int:
    """Import the day's statement CSVs and print the per-account summary."""
    import argparse
    from datetime import date
    from pathlib import Path

    from . import recon
    from .config import STATEMENTS_DIR

    p = argparse.ArgumentParser(prog="python -m app.manage reconcile")
    p.add_argument("--date", required=True, type=date.fromisoformat)
    p.add_argument("--dir", type=Path, default=None, help="folder of CSVs (default statements/<date>)")
    p.add_argument("--file", type=Path, action="append", default=[], help="a CSV (repeatable)")
    a = p.parse_args(argv)
    files = list(a.file)
    if not files:
        folder = a.dir or STATEMENTS_DIR / a.date.isoformat()
        files = sorted(folder.glob("*.csv")) if folder.is_dir() else []
        if not files:
            print(f"No statement CSVs in {folder}. Generate test ones with: "
                  f"python -m app.fakebank statement --date {a.date}", file=sys.stderr)
            return 1
    failed = 0
    for f in files:
        try:
            r = recon.import_file(f.read_bytes(), f.name, "manage")
        except recon.StatementError as exc:
            print(f"{f.name}: {exc}", file=sys.stderr)
            failed += 1
            continue
        if r.statement_date != a.date:
            print(f"{f.name}: note, statement date is {r.statement_date}, not {a.date}")
        diffs = ", ".join(f"{k.removeprefix('RECON_')} {v}" for k, v in r.differences.items() if v)
        print(f"{f.name}: {r.lines} lines, {r.matched} matched, {r.differences_n} differences"
              + (f" ({diffs})" if diffs else "") + f"; {r.new_review_items} new HIGH review items")

    conn = db.connect()
    try:
        rows = recon.day_summary(conn, a.date)
    finally:
        conn.close()
    print(f"\nReconciliation for value date {a.date}")
    head = f"  {'Bank':<7}{'Account':<12}{'Type':<5}{'Statement credits':>19}{'System cleared':>17}{'Difference':>14}  Open"
    print(head)
    print("  " + "-" * (len(head) - 2))
    for r in rows:
        if not r["run"]:
            if r["cleared_total"]:
                print(f"  {r['bank']:<7}{r['account_no']:<12}{r['account_type']:<5}{'(no statement)':>19}"
                      f"{r['cleared_total']:>17,.2f}{'missing':>14}")
            continue
        gap = "Equal" if r["equal"] else f"{r['gap']:,.2f}"
        print(f"  {r['bank']:<7}{r['account_no']:<12}{r['account_type']:<5}{r['statement_total']:>19,.2f}"
              f"{r['cleared_total']:>17,.2f}{gap:>14}  {r['open_n']}")
    return 1 if failed else 0


# ================================================================ Oracle (EBS TEST)
def _oracle_connect():
    """(module, connection), or None after printing why not. Never prints the password."""
    from . import db_oracle
    from .config import ConfigError
    try:
        s = db_oracle.settings()
        print(f"Connecting to {s.dsn} as {s.user} (thin mode, no Oracle client)...")
        return db_oracle, db_oracle.connect(s)
    except ConfigError as exc:
        print(f"  REFUSED: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001  (oracledb errors: DPY-/ORA- codes)
        print(f"  Could not connect: {exc}", file=sys.stderr)
    return None


def _mode_line(ora) -> str:
    return ("Mode: WRITE (ALLOW_EBS_WRITE=true): unique matches are cleared in EBS TEST."
            if not ora.shadow_mode() else
            "Mode: SHADOW: unique matches are recorded as WOULD_CLEAR; EBS is not changed.")


def check_oracle() -> int:
    """Test the connection to EBS TEST and show the REMITTED count and total."""
    from .config import ConfigError
    from .models import SourceDataError

    got = _oracle_connect()
    if got is None:
        return 1
    ora, conn = got
    ok = True
    try:
        s = ora.settings()
        db_name, con_name = ora.database_names(conn)
        print(f"  Connected. Database {db_name}, container {con_name}: matches ORA_TEST_DB_NAME.")
        print(f"  EBS tables via schema {s.ebs_schema}; operating unit org_id {s.org_id}; {ora.CURRENCY} only")
        try:
            n, total = ora.remitted_summary(conn)
            per_account = ora.remitted_by_account(conn)
        except (SourceDataError, ConfigError) as exc:
            print(f"  {exc}", file=sys.stderr)
            return 1
        except Exception as exc:  # noqa: BLE001
            print(f"  Could not read the EBS receipt tables: {exc}", file=sys.stderr)
            print("  ORA-00942 usually means a SELECT grant (or synonym) is missing for: "
                  "AR_CASH_RECEIPTS_ALL, AR_CASH_RECEIPT_HISTORY_ALL, AR_PAYMENT_SCHEDULES_ALL, "
                  "CE_BANK_ACCT_USES_ALL, CE_BANK_ACCOUNTS.", file=sys.stderr)
            return 1
        print(f"\n  REMITTED receipts: {n:,}   total {total:,.2f}")
        ours = sum(r["n"] for r in per_account)
        print(f"  On the {len(per_account)} accounts in COMPANY_ACCOUNTS: {ours:,}   total "
              f"{sum((r['total'] for r in per_account), Decimal('0.00')):,.2f}")
        for r in per_account:
            print(f"    {r['bank']:<7}{r['account_no']:<20}{r['account_type']:<5}{r['n']:>7,}"
                  f"{r['total']:>20,.2f}")
        missing = ora.missing_tables(conn)
        if missing:
            ok = False
            print(f"\n  Our tables missing: {', '.join(missing)}. "
                  "Run: python -m app.manage create-oracle-schema")
        else:
            print(f"\n  Our tables present: {', '.join(ora.OUR_TABLES)}")
        print(f"  {_mode_line(ora)}")
    finally:
        conn.close()
    return 0 if ok else 1


def _print_receipt_row(r: dict) -> None:
    print(f"  {r['cash_receipt_id']!s:<12}{r['receipt_number'] or '-':<18}{r['sfdc_id'] or '-':<20}"
          f"{r['amount']:>16,.2f}  {r['receipt_date']:%Y-%m-%d}  {r['payment_mode']:<7}"
          f"{r['cheque_no'] or '-':<14}{r['bank_account_num'] or '-':<20}{r['bank_account_type'] or '-'}")


def list_remitted(argv: list[str]) -> int:
    """python -m app.manage list-remitted [--account NUMBER] [--limit N]"""
    opts = {"--account": None, "--limit": "50"}
    it = iter(argv)
    for a in it:
        if a not in opts:
            print("usage: python -m app.manage list-remitted [--account NUMBER] [--limit N]", file=sys.stderr)
            return 2
        opts[a] = next(it, None)
    if not (opts["--limit"] or "").isdigit() or not 0 < int(opts["--limit"]) <= 5000:
        print("--limit must be 1..5000", file=sys.stderr)
        return 2
    got = _oracle_connect()
    if got is None:
        return 1
    ora, conn = got
    try:
        rows, n, total = ora.list_remitted(conn, limit=int(opts["--limit"]), account=opts["--account"])
    finally:
        conn.close()
    where = f" on account {opts['--account']}" if opts["--account"] else ""
    print(f"REMITTED receipts{where}: {n:,}   total {total:,.2f}   (newest {len(rows)} shown)")
    print(f"  {'RECEIPT_ID':<12}{'RECEIPT_NO':<18}{'SFDC_ID':<20}{'AMOUNT':>16}  {'DATE':<10}  "
          f"{'MODE':<7}{'CHEQUE_NO':<14}{'BANK_ACCOUNT':<20}TYPE")
    for r in rows:
        _print_receipt_row(r)
    return 0


def show_receipt(argv: list[str]) -> int:
    """python -m app.manage show-receipt <cash_receipt_id or receipt number>"""
    if len(argv) != 1 or not argv[0].strip():
        print("usage: python -m app.manage show-receipt <cash_receipt_id or receipt number>",
              file=sys.stderr)
        return 2
    key = argv[0].strip()
    got = _oracle_connect()
    if got is None:
        return 1
    ora, conn = got
    try:
        rows = ora.find_receipts(conn, key)
        if not rows:
            print(f"No receipt with id or number {key!r} in the operating unit.")
            return 1
        if len(rows) > 1:
            print(f"{len(rows)} receipts match {key!r}; use the cash_receipt_id to pick one:")
        for r in rows:
            rid = int(r["cash_receipt_id"])
            print(f"\nReceipt {rid}  number {r['receipt_number']}  status {r['status']}")
            for label, value in (
                    ("Salesforce ID", r["sfdc_id"]), ("Amount", f"{r['amount']:,.2f} {r['currency_code']}"),
                    ("Receipt date", f"{r['receipt_date']:%Y-%m-%d}"),
                    ("Maturity (PMT due)", f"{r['maturity_date']:%Y-%m-%d}" if r["maturity_date"] else None),
                    ("Mode (worked out)", r["payment_mode"]), ("Cheque no (ATTR7)", r["cheque_no"]),
                    ("Customer bank (ATTR6)", r["customer_bank"]),
                    ("Mode of receipt (ATTR8)", r["mode_of_receipt"]),
                    ("Bank account", f"{r['bank_account_num']} ({r['bank_account_type']})"),
                    ("Comments", r["comments"])):
                print(f"  {label:<24}{value if value is not None else '-'}")
            print("  Status history:")
            for h in ora.receipt_history(conn, rid):
                flag = "  <- current" if h["current_record_flag"] == "Y" else ""
                print(f"    {h['status']:<16}{h['trx_date'] or h['gl_date']:%Y-%m-%d}{flag}")
            if not ora.missing_tables(conn):
                ours = ora.our_rows_for_receipt(conn, rid)
                print(f"  Matcher decisions: {len(ours['decisions'])}")
                for d in ours["decisions"]:
                    ba = (f"  EBS {d['ebs_status_before']} -> {d['ebs_status_after']}"
                          if d["ebs_status_before"] else "")
                    print(f"    {d['decided_at']:%Y-%m-%d %H:%M}  {d['bank']} {d['txn_id']}  "
                          f"{d['mode_name']} {d['outcome']} {d['reason_code']}{ba}")
    finally:
        conn.close()
    return 0


def create_oracle_schema() -> int:
    from .config import ConfigError
    got = _oracle_connect()
    if got is None:
        return 1
    ora, conn = got
    try:
        done = ora.create_schema(conn)
    except ConfigError as exc:
        print(f"  {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"  Failed: {exc}", file=sys.stderr)
        print("  Oracle commits each CREATE on its own: tables made before the error remain. "
              "Drop them (or fix the cause) and run again.", file=sys.stderr)
        return 1
    finally:
        conn.close()
    for d in done:
        print(f"  {d}")
    print(f"Created our tables: {', '.join(ora.OUR_TABLES)}")
    return 0


def shadow_report(argv: list[str]) -> int:
    """python -m app.manage shadow-report [--days N]: the matcher's decisions (either mode)."""
    from datetime import datetime, timedelta, timezone

    days = 1
    if argv[:1] == ["--days"] and len(argv) == 2 and argv[1].isdigit() and int(argv[1]) > 0:
        days = int(argv[1])
    elif argv:
        print("usage: python -m app.manage shadow-report [--days N]", file=sys.stderr)
        return 2
    got = _oracle_connect()
    if got is None:
        return 1
    ora, conn = got
    try:
        rows = ora.recent_decisions(conn, datetime.now(timezone.utc) - timedelta(days=days))
    finally:
        conn.close()
    counts = {k: sum(r["outcome"] == k for r in rows) for k in ("WOULD_CLEAR", "CLEARED", "REVIEW")}
    print(f"Decisions in the last {days} day(s): {len(rows)}  ("
          + ", ".join(f"{k} {v}" for k, v in counts.items()) + ")")
    for r in rows:
        ba = f"  {r['ebs_status_before']}->{r['ebs_status_after']}" if r["ebs_status_before"] else ""
        print(f"  {r['decided_at']:%Y-%m-%d %H:%M}  {r['bank']:<7}{r['txn_id']:<24}{r['mode_name']:<7}"
              f"{r['outcome']:<12}{r['amount']:>16,.2f}  {r['cash_receipt_id'] or '-'!s:<12} "
              f"{r['reason_code']}{ba}")
    return 0

COMMANDS = {"reset-db": reset_db, "check": check, "make-env": make_env,
            "check-oracle": check_oracle, "create-oracle-schema": create_oracle_schema}
USAGE = ("usage: python -m app.manage reset-db | check | make-env | "
         "create-user USERNAME --role VIEWER|APPROVER --name \"Full Name\" | "
         "set-password USERNAME | reconcile --date YYYY-MM-DD [--dir FOLDER] [--file F.csv] | "
         "check-oracle | create-oracle-schema | list-remitted [--account N] [--limit N] | "
         "show-receipt ID_OR_NUMBER | shadow-report [--days N]")

if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "create-user":
        sys.exit(create_user(sys.argv[2:]))
    if len(sys.argv) >= 2 and sys.argv[1] == "set-password":
        sys.exit(set_password(sys.argv[2:]))
    if len(sys.argv) >= 2 and sys.argv[1] == "reconcile":
        sys.exit(reconcile(sys.argv[2:]))
    if len(sys.argv) >= 2 and sys.argv[1] == "shadow-report":
        sys.exit(shadow_report(sys.argv[2:]))
    if len(sys.argv) >= 2 and sys.argv[1] == "list-remitted":
        sys.exit(list_remitted(sys.argv[2:]))
    if len(sys.argv) >= 2 and sys.argv[1] == "show-receipt":
        sys.exit(show_receipt(sys.argv[2:]))
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    sys.exit(COMMANDS[sys.argv[1]]())
