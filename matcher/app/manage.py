"""Command line. Everything here only READS Oracle.
  python -m app.manage make-env
      create .env with a random secret per bank and empty Oracle settings
  python -m app.manage check-oracle
      connect, confirm the TEST database, REMITTED count/total per account, mode
  python -m app.manage clear-api
      ARP_CASHBOOK.clear's parameters from ALL_ARGUMENTS, and which overload would be used
  python -m app.manage shadow-test
      list every REMITTED receipt and what a bank credit exactly matching it would get
      (would_clear / ambiguous / ...), using the same rules as the webhook. Changes nothing.
"""

import sys
from datetime import date

from . import db
from .config import ConfigError
from .matching import match
from .models import BankTxn, SourceDataError


def make_env() -> int:
    """Create .env with a random secret per bank. Never overwrites an existing file."""
    import secrets

    from .config import BANK_SLUGS, ENV_FILE, secret_env_name

    if ENV_FILE.exists():
        print(f"{ENV_FILE} already exists; not overwritten. Delete it first to regenerate.",
              file=sys.stderr)
        return 1
    lines = ["# Per-bank webhook secrets (HMAC-SHA256). Keep private; never commit."]
    lines += [f"{secret_env_name(code)}={secrets.token_hex(32)}" for code in BANK_SLUGS.values()]
    lines += ["", "# Oracle EBS TEST only - never production. Read-only user:",
              "ORA_USER=", "ORA_PASSWORD=", "ORA_DSN=", "ORA_TEST_DB_NAME=",
              "# Host name of the TEST database server (sys_context SERVER_HOST)",
              "ORA_TEST_SERVER_HOST=",
              "# Optional: Oracle Instant Client folder = thick mode (for DPY-3015). Empty = thin.",
              "ORA_CLIENT_LIB=",
              "EBS_SCHEMA=APPS", "EBS_ORG_ID=82",
              "# BANK:ACCOUNT_NUMBER:REMIT_BANK_ACCT_USE_ID, comma separated. Use ids:",
              "#   ABL 11268, MCB 11272, UBL 11271 and 10063, HBL 11269, MEEZAN 10070, BOK 10059, JS 11273",
              "#   A bank may have several accounts. Numbers compare as digits without leading zeros.",
              "BANK_ACCOUNTS=", "",
              "# Write mode: ALLOW_EBS_WRITE=true AND the clearing credentials below",
              "ALLOW_EBS_WRITE=false", "ORA_CLEAR_USER=", "ORA_CLEAR_PASSWORD=",
              "# Set to the dedicated integration user (e.g. KCCL_BANK_MATCHER, resp 51258) "
              "created by the Oracle team.",
              "# Never a named person's login (1111 is refused).", "EBS_USER_ID=",
              "EBS_RESP_ID=51258", "EBS_RESP_APPL_ID=222", "",
              "# Demo page at /demo (this computer only). Never true on a production server.",
              "DEMO_ENABLED=false"]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Created {ENV_FILE} with a random secret for each of the {len(BANK_SLUGS)} banks.")
    return 0


