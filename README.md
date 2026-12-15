# Automatic Payment Clearing — Prototype

Automates moving Oracle EBS collection records from **REMITTED** to **CLEARED** using bank
credit notifications. A record is cleared only when **exactly one** REMITTED record matches;
everything else goes to a review queue with a reason. See [PLAN.md](PLAN.md) for the design,
the matching rules and the decisions taken so far.

The prototype runs on plain Python with a single SQLite file (`db/dev.sqlite`). It needs no
Docker and no Oracle. An optional Oracle backend reads the EBS TEST database in shadow mode
(see the end of this file).

## What's here

```
db/schema.sql            Tables: COLLECTIONS, BANK_TXNS, REVIEW_QUEUE, AUDIT_LOG
db/oracle_schema.sql     Our own tables on Oracle (BANK_TXNS, DECISIONS, REVIEW_QUEUE, AUDIT_LOG)
db/seed.sql              50 REMITTED records + 2 decoys; tricky cases labelled [T1]..[T12]
db/dev.sqlite            The database (created by reset-db; not in version control)
matcher/app/db.py        SQLite database access (standard SQL, named :binds)
matcher/app/db_oracle.py Oracle EBS TEST access, shadow or write mode (DB_BACKEND=oracle)
matcher/app/store.py     Picks db.py or db_oracle.py from DB_BACKEND
matcher/app/matching.py  The matching engine: pure Python, no database
matcher/app/clearing.py  Processes one bank txn in ONE database transaction
matcher/app/money.py     Decimal <-> integer paisa; refuses floats
matcher/app/workdays.py  Working days and holidays for the value-date window
matcher/app/manage.py    reset-db, check and make-env commands
matcher/app/main.py      FastAPI service (GET /health, POST /webhooks/{bank})
matcher/app/webhooks.py  The webhook endpoint: checks, then save + match
matcher/app/security.py  HMAC-SHA256 signature and timestamp checks
matcher/app/adapters.py  One adapter per bank: its JSON -> our BankTxn
matcher/app/fakebank.py  Fake bank simulator (sends signed test notifications)
matcher/app/postman.py   Writes the Postman collection (postman/)
matcher/app/web.py       Finance pages (login, dashboard, queue, cleared, audit,
                         reconciliation, and the Test Bank page in dev only)
matcher/app/auth.py      Password hashing, sessions, CSRF, login lockout
matcher/app/review.py    The finance actions: clear / reject / reversal handled /
                         record reversed in Oracle / close difference
matcher/app/recon.py     Daily bank statement reconciliation (CSV import + compare)
matcher/app/templates/   HTML pages (Jinja2); matcher/app/static/ holds the CSS
matcher/tests/           pytest suite
.env                     Per-bank webhook secrets and Oracle settings (never commit)
postman/                 Postman collection + environment (no secrets)
```

## Set up (once)

