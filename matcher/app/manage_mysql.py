"""Hosted test environment (DB_BACKEND=mysql) commands, run in cPanel's Terminal from the app folder:

    python -m app.manage_mysql make-env       write ../.env (asks for the MySQL login; makes test bank secrets)
    python -m app.manage_mysql setup          create the matcher tables and the TEST marker (only in an empty
                                              database or one holding only the matcher's tables)
    python -m app.manage_mysql seed           add sample receipts (dated today) and print the Postman values
    python -m app.manage_mysql seed --reset   delete all test receipts first, then the same
    python -m app.manage_mysql status         every test receipt with its status, and the last webhooks
    python -m app.manage_mysql check          settings + database check, as the server does at start

Never touches Oracle: these commands refuse to run unless DB_BACKEND=mysql.
"""

import getpass
import os
import secrets
import sys
from datetime import date
from decimal import Decimal

from .config import BANK_SLUGS, ENV_FILE, ConfigError, secret_env_name

TEST_BANK_ACCOUNTS = ("ABL:9000000001:11268,MCB:9000000002:11272,UBL:9000000003:11271,"
                      "HBL:9000000004:11269,JS:9000000005:11273,MEEZAN:9000000006:10070,"
                      "BOK:9000000007:10059")


def _db():
    # Never through app.store: these commands only ever use the MySQL module.
    if os.environ.get("DB_BACKEND", "").strip().lower() != "mysql":
        raise ConfigError(f"DB_BACKEND is not mysql (in the environment or {ENV_FILE}): these commands "
                          "are for the hosted test environment only. First: python -m app.manage_mysql make-env")
    from . import db_mysql
    return db_mysql


