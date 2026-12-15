"""Command line (all read-only on Oracle):
  python -m app.manage make-env
      create .env with a random secret per bank and empty Oracle settings
  python -m app.manage check-oracle
      connect to Oracle EBS TEST, confirm it is the TEST database, show the count and
      total of REMITTED receipts and the mode (shadow / write)
  python -m app.manage clear-program
      show the "Automatic Clearing for Receipts" program's short name and parameters,
      to fill in EBS_CLEAR_PROGRAM and EBS_CLEAR_ARGS
"""

import sys

from . import db
from .config import ConfigError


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
    lines += ["", "# Oracle EBS TEST only - never production.",
              "ORA_USER=", "ORA_PASSWORD=", "ORA_DSN=", "ORA_TEST_DB_NAME=",
              "EBS_SCHEMA=APPS", "EBS_ORG_ID=82",
              "# Company accounts: BANK:ACCOUNT_NUMBER:REMIT_BANK_ACCT_USE_ID, comma separated",
              "BANK_ACCOUNTS=",
              "# true = submit Automatic Clearing for Receipts in EBS TEST; false = shadow mode",
              "ALLOW_EBS_WRITE=false",
              "EBS_CLEAR_APP=AR", "EBS_CLEAR_PROGRAM=", "EBS_CLEAR_ARGS=",
              "EBS_USER_ID=", "EBS_RESP_ID=", "EBS_RESP_APPL_ID=", "EBS_CLEAR_WAIT_SECONDS=300"]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Created {ENV_FILE} with a random secret for each of the {len(BANK_SLUGS)} banks.")
    return 0


def _connect():
    """(settings, connection), or None after printing why not. Never prints the password."""
    try:
        s = db.settings()
        print(f"Connecting to {s.dsn} as {s.user} (thin mode, no Oracle client)...")
        pool_settings = db.start(s)
        return pool_settings
    except ConfigError as exc:
        print(f"  REFUSED: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001  (oracledb errors: DPY-/ORA- codes)
        print(f"  Could not connect: {exc}", file=sys.stderr)
    return None


def check_oracle() -> int:
    s = _connect()
    if s is None:
        return 1
    try:
        with db.connection() as conn:
            names = db.check_test_database(conn, s)
            print(f"  Connected. Database {names[0]}, container {names[1]}: the TEST database.")
            print(f"  EBS tables via schema {s.ebs_schema}; org_id {s.org_id}; {db.CURRENCY} only")
            try:
                n, total = db.remitted_summary(conn, s)
                per_account = [(bank, acct, uid, *db.remitted_summary(conn, s, uid))
                               for (bank, acct), uid in s.accounts.items()]
            except Exception as exc:  # noqa: BLE001
                print(f"  Could not read the EBS receipt tables: {exc}", file=sys.stderr)
                print("  ORA-00942 usually means a SELECT grant (or synonym) is missing for: "
                      "AR_CASH_RECEIPTS_ALL, AR_CASH_RECEIPT_HISTORY_ALL, "
                      "CE_BANK_ACCT_USES_ALL, CE_BANK_ACCOUNTS.", file=sys.stderr)
                return 1
        print(f"  REMITTED receipts: {n:,}   total {total:,.2f}")
        print(f"  On the {len(per_account)} account(s) in BANK_ACCOUNTS:")
        for bank, acct, uid, an, atotal in per_account:
            print(f"    {bank:<7}{acct:<22}use id {uid:<8}{an:>7,}{atotal:>20,.2f}")
        if s.allow_write:
            p = s.clear
            print(f"  Mode: WRITE. A unique match submits {p.app}.{p.program} with "
                  f"{len(p.args)} argument(s), waits up to {p.wait_seconds}s.")
        else:
            print("  Mode: SHADOW. A unique match is answered would_clear; EBS is not changed.")
    finally:
        db.stop()
    return 0


def clear_program() -> int:
    s = _connect()
    if s is None:
        return 1
    try:
        with db.connection() as conn:
            try:
                programs = db.clear_program_info(conn, s)
            except Exception as exc:  # noqa: BLE001
                print(f"  Could not read the concurrent program tables: {exc}", file=sys.stderr)
                print("  Needs SELECT on FND_CONCURRENT_PROGRAMS_VL, FND_APPLICATION and "
                      "FND_DESCR_FLEX_COL_USAGE_VL.", file=sys.stderr)
                return 1
    finally:
        db.stop()
    if not programs:
        print(f"  No program named {db.PROGRAM_NAME!r}.")
        return 1
    for p in programs:
        print(f"\n  {db.PROGRAM_NAME}: EBS_CLEAR_APP={p['application_short_name']} "
              f"EBS_CLEAR_PROGRAM={p['concurrent_program_name']} (enabled {p['enabled_flag']})")
        for i, a in enumerate(p["parameters"], start=1):
            print(f"    argument{i:<3} {a['end_user_column_name']:<35} required {a['required_flag']}"
                  f"  default {a['default_value'] or '-'}  enabled {a['enabled_flag']}")
    print("\n  Write EBS_CLEAR_ARGS as argument1|argument2|... using the placeholders "
          + ", ".join("{" + x + "}" for x in db.ARG_PLACEHOLDERS) + " (dates as YYYY/MM/DD 00:00:00).")
    return 0


COMMANDS = {"make-env": make_env, "check-oracle": check_oracle, "clear-program": clear_program}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print("usage: python -m app.manage " + " | ".join(COMMANDS), file=sys.stderr)
        sys.exit(2)
    sys.exit(COMMANDS[sys.argv[1]]())