You need Python 3.12 (`py -3.12 --version`). In PowerShell, from this folder:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r matcher\requirements-dev.txt
```

If PowerShell refuses to run `Activate.ps1`, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then try again.

## Create the bank secrets (once)

```powershell
cd matcher
python -m app.manage make-env
```

This writes `.env` in the project folder with a random 64-character secret for each bank.
It never overwrites an existing `.env`. The secrets live only in that file, never in the
code. `.env.example` shows the layout without any secrets.

## Create or reset the database

```powershell
python -m app.manage reset-db
```

This deletes `db\dev.sqlite`, rebuilds it from `schema.sql` and `seed.sql`, and runs the seed
self-check. If the data isn't exactly as intended, the command fails and deletes the file.
Expected output:

```
Seed self-check passed: 50 REMITTED, total 48,764,084.07, 1 REVERSED, 1 CLEARED
```

## Check the data

```powershell
python -m app.manage check
```

You should see 50 REMITTED, 1 REVERSED and 1 CLEARED; 12 bank/account-type rows; 30 cheque
and 20 cash records; and 5 ambiguous groups (COL-10005/06, 10016/17, 10025/26, 10037/38 and
10046/47).

To browse the tables, open `db\dev.sqlite` in a GUI such as DB Browser for SQLite.
Amounts are stored as integer **paisa**, so `75000000` means 750,000.00 PKR.

## Run the tests

```powershell
python -m pytest -v
```

Each test builds its own temporary database, so the tests never touch `db\dev.sqlite`.

## Start and stop with a double-click

- **start.bat** starts the server in its own window ("Payment Clearing server") and opens
  http://127.0.0.1:8000 in your browser. On the first run it also creates `.env` and the
  database if they are missing, and reminds you to create a login if there is none.
  If the server is already running, it just opens the browser.
- **stop.bat** stops the server. It only stops the Python process running this app on
  port 8000; any other program using that port is left alone.

The server only listens on this computer (127.0.0.1), not on the office network.

## Start the matcher

```powershell
uvicorn app.main:app --port 8000
```

Then open http://localhost:8000/health in a browser. Expected result:

```json
{"status":"ok","database":"ok","remitted_count":50,"remitted_total":"48764084.07"}
```

Press Ctrl+C to stop the matcher.

## Receive bank notifications

Each bank posts to `POST /webhooks/{bank}`, where `{bank}` is `abl`, `ubl`, `hbl`, `js`,
`meezan` or `bok`. Each bank uses its own JSON format (see the top of
`matcher/app/adapters.py`). Every call must carry two headers:

| Header | Value |
|---|---|
| `X-Timestamp` | Unix time in seconds; rejected if more than 5 minutes from now |
| `X-Signature` | hex HMAC-SHA256 of `X-Timestamp + "." + raw body`, using that bank's secret |

| Answer | When |
|---|---|
| `200 {"status":"processed","decision":"CLEARED"/"REVIEW",...}` | valid message, saved and matched (`WOULD_CLEAR` on the Oracle backend) |
| `200 {"status":"duplicate",...}` | the same (bank, txn_id) was already received; the bank can stop retrying |
| `401` `BAD_SIGNATURE` / `STALE_TIMESTAMP` / `MISSING_HEADERS` / `BAD_TIMESTAMP` / `BANK_NOT_CONFIGURED` | failed authentication |
| `404 UNKNOWN_BANK`, `413 TOO_LARGE`, `400 BAD_PAYLOAD` | unknown bank, body over 64 KB, unreadable message |

Rejected calls are written to `AUDIT_LOG` (action `REJECTED`, with the raw body). They are
never saved as bank transactions and never reach matching.

## Test the webhooks with Postman

`postman/collection.json` has one request per bank, each with a sample body in that
bank's own format. Its pre-request script adds `X-Timestamp` and computes `X-Signature`
the same way the matcher checks it: lowercase hex HMAC-SHA256 of
`X-Timestamp + "." + raw body`, using the bank's secret. The secret is read from a Postman
environment variable named like the `.env` setting, for example `BANK_SECRET_ABL`. The
files contain no secrets.

1. Start the matcher (`start.bat`). For the samples to clear, use fresh demo data:
   `python -m app.manage reset-db`, or **Reset demo data** on the Test Bank page.
2. In Postman, choose **Import** and select both files in the `postman` folder:
   `collection.json` and `environment.example.json`.
3. Open **Environments → Payment Clearing - local**. For each `BANK_SECRET_<BANK>`, paste
   the value from your `.env` into **Current value**, not Initial value. Current values stay
   on your computer; initial values are synced to your Postman account. Save.
   `base_url` is `http://127.0.0.1:8000`.
4. Select that environment (top right), open **Payment Clearing - bank webhooks** and send
   any request. The response, and the **Test Results** tab, show the decision. For example,
   `CLEARED COL-10001` (on the Oracle backend: `WOULD_CLEAR`).

Things to try:

- **Send the same request again.** Each send gets a new `txn_id`, and the record is now
  CLEARED, so the answer is `REVIEW` / `NO_MATCH`.
- **Duplicate.** Replace `{{txn_id}}` in the body with a fixed value, such as `ABL-DUP-1`,
  and send twice. The second answer is `"status": "duplicate"`.
