# Automatic Payment Clearing — matcher (Oracle EBS TEST, org 82)

A stateless service: a bank sends a signed notification to `POST /webhooks/{bank}`.
The matcher reads EBS receipts (read-only), applies the matching rules and answers.
It stores nothing and creates no Oracle objects. Every request and decision is
logged to the server console and to a daily file `logs/matcher.log` (set `LOG_DIR` to move it,
`LOG_KEEP_DAYS` for how many days are kept, default 90). No API documentation pages are served.

- **Banks:** `abl`, `mcb`, `ubl`, `hbl`, `js`, `meezan`, `bok`.
  - Each has its own adapter, which produces a normalized txn: txn_id, account_no, Decimal amount, value_date, cheque_no, and type CREDIT / RETURN.
  - All seven formats are placeholders until each bank's official API spec arrives.
- **Checked before Oracle is touched:**
  - known bank;
  - body ≤ 64 KB;
  - `X-Signature` = hex HMAC-SHA256(bank secret, `X-Timestamp + "." + body`);
  - `X-Timestamp` within 5 minutes;
  - payload readable.
- **Accounts:** `BANK_ACCOUNTS` maps each bank account number to its `REMIT_BANK_ACCT_USE_ID`. A bank may have several accounts. Numbers compare as digits only, without leading zeros.
- **Receipts:** `AR_CASH_RECEIPTS_ALL` (org_id 82, PKR) + the current `AR_CASH_RECEIPT_HISTORY_ALL` status (REMITTED/CLEARED).
  - Cheque no = ATTRIBUTE7.
  - The `[SFDC:]` id is shown if present, never required.
- **Rules:**
  1. same use id and exact amount;
  2. cheque no = ATTRIBUTE7 (if the bank sends one), compared as letters and digits only, ignoring case, spaces, dashes and leading zeros;
  3. value date within 3 working days of DEPOSIT_DATE.

## Answers (HTTP 200 unless noted)

Every answer has exactly `decision`, `cash_receipt_id`, `receipt_number`, `status_before`, `status_after`, `candidate_ids`, `reason` and `txn_id`. The matching trace (every step and the receipts left after it) is written to the log only. For `clear_failed` and `source_data_problem` the bank gets a fixed `reason`; the detailed one (Oracle error, receipt data) is in the log only.

| decision | meaning | EBS changed? |
|---|---|---|
| `would_clear` | exactly one REMITTED receipt matches; shadow mode | no |
| `cleared` | write mode: cleared, re-read as CLEARED, committed | yes |
| `clear_failed` | write mode: any error; rolled back | no |
| `duplicate` | already CLEARED: same account, amount and cheque no (any date), or for cash same account, amount and date window | no |
| `no_match` / `ambiguous` | 0 / 2+ receipts, with candidate ids | no |
| `reversal_needed` | returned cheque; never reversed here | no |
| `source_data_problem` | a receipt couldn't be read safely | no |
| 401/400/404/413 `rejected` | signature, timestamp, payload, unknown bank, size | no |
| 503 `unavailable` | Oracle unreachable; the bank should retry | no |