def today() -> date:
    """Today in Pakistan (the hosting server may run on another time zone)."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Karachi")).date()
    except Exception:  # noqa: BLE001  (no time zone data: the server's date)
        return date.today()


# ------------------------------------------------------------------ make-env
def make_env() -> None:
    if ENV_FILE.exists():
        raise ConfigError(f"{ENV_FILE} already exists; nothing written. Edit it, or delete it first.")
    print(f"Writing {ENV_FILE} for the hosted TEST environment (MySQL; no Oracle settings).")
    name = input("MySQL database name: ").strip()
    user = input("MySQL user name: ").strip()
    password = getpass.getpass("MySQL password (not shown): ").strip()
    if not (name and user and password):
        raise ConfigError("Database name, user and password are all needed; nothing written.")
    lines = ["# Hosted TEST environment: MySQL only. Never add ORA_* or other Oracle settings here.",
             "DB_BACKEND=mysql", "MYSQL_HOST=localhost", "MYSQL_PORT=3306",
             f"MYSQL_DATABASE={name}", f"MYSQL_USER={user}", f"MYSQL_PASSWORD={password}",
             "# true: a unique match is cleared in the MySQL test tables; false: answers would_clear only",
             "MYSQL_CLEARING=true",
             "# Test collection accounts (made-up numbers): BANK:ACCOUNT_NUMBER:REMIT_BANK_ACCT_USE_ID",
             f"BANK_ACCOUNTS={TEST_BANK_ACCOUNTS}",
             "# Test bank secrets (new, random; never the real ones). Copy them into Postman.",
             *[f"{secret_env_name(b)}={secrets.token_hex(32)}" for b in BANK_SLUGS.values()],
             "# Password of the test page (https://.../collections/test, user name: test)",
             f"TEST_PAGE_PASSWORD={secrets.token_urlsafe(18)}"]
    fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print(f"Written (readable by your user only). Next: python -m app.manage_mysql setup")


# ------------------------------------------------------------------ setup
def setup() -> None:
    db = _db()
    s = db.settings()
    conn = db._open(s)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES")
            tables = {next(iter(r.values())) for r in cur.fetchall()}
            others = sorted(t for t in tables if t not in db.OUR_TABLES + db.OLD_TABLES)
            if others:
                raise ConfigError(f"Database {s.database} holds other tables ({', '.join(others[:5])}"
                                  f"{' ...' if len(others) > 5 else ''}): it is not the matcher's own "
                                  "test database. Nothing created.")
            for old in db.OLD_TABLES:              # the first version's simplified tables
                if old in tables:
                    cur.execute(f"DROP TABLE {old}")
                    print(f"Dropped the old test table {old} (replaced by the EBS-format tables; "
                          "run seed again)")
            for ddl in db.SCHEMA:
                cur.execute(ddl)
            for table, column, ddl in db.UPGRADES:          # tables made by an older version
                cur.execute(f"SHOW COLUMNS FROM {table} LIKE %s", (column,))
                if not cur.fetchall():
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                    print(f"Added column {table}.{column}")
            cur.execute("INSERT INTO matcher_meta (k, v) VALUES (%s, %s) "
                        "ON DUPLICATE KEY UPDATE v = VALUES(v)", db.MARKER)
        conn.commit()
    finally:
        conn.close()
    print(f"Tables ready in {s.database}: {', '.join(db.OUR_TABLES)} (marked TEST).")
    print("Next: python -m app.manage_mysql seed")


# ------------------------------------------------------------------ seed
# Per company account: (offset, amount, cheque no shape or None, final status, what to expect).
# Cheque shapes as EBS holds them in ATTRIBUTE7: 8 digits, or the 2-digit year prefix + 8 digits.
SCENARIOS = (
    (1, "1250000.00", "8", "REMITTED", "cleared (cheque)"),
    (2, "480000.00", None, "REMITTED", "cleared (cash, send no cheque number)"),
    (3, "300000.00", "25+8", "CLEARED", "duplicate (already CLEARED)"),
    (4, "100000.00", None, "REMITTED", "ambiguous (two receipts of this amount)"),
    (5, "100000.00", None, "REMITTED", "ambiguous (two receipts of this amount)"),
)
# ATTRIBUTE6 (drawee bank) as EBS spells it
BANK_NAMES = {"ABL": "ALLIED BANK LIMITED", "MCB": "MCB BANK LIMITED", "UBL": "UNITED BANK LIMITED",
              "HBL": "HABIB BANK LIMITED", "JS": "JS BANK LIMITED", "MEEZAN": "MEEZAN BANK LTD",
              "BOK": "THE BANK OF KHYBER"}


def dealer(i: int, bank: str) -> dict:
    """The made-up dealer of the i-th test account (HZ_PARTIES / HZ_CUST_ACCOUNTS)."""
    return {"party_id": 9100001 + i, "cust_account_id": 9200001 + i, "site_use_id": 9300001 + i,
            "account_number": str(990001 + i), "name": f"TEST TRADERS {bank}"}


def seed_receipts(reset: bool, s=None) -> tuple[date, list[tuple]]:
    """Add the test dealers and receipts (all dated today) as EBS holds them, after deleting the
    old ones when reset. Returns (that day, rows of (bank, account, receipt id, amount, cheque,
    expected decision))."""
    from . import db_mysql as db
    s = s or db.current_settings()
    day, at, user = today(), db.now(), db.SEED_USER_ID
    rows = []
    with db.connection("seed") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM ar_cash_receipts_all")
            n = cur.fetchone()["n"]
            if n and not reset:
                raise ConfigError(f"{n} test receipts already exist. To start again: seed --reset")
            for table in ("ar_distributions_all", "ar_cash_receipt_history_all", "ar_cash_receipts_all",
                          "hz_cust_accounts", "hz_parties"):
                cur.execute(f"DELETE FROM {table}")
            for i, ((bank, acct), use_id) in enumerate(sorted(s.accounts.items())):
                d = dealer(i, bank)
                cur.execute("INSERT INTO hz_parties (party_id, party_number, party_name, party_type, status, "
                            "created_by, creation_date) VALUES (%s, %s, %s, 'ORGANIZATION', 'A', %s, %s)",
                            (d["party_id"], str(d["party_id"]), d["name"], user, at))
                cur.execute("INSERT INTO hz_cust_accounts (cust_account_id, party_id, account_number, "
                            "creation_date, created_by, status, account_name) VALUES (%s, %s, %s, %s, %s, 'A', %s)",
                            (d["cust_account_id"], d["party_id"], d["account_number"], at, user, d["name"]))
                for off, amount_text, shape, status, expect in SCENARIOS:
                    rid = 90000000 + i * 10 + off
                    amount = Decimal(amount_text)
                    cheque = None if shape is None else (f"{10000000 + i * 10 + off}" if shape == "8"
                                                         else f"{day:%y}{10000000 + i * 10 + off}")
                    cur.execute(
                        "INSERT INTO ar_cash_receipts_all (cash_receipt_id, last_updated_by, last_update_date, "
                        "created_by, creation_date, amount, set_of_books_id, currency_code, pay_from_customer, "
                        "status, type, receipt_number, receipt_date, comments, attribute_category, attribute6, "
                        "attribute7, attribute8, customer_site_use_id, deposit_date, receipt_method_id, org_id, "
                        "remit_bank_acct_use_id) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'UNAPP', 'CASH', %s, %s, %s, NULL, %s, %s, "
                        "NULL, %s, %s, %s, %s, %s)",
                        (rid, user, at, user, at, amount, db.SET_OF_BOOKS_ID, db.CURRENCY, d["cust_account_id"],
                         str(2099000 + i * 10 + off), db.midnight(day), f"{d['name']} - {d['account_number']}",
                         BANK_NAMES.get(bank) if cheque else None, cheque, d["site_use_id"], db.midnight(day),
                         db.RECEIPT_METHOD_ID, db.ORG_ID, use_id))
                    remitted = {"cash_receipt_history_id": db.add_history(
                                    cur, rid, "REMITTED", day, amount, db.REMITTANCE_CCID, user, at, None),
                                "pay_from_customer": d["cust_account_id"], "customer_site_use_id": d["site_use_id"],
                                "account_code_combination_id": db.REMITTANCE_CCID}
                    db.add_distribution(cur, remitted["cash_receipt_history_id"], "REMITTANCE",
                                        db.REMITTANCE_CCID, amount, None, d["cust_account_id"],
                                        d["site_use_id"], user, at)
                    if status == "CLEARED":
                        db.close_history(cur, remitted["cash_receipt_history_id"], user, at)
                        db.add_cleared(cur, rid, remitted, day, amount, user, at)
                    rows.append((bank, acct, rid, amount_text, cheque or "", expect))
        conn.commit()
    return day, rows


def seed(reset: bool) -> None:
    db = _db()
    s = db.start()
    day, rows = seed_receipts(reset, s)
    print(f"{len(rows)} test receipts added, all dated {day} (deposit date = receipt date).\n")
    print("Postman: set these in the environment, then send that bank's credit request.")
    print(f"value_date = {day} for every row (the bank's value date must be within 3 working days).\n")
    print(f"{'bank':7} {'account_no':12} {'receipt':8} {'amount':>12}  {'cheque_no':10} expect")
    for bank, acct, rid, amount, cheque, expect in rows:
        print(f"{bank:7} {acct:12} {rid:<8} {amount:>12}  {cheque:10} {expect}")


# ------------------------------------------------------------------ status / check
def status() -> None:
    db = _db()
    db.start()
    with db.connection() as conn:
        receipts = db.all_receipts(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT received_at, bank, txn_id, http_status, decision, cash_receipt_id "
                        "FROM webhook_log ORDER BY id DESC LIMIT 15")
            hooks = list(cur.fetchall())
    print(f"{len(receipts)} test receipts:")
    for r in receipts:
        print(f"  {r['cash_receipt_id']}  {r['receipt_number'] or '-':10} use id {r['remit_bank_acct_use_id']:<6} "
              f"{r['amount']:>12}  cheque {r['cheque_no'] or '-':10} {r['deposit_date']:%Y-%m-%d}  {r['status']}  "
              f"{r['customer_account'] or ''} {r['customer_name'] or ''}")
    print(f"\nLast {len(hooks)} webhooks (newest first):")
    for h in hooks:
        print(f"  {h['received_at']}  {h['bank']:6} {h['txn_id'] or '-':24} {h['http_status']}  "
              f"{h['decision'] or '-':20} {h['cash_receipt_id'] or ''}")


def check() -> None:
    db = _db()
    s = db.start()
    print(f"OK: MySQL TEST database {s.database} on {s.host} as {s.user}; {s.mode} mode; "
          f"{len(s.accounts)} bank account(s) in BANK_ACCOUNTS")


def main(argv: list[str]) -> int:
    commands = {"make-env": make_env, "setup": setup, "status": status, "check": check}
    cmd = argv[0] if argv else ""
    try:
        if cmd == "seed":
            seed(reset="--reset" in argv[1:])
        elif cmd in commands:
            commands[cmd]()
        else:
            print(__doc__)
            return 2
    except ConfigError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