- **Wrong secret.** Change a secret's Current value: `401 BAD_SIGNATURE`.
- **Unmatched amount.** Change the amount in the body: `REVIEW` / `NO_MATCH`. The signature
  is computed after your edit, so the change is accepted as a genuine message.

If the bodies or the signing rule change in the code, run `python -m app.postman` (from
`matcher`) to regenerate both files. A test fails if the files are out of date, and another
test runs the pre-request script (in Node.js) against the real webhook.

## Finance review page

### Create logins (once)

```powershell
python -m app.manage create-user ali --role APPROVER --name "Ali Raza"
python -m app.manage create-user sara --role VIEWER --name "Sara Ahmed"
```

Each command asks for the password twice (at least 10 characters; nothing appears on screen
while you type). Passwords are stored only as scrypt hashes. Logins are kept when you run
`reset-db`, but everyone has to log in again.

| Role | Can do |
|---|---|
| VIEWER | See every page |
| APPROVER | Everything a VIEWER can, plus act on review items |

To change a password (the user is logged out everywhere and must log in again):

```powershell
python -m app.manage set-password USERNAME
```

**Temporary passwords:** add `--temporary` to `create-user` or `set-password`. A random
password is generated and printed once. At their first login the user is sent to
**Change password** and can't open any other page or act on anything until they choose
their own. Anyone can also change their own password from the "Change password" link at
the top right.

### Open it

Start the matcher (`uvicorn app.main:app --port 8000`) and open **http://localhost:8000**
in a browser, then log in.

| Page | What it shows |
|---|---|
| Dashboard | Today's totals (Pakistan time) per bank and CD/PLS: cleared automatically, cleared manually, sent to review, still open, and rejected calls per bank. Pick another day with the date box. |
| Review queue | Open items with priority, reason, bank, amount and value date, **HIGH priority first**. Tabs show resolved items and all items. |
| Review item | The bank transaction (with its raw message) beside the REMITTED records on that account with exactly that amount. "engine" marks the records the matching engine shortlisted, and green cells show a cheque number or reference that matches. The bottom of the page shows the transaction's full history. |
| Cleared | Cleared records (automatic and manual). Search by COL no., bank txn ID, amount or date. Read-only. |
| Audit log | Every event, including logins and rejected webhook calls. Same search fields. Read-only. |
| Reconciliation | Per account for one value date: the bank statement's credit total next to the system's cleared total, with **= Equal** or the difference, plus lines matched, differences found and differences still open. Upload a statement here (APPROVER). |
| Test bank (dev only) | Only when `APP_ENV=dev`: send signed test payments through the real webhook, and reset the demo data. See below. |

### Actions on a review item (APPROVER only, comment required)

| Action | Shown for | What it does, in one transaction |
|---|---|---|
| Clear against this record | Credits with at least one REMITTED record of exactly the same amount on that account | Clears the chosen record with `cleared_by` set to your username, marks the bank transaction CLEARED, resolves the item and writes `MANUAL_CLEAR` to the audit log |
| Reject / not ours | Any open item except reconciliation differences on webhook transactions | Resolves the item without clearing anything. The bank transaction becomes IGNORED and `MANUAL_REJECT` is written to the audit log. |
| Mark reversal handled | Returned cheques linked to one record | Resolves the item with your comment and writes `REVERSAL_HANDLED`. **It does not change the record's status.** |
| Record reversed in Oracle | Returned cheques, and reconciliation differences whose record is CLEARED; **also after the item is resolved** | Needs the **Oracle reversal reference** and a comment. Sets the record to REVERSED with `reversed_at`, `reversed_by` and `reversal_ref`, and writes `RECORD_REVERSED`. This is the only way a record becomes REVERSED; the database refuses REVERSED without a reference. It leaves the review item as it is. |
| Close difference (explained) | Reconciliation differences | Resolves the item with your explanation (`DIFFERENCE_EXPLAINED`). Changes nothing else. |

Protections:

- **CSRF:** every form carries a per-session token.
- **Double clicks and two people at once:** only the first action on an item takes effect;
  the rest are told "already resolved" and change nothing.
