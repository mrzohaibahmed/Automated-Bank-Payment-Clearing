# Automatic Payment Clearing — Prototype

Automates moving Oracle EBS collection records from **REMITTED** to **CLEARED** using bank
credit notifications. A record is cleared only when **exactly one** REMITTED record matches;
everything else goes to a review queue with a reason. See [PLAN.md](PLAN.md) for the design,
the matching rules and the decisions taken so far.

The prototype runs on plain Python with a single SQLite file (`db/dev.sqlite`). It needs no
Docker and no Oracle.

## What's here

```
db/schema.sql            Tables: COLLECTIONS, BANK_TXNS, REVIEW_QUEUE, AUDIT_LOG
db/seed.sql              50 REMITTED records + 2 decoys; tricky cases labelled [T1]..[T12]
db/dev.sqlite            The database (created by reset-db; not in version control)
matcher/app/db.py        ALL database access (standard SQL, named :binds)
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
matcher/app/web.py       Finance review page (login, dashboard, queue, cleared, audit)
matcher/app/auth.py      Password hashing, sessions, CSRF, login lockout
matcher/app/review.py    The finance actions: clear / reject / reversal handled
matcher/app/templates/   HTML pages (Jinja2); matcher/app/static/ holds the CSS
matcher/tests/           pytest suite
.env                     Per-bank webhook secrets (created by make-env; never commit)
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
| `200 {"status":"processed","decision":"CLEARED"/"REVIEW",...}` | valid message, saved and matched |
| `200 {"status":"duplicate",...}` | the same (bank, txn_id) was already received; the bank can stop retrying |
| `401` `BAD_SIGNATURE` / `STALE_TIMESTAMP` / `MISSING_HEADERS` / `BAD_TIMESTAMP` / `BANK_NOT_CONFIGURED` | failed authentication |
| `404 UNKNOWN_BANK`, `413 TOO_LARGE`, `400 BAD_PAYLOAD` | unknown bank, body over 64 KB, unreadable message |

Rejected calls are written to `AUDIT_LOG` (action `REJECTED`, with the raw body). They are
never saved as bank transactions and never reach matching.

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

### Actions on a review item (APPROVER only, comment required)

| Action | Shown for | What it does, in one transaction |
|---|---|---|
| Clear against this record | Credits with at least one REMITTED record of exactly the same amount on that account | Clears the chosen record with `cleared_by` set to your username, marks the bank transaction CLEARED, resolves the item and writes `MANUAL_CLEAR` to the audit log |
| Reject / not ours | Any open item | Resolves the item without clearing anything. The bank transaction becomes IGNORED and `MANUAL_REJECT` is written to the audit log. |
| Mark reversal handled | Returned cheques linked to one record | Sets that record to REVERSED, resolves the item and writes `REVERSAL_HANDLED` to the audit log |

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

## Rules this prototype follows

- **Money** is `Decimal` in Python and integer paisa in SQLite. Floats are refused. Amounts
  are compared exactly, so a 1-paisa difference is not a match.
- **The database enforces these rules** even if the code has a bug:
  - a bank transaction is identified by **bank + txn_id** and stored only once;
  - a CLEARED record must have `cleared_at`, `cleared_by`, `matched_bank` and `matched_txn_id`;
  - one bank transaction can clear at most one collection;
  - `AUDIT_LOG` can't be updated or deleted;
  - STRICT tables refuse a fractional or text value in an amount column.
- **Each bank transaction is processed in one database transaction.** The clearing, the
  bank transaction's status and the audit row are saved together, or none of them are.

## Moving to the company's Oracle test system later

All SQL is in `matcher/app/db.py` and uses standard SQL with named binds, which the Oracle
driver also accepts. To point it at Oracle you would change:

- `connect()`, to use `oracledb.connect(...)`;
- the conversion helpers at the top of `db.py` (`_amount_*`, `_date_*`), because Oracle
  stores amounts as NUMBER(15,2) and dates as DATE;
- the table and column names, to match the EBS test system.