**Thick mode:** if `check-oracle` reports DPY-3015 (the user's password has the old 10G verifier), set `ORA_CLIENT_LIB` to an Oracle Instant Client folder, e.g. `C:\oracle\instantclient_19_33`. Instant Client 19 connects to Oracle 11.2 and later.

**Write mode** needs `ALLOW_EBS_WRITE=true` and `ORA_CLEAR_USER`, `ORA_CLEAR_PASSWORD` and `EBS_USER_ID`. Without the clearing user and password every unique match answers `would_clear`. `EBS_USER_ID` must be the dedicated integration user created by the Oracle team (e.g. KCCL_BANK_MATCHER, resp 51258), never a named person's login: with `ALLOW_EBS_WRITE=true`, an empty `EBS_USER_ID` or 1111 refuses to start.

For one receipt, on the clearing connection:

1. `SELECT ... FOR UPDATE NOWAIT`, then re-check that the receipt is REMITTED and the amount matches.
2. `fnd_global.apps_initialize(EBS_USER_ID, 51258, 222)` and `mo_global.set_policy_context('S', 82)`.
3. `ARP_CASHBOOK.clear`: amount cleared = the receipt amount; clear, GL and value date = the bank's value date.
4. Check before COMMIT: exactly one current history row, status CLEARED, and on it one Dr CASH and one Cr REMITTANCE line of the amount in `AR_DISTRIBUTIONS_ALL`. Then COMMIT. Any error rolls everything back. The matcher itself never inserts, updates or deletes AR rows.

The procedure's parameters are read from `ALL_ARGUMENTS` at startup. If any parameter isn't understood, write mode refuses to start.

## Demo page (`/demo`)

Only when `DEMO_ENABLED=true` in `.env`; otherwise every `/demo` path answers 404. It answers only requests from this computer (loopback client and `Host`, and no `X-Forwarded-For`, `Forwarded`, `X-Forwarded-Host` or `X-Real-IP` header, so nothing passed on by a reverse proxy), because it signs with the bank secrets. Never enable it on a production server.

- **Header:** mode (SHADOW / WRITE), the TEST database and server it is connected to.
- **Flow:** Bank → Matcher → Oracle EBS → GL → Salesforce, lit up step by step for each request. Salesforce is shown for context only; the matcher does not update it.
- **REMITTED receipts** (org 82, oldest 500, with totals for all): account numbers show only the last 4 digits. Click a row to prefill the form and show its Oracle detail.
- **Bank sends payment:** bank, account, amount, cheque, value date and a scenario: clean match, wrong amount (+1.00), duplicate (repeats the newest CLEARED receipt on a configured account), bad signature, returned cheque, unknown account. The server builds that bank's payload and signs it; the browser then POSTs it to the real `/webhooks/{bank}`.
- **Decision:** every check (signature, account, exact amount, cheque, date window, status) as pass / fail / skipped / not reached, the receipts read, the decision and status before/after.
- **Oracle detail** (read-only): `AR_CASH_RECEIPT_HISTORY_ALL` rows and `AR_DISTRIBUTIONS_ALL` lines of the receipt, next to reference receipt 11462846. Customer names need SELECT on `HZ_CUST_ACCOUNTS`/`HZ_PARTIES` (otherwise the customer id is shown); distribution lines need SELECT on `AR_DISTRIBUTIONS_ALL`.
- **Session log:** requests sent from the page and their outcomes, in the server's memory only (lost on restart).

The page itself only reads Oracle (read connection, SELECT only). A receipt is cleared only by the webhook under its usual rules: shadow mode unless `ALLOW_EBS_WRITE=true`.

## Set up (once)

```
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r matcher\requirements-dev.txt
cd matcher
..\.venv\Scripts\python -m app.manage make-env
```

Fill in `.env` (layout in `.env.example`):

- **Read connection:** `ORA_USER`, `ORA_PASSWORD`, `ORA_DSN`, `ORA_TEST_DB_NAME`, `ORA_TEST_SERVER_HOST` (the host name the TEST database reports, e.g. `KCCLTEST`).
  - Use a read-only user, not APPS/SYS, with SELECT on the two AR tables.
- **Accounts:** `BANK_ACCOUNTS=ABL:<account no>:11268,MCB:<account no>:11272,UBL:<account no>:11271,HBL:<account no>:11269,MEEZAN:<account no>:10070,BOK:<account no>:10059,JS:<account no>:11273`
- **Write mode:** the clearing user needs to run `ARP_CASHBOOK`, `FND_GLOBAL` and `MO_GLOBAL`.

## Commands (all read-only)

```
..\.venv\Scripts\python -m app.manage check-oracle   # TEST database? REMITTED per account, mode
..\.venv\Scripts\python -m app.manage clear-api      # ARP_CASHBOOK.clear parameters (ALL_ARGUMENTS)
..\.venv\Scripts\python -m app.manage shadow-test    # every REMITTED receipt: would it clear?
..\.venv\Scripts\python -m app.manage show-receipt 11415881   # one receipt + its Postman r<id>_* values
```

## Start and stop

Double-click `start.bat`, or run `python -m uvicorn app.main:app --port 8000` in `matcher`.

- **Refusal to start:** the server refuses to start if a setting is wrong, Oracle is unreachable, or `ORA_DSN` isn't the `ORA_TEST_DB_NAME` database on the `ORA_TEST_SERVER_HOST` server.
- **Status:** `GET /health` answers `{"status": "ok"}`, or 503 `{"status": "degraded"}` (the reason is logged). Database, server and mode: `check-oracle`.
- **Stop:** double-click `stop.bat`.

## Postman

1. Import `postman/collection.json` and `postman/environment.example.json`.
2. Copy each `BANK_SECRET_<BANK>` from `.env` into the environment.
3. Set `account_no`, `account_type`, `amount`, `cheque_no` (empty for cash) and `value_date` to a REMITTED receipt on EBS TEST.
4. For the ready requests `Receipt 11415881 (ABL)` and `Receipt 11422846 (Meezan)`, set `r<id>_account_no`, `r<id>_amount`, `r<id>_cheque_no` and `r<id>_value_date` (from `show-receipt`).
5. For the duplicate case, also set `cleared_amount`, `cleared_cheque_no` and `cleared_value_date` to a CLEARED receipt on the same account.

There is one request per bank in its own format. Four `Case - ...` requests check their expected answer:

- wrong amount gives `no_match`;
- duplicate gives `duplicate`;
- bad signature gives 401;
- returned cheque gives `reversal_needed`.

## Tests

```
cd matcher
..\.venv\Scripts\python -m pytest
```

The tests need no database. They cover:

- adapters;
- signatures and timestamps;
- every matching rule;
- settings and the TEST-only refusals;
- the `ARP_CASHBOOK.clear` call and its rollback paths;
- the request flow;
- the Postman script (in Node.js, if installed).

All Oracle reads are mocked.

## Hosted test environment (MySQL, no Oracle)

A separate test copy runs at `https://rhombus.global/collections` on the cPanel server, with its own MySQL
database of test receipts. It is selected by `DB_BACKEND=mysql` (in that server's `.env` only). Without
`DB_BACKEND`, as on this PC, the app uses Oracle EBS TEST exactly as described above.

- Code: `matcher/app/store.py` picks the backend; `matcher/app/db_mysql.py` is the MySQL one;
  `matcher/app/manage_mysql.py` has the server commands; `matcher/passenger_wsgi.py` is the cPanel entry point.
- The hosted copy refuses to start if any `ORA_*` setting is present, and its upload package contains no
  Oracle code.
- Its tables copy the EBS ones (`ar_cash_receipts_all`, `ar_cash_receipt_history_all`, `ar_distributions_all`,
  `hz_cust_accounts`, `hz_parties`: same columns and types), filled with made-up data in the EBS format.
- Build the upload folder with `make-hosted-release.bat`; deploy with `hosting/DEPLOY_HOSTED_TEST.md`.
- Postman: `postman/environment.hosted.example.json`.

### Local copy of the hosted test (before deploying)

Runs the hosted version on this PC, against a separate `matcher_test` database on the local MariaDB (the
help desk's database is not touched), through the same `passenger_wsgi.py` as the server. Your Oracle `.env`
is not read: the settings are in `local-test/.env`.

| | |
|---|---|
| `setup-local-test.bat` | once: database + user, `local-test/.env` with test secrets, tables, test receipts |
| `start-local-test.bat` / `stop-local-test.bat` | `http://127.0.0.1:8001/collections` (the Oracle server on 8000 can run at the same time) |
| `local-test\run.bat status` / `reset` / `secrets` / `log` | receipts + last webhooks / fresh receipts / Postman secrets / app log |

Postman: import `postman/environment.local-test.example.json`, set `value_date` to today and paste the secrets.