- **Exact amounts:** you can only pick a record that is still REMITTED on the same bank,
  account and account type with exactly the same amount. All the database rules still apply.
- **Login lockout:** 5 wrong passwords in 15 minutes locks that username for 15 minutes.

## Try it with the fake bank

With the matcher running in one PowerShell window, open a second window (activate the
venv, then `cd matcher`) and run:

```powershell
python -m app.fakebank one COL-10001   # one payment matching a seed record
python -m app.fakebank batch 10        # 10 payments for random REMITTED records
python -m app.fakebank tricky          # wrong amount, bad signature, old timestamp, ...
python -m app.fakebank scenario        # full scripted run, checked against expected results
```

Each command prints what was sent and what the matcher answered. `scenario` expects fresh
seed data, so run `python -m app.manage reset-db` before it. Stop the matcher first,
because reset-db deletes the database file.

## Daily statement reconciliation

Each bank sends a statement per account per day. Import it as a CSV with this header:

```
statement_date,bank,account_no,txn_ref,value_date,type,amount,cheque_no,description
```

`type` is CREDIT, CHEQUE_RETURNED or OTHER_DEBIT (bank charges; listed but not compared).
`amount` is like `750000.00`. One file covers one company account and one date. A file
with any error is refused whole and nothing is imported.

Each statement line is matched to a webhook transaction by bank + `txn_ref` = bank txn ID.
Every difference becomes a **HIGH** review item:

| Difference | Meaning | What finance can do |
|---|---|---|
| `RECON_MISSING_WEBHOOK` | On the statement, never received by webhook. Saved as a bank transaction with `source = STATEMENT`; never cleared automatically. | Clear it against a record: **same rules as any manual clear** (still REMITTED, same bank, account and account type, exactly the same amount). Or reject / not ours. |
| `RECON_NOT_IN_STATEMENT` | Received by webhook, not on the statement | If it cleared a record and the money never arrived: reverse in Oracle, then "Record reversed in Oracle". Then close the difference. |
| `RECON_AMOUNT_MISMATCH` | Same reference, different amount | Investigate with the bank; reverse if needed; close with an explanation. |
| `RECON_DETAIL_MISMATCH` | Same reference and amount; different type, cheque no., value date or account | Close with an explanation. |

Importing the same statement again is safe: it never creates a second review item for the
same transaction and difference.

The per-account summary shows the **bank statement credit total next to the system's cleared
total** (records cleared automatically or manually against credits on that account with that
value date). It is worked out live, so it moves to **= Equal** as finance resolves the differences.

From the command line (the fake bank can write test statements, with deliberate differences):

```powershell
python -m app.fakebank statement --date 2026-12-11 --differences   # writes statements\2026-12-11\*.csv
python -m app.manage reconcile --date 2026-12-11                    # imports them, prints the summary
```

Or upload one CSV at a time on the Reconciliation page.

## Test Bank page and Reset demo data (development only)

Both exist only when `.env` (or the environment) has `APP_ENV=dev`. This is checked on every
request: with `APP_ENV` unset or anything else, `/testbank` answers 404 and the menu link is
hidden. `make-env` writes `APP_ENV=dev` for a laptop; **delete that line on any production
or shared server.** A brown bar at the top of every page shows when dev mode is on.

- **Send payment:** pick a company account, amount, cheque no., date and type; or pick a seed
  record; or pick a tricky case. The page signs the message with that bank's secret, in that
  bank's own format, and sends it to the real webhook over HTTP. It then shows the decision.
  Any logged-in user can send.
- **Reset demo data (APPROVER, tick to confirm):** puts the database back to the fresh seed in
  one transaction: every bank transaction, review item, reconciliation and audit row is
  removed and the seed is reloaded and self-checked. Logins and sessions stay, so you remain
  logged in and the server keeps running. If the self-check fails, nothing changes. The new
  audit log starts with a `DEMO_RESET` row naming who did it.

## Rules this prototype follows