def _connect():
    """Settings after connecting, or None after printing why not. Never prints a password."""
    try:
        s = db.settings()
        print(f"Connecting to {s.dsn} as {s.user} ({s.driver})...")
        return db.start(s)
    except ConfigError as exc:
        print(f"  REFUSED: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001  (oracledb errors: DPY-/ORA- codes)
        print(f"  Could not connect: {exc}", file=sys.stderr)
    return None


GRANTS_HINT = ("  ORA-00942 usually means a SELECT grant (or synonym) is missing for "
               "AR_CASH_RECEIPTS_ALL or AR_CASH_RECEIPT_HISTORY_ALL.")


def check_oracle() -> int:
    s = _connect()
    if s is None:
        return 1
    try:
        with db.connection() as conn:
            names = db.check_test_database(conn, s)
            print(f"  Connected. Database {names[0]}, container {names[1]}, server {names[2]}: "
                  "the TEST database.")
            print(f"  EBS tables via schema {s.ebs_schema}; org_id {s.org_id}; {db.CURRENCY} only")
            try:
                n, total = db.remitted_summary(conn, s)
                per = [(b, a, u, *db.remitted_summary(conn, s, u)) for (b, a), u in s.accounts.items()]
            except Exception as exc:  # noqa: BLE001
                print(f"  Could not read the EBS receipt tables: {exc}\n{GRANTS_HINT}", file=sys.stderr)
                return 1
        print(f"  REMITTED receipts: {n:,}   total {total:,.2f}")
        print(f"  On the {len(per)} account(s) in BANK_ACCOUNTS:")
        for bank, acct, uid, an, at in per:
            print(f"    {bank:<7}{acct:<22}use id {uid:<8}{an:>7,}{at:>20,.2f}")
        print(f"  Mode: {s.mode}" + (f" (clearing as {s.clear.user}, ARP_CASHBOOK.clear checked)"
                                     if s.clear else f" ({s.shadow_reason})"))
    finally:
        db.stop()
    return 0


def clear_api() -> int:
    """Show ARP_CASHBOOK.clear's real parameters (clearing user if set, else the read user)."""
    s = _connect()
    if s is None:
        return 1
    try:
        with db.connection("clear" if s.clear else "read") as conn:
            args = db.cashbook_clear_arguments(conn, s)
    finally:
        db.stop()
    print(f"\n  {s.ebs_schema}.ARP_CASHBOOK.CLEAR in ALL_ARGUMENTS "
          f"(as {s.clear.user if s.clear else s.user}):")
    for a in args:
        mark = "known" if a["argument_name"] in db.KNOWN_IN else ("default" if a["defaulted"] == "Y" else "")
        print(f"    overload {a['overload'] or '-':<3} {a['position']!s:>3}  {a['argument_name'] or '(return)':<28}"
              f"{a['in_out']:<7}{a['data_type']:<12}{mark}")
    try:
        call = db.clear_call(args)
        print(f"\n  Would call overload {call.overload or '-'} with {', '.join(call.in_args)}; "
              f"outputs {', '.join(call.out_args) or '-'}")
        return 0
    except ConfigError as exc:
        print(f"\n  {exc}", file=sys.stderr)
        return 1


def shadow_test() -> int:
    """Every REMITTED receipt, and what a bank credit exactly like it would get."""
    s = _connect()
    if s is None:
        return 1
    by_use = {u: (b, a) for (b, a), u in s.accounts.items()}
    counts: dict[str, int] = {}
    try:
        with db.connection() as conn:
            try:
                rows = db.remitted_receipts(conn, s)
            except Exception as exc:  # noqa: BLE001
                print(f"  Could not read the EBS receipt tables: {exc}\n{GRANTS_HINT}", file=sys.stderr)
                return 1
            print(f"\n  {len(rows)} REMITTED receipt(s) in org {s.org_id} ({db.CURRENCY}). For each: a bank "
                  "credit on its account with its amount, cheque no and value date = its deposit date.\n")
            print(f"  {'RECEIPT_ID':<12}{'RECEIPT_NO':<16}{'USE_ID':<8}{'BANK':<7}{'AMOUNT':>16}  "
                  f"{'DEPOSIT':<11}{'CHEQUE':<12}{'SFDC':<6}DECISION")
            for row in rows:
                try:
                    r = db.receipt_from_row(row)
                except SourceDataError as exc:
                    decision, why = "source_data_problem", str(exc)
                    counts[decision] = counts.get(decision, 0) + 1
                    print(f"  {db._text(row.get('cash_receipt_id')) or '-':<12}"
                          f"{db._text(row.get('receipt_number')) or '-':<16}{'':<8}{'':<7}{'':>16}  "
                          f"{'':<11}{'':<12}{'':<6}{decision}: {why}")
                    continue
                bank_acct = by_use.get(r.remit_bank_acct_use_id)
                if bank_acct is None:
                    decision, why = "not_configured", "use id not in BANK_ACCOUNTS"
                else:
                    txn = BankTxn(bank=bank_acct[0], txn_id=f"SHADOW-{r.cash_receipt_id}",
                                  account_no=bank_acct[1], account_type=None, amount=r.amount,
                                  txn_type="CREDIT", cheque_no=r.cheque_no, value_date=r.deposit_date)
                    try:
                        v = match(txn, db.receipts_for(conn, s, r.remit_bank_acct_use_id, r.amount),
                                  r.remit_bank_acct_use_id)
                        decision = "would_clear" if v.status == "match" else v.status
                        why = "" if v.status == "match" else v.reason
                        if v.status == "match" and v.receipt.cash_receipt_id != r.cash_receipt_id:
                            decision, why = "WRONG_RECEIPT", f"matched {v.receipt.cash_receipt_id}"
                    except SourceDataError as exc:
                        decision, why = "source_data_problem", str(exc)
                counts[decision] = counts.get(decision, 0) + 1
                print(f"  {r.cash_receipt_id:<12}{r.receipt_number or '-':<16}{r.remit_bank_acct_use_id:<8}"
                      f"{bank_acct[0] if bank_acct else '-':<7}{r.amount:>16,.2f}  "
                      f"{r.deposit_date:%Y-%m-%d} {r.cheque_no or '-':<12}{'yes' if r.sfdc_id else '-':<6}"
                      f"{decision}{': ' + why if why else ''}")
    finally:
        db.stop()
    print("\n  Summary: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    print(f"  Nothing was changed in EBS (read-only; {date.today():%Y-%m-%d}).")
    return 0


def show_receipt(rid: str) -> int:
    """One receipt as read from EBS, and the Postman environment values for it. Read-only."""
    if not rid.isdigit():
        print("usage: python -m app.manage show-receipt <cash_receipt_id>", file=sys.stderr)
        return 2
    s = _connect()
    if s is None:
        return 1
    try:
        with db.connection() as conn:
            row = db.receipt_by_id(conn, s, int(rid))
    finally:
        db.stop()
    if row is None:
        print(f"  Receipt {rid} not found in org {s.org_id} ({db.CURRENCY}).", file=sys.stderr)
        return 1
    for k, v in row.items():
        print(f"  {k:<24}{db._text(v) or '-'}")
    by_use = {u: (b, a) for (b, a), u in s.accounts.items()}
    use_id = row.get("remit_bank_acct_use_id")
    bank_acct = by_use.get(int(use_id)) if use_id is not None else None
    deposit = row.get("deposit_date")
    print(f"\n  Postman environment values for request 'Receipt {rid}':")
    print(f"  r{rid}_account_no  = {bank_acct[1] if bank_acct else '(use id not in BANK_ACCOUNTS)'}")
    print(f"  r{rid}_amount      = {db._text(row.get('amount')) or ''}")
    print(f"  r{rid}_cheque_no   = {db._text(row.get('cheque_no')) or ''}")
    print(f"  r{rid}_value_date  = {deposit:%Y-%m-%d}" if deposit else f"  r{rid}_value_date  =")
    print("  Nothing was changed in EBS (read-only).")
    return 0


COMMANDS = {"make-env": make_env, "check-oracle": check_oracle, "clear-api": clear_api,
            "shadow-test": shadow_test}

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "show-receipt":
        sys.exit(show_receipt(sys.argv[2]))
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print("usage: python -m app.manage " + " | ".join(COMMANDS)
              + " | show-receipt <cash_receipt_id>", file=sys.stderr)
        sys.exit(2)
    sys.exit(COMMANDS[sys.argv[1]]())