- **Money** is `Decimal` in Python and integer paisa in SQLite. Floats are refused. Amounts
  are compared exactly, so a 1-paisa difference is not a match.
- **The database enforces these rules** even if the code has a bug:
  - a bank transaction is identified by **bank + txn_id** and stored only once;
  - a CLEARED record must have `cleared_at`, `cleared_by`, `matched_bank` and `matched_txn_id`;
  - a REVERSED record must have `reversed_at`, `reversed_by` and an Oracle `reversal_ref`;
  - one bank transaction can clear at most one collection;
  - `AUDIT_LOG` can't be updated or deleted;
  - STRICT tables refuse a fractional or text value in an amount column.
- **Each bank transaction is processed in one database transaction.** The clearing, the
  bank transaction's status and the audit row are saved together, or none of them are.

## Oracle backend (EBS TEST database only)

`DB_BACKEND=oracle` connects to the Oracle EBS **TEST** database through python-oracledb in thin
mode, so no Oracle client is installed. Settings are in `.env`: `ORA_USER`, `ORA_PASSWORD`,
`ORA_DSN`, `ORA_TEST_DB_NAME`, `ALLOW_EBS_WRITE`, `EBS_SCHEMA` (default `APPS`), `EBS_ORG_ID`
(default 82, KCCL) and `COMPANY_ACCOUNTS`.

- **Records:** EBS AR cash receipts, keyed by `CASH_RECEIPT_ID`, read from
  `AR_CASH_RECEIPTS_ALL`. The query joins the current `AR_CASH_RECEIPT_HISTORY_ALL` row
  (status), `CE_BANK_ACCT_USES_ALL` and `CE_BANK_ACCOUNTS`. It is limited to operating unit 82
  and PKR. The maturity date is the PMT due date (`AR_PAYMENT_SCHEDULES_ALL`). The Salesforce
  ID is parsed from `COMMENTS` (`[SFDC:...]`). REMITTED receipts are candidates; CLEARED ones are
  read only for the returned-cheque rule.
- **Shadow mode** (`ALLOW_EBS_WRITE=false`): a unique match is recorded as `WOULD_CLEAR`, and EBS
  is not changed.
- **Write mode** (`ALLOW_EBS_WRITE=true`): the receipt is locked and re-read, then
  `clear_in_ebs()` is called, then the status is re-read and must be CLEARED. This commits in one
  transaction with our `BANK_TXNS` and `AUDIT_LOG` rows. If clearing fails, the EBS part is rolled
  back and the payment goes to review as `EBS_CLEAR_FAILED` (HIGH). The webhook response includes
  `ebs.status_before` and `ebs.status_after`. **`clear_in_ebs()` is not implemented yet**: we are
  waiting for the method from the Oracle team. Until it is, the server refuses to start with
  `ALLOW_EBS_WRITE=true`.
- **Safety:** the connection is refused if the database reached is not `ORA_TEST_DB_NAME`, or if
  the user is APPS, SYS, SYSTEM or another EBS owner.
- **Our tables:** `db/oracle_schema.sql` (`BANK_TXNS`, `DECISIONS`, `REVIEW_QUEUE`, `AUDIT_LOG`).
- **Finance pages:** switched off with this backend.

Commands (from `matcher`):

```powershell
..\.venv\Scripts\python -m app.manage check-oracle            # connection, REMITTED count/total, mode
..\.venv\Scripts\python -m app.manage create-oracle-schema    # our 4 tables
..\.venv\Scripts\python -m app.manage list-remitted [--account N] [--limit N]
..\.venv\Scripts\python -m app.manage show-receipt <cash_receipt_id or receipt number>
..\.venv\Scripts\python -m app.manage shadow-report [--days N]
```

The DBA must grant SELECT on `AR_CASH_RECEIPTS_ALL`, `AR_CASH_RECEIPT_HISTORY_ALL`,
`AR_PAYMENT_SCHEDULES_ALL`, `CE_BANK_ACCT_USES_ALL` and `CE_BANK_ACCOUNTS`. Write mode will also
need EXECUTE on the clearing API.
