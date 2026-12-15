# Automatic Payment Clearing — matcher (Oracle EBS TEST, org 82)

A stateless service: a bank sends a signed notification to `POST /webhooks/{bank}`.
The matcher reads EBS receipts (read-only), applies the matching rules and answers.
It stores nothing and creates no Oracle objects. Every request and decision is
logged to the server console.

- **Banks:** `abl`, `mcb`, `ubl`, `hbl`, `js`, `meezan`, `bok`.
  - Each has its own adapter, which produces a normalized txn: txn_id, account_no, Decimal amount, value_date, cheque_no, and type CREDIT / RETURN.
  - MCB's format is still to be confirmed with MCB.
- **Checked before Oracle is touched:**
  - known bank;
  - body ≤ 64 KB;
  - `X-Signature` = hex HMAC-SHA256(bank secret, `X-Timestamp + "." + body`);
  - `X-Timestamp` within 5 minutes;
  - payload readable.
- **Accounts:** `BANK_ACCOUNTS` maps each bank account number to its `REMIT_BANK_ACCT_USE_ID`.
- **Receipts:** `AR_CASH_RECEIPTS_ALL` (org_id 82, PKR) + the current `AR_CASH_RECEIPT_HISTORY_ALL` status (REMITTED/CLEARED).
  - Cheque no = ATTRIBUTE7.
  - The `[SFDC:]` id is shown if present, never required.
- **Rules:**
  1. same use id and exact amount;
  2. cheque no = ATTRIBUTE7 (if the bank sends one);
  3. value date within 3 working days of DEPOSIT_DATE.

## Answers (HTTP 200 unless noted)

Every answer has `decision`, `cash_receipt_id`, `receipt_number`, `status_before`, `status_after`, `candidate_ids` and `reason`.

| decision | meaning | EBS changed? |
|---|---|---|
| `would_clear` | exactly one REMITTED receipt matches; shadow mode | no |
| `cleared` | write mode: cleared, re-read as CLEARED, committed | yes |
| `clear_failed` | write mode: any error; rolled back | no |
| `duplicate` | the matching receipt is already CLEARED | no |
| `no_match` / `ambiguous` | 0 / 2+ receipts, with candidate ids | no |
| `reversal_needed` | returned cheque; never reversed here | no |
| `source_data_problem` | a receipt couldn't be read safely | no |
| 401/400/404/413 `rejected` | signature, timestamp, payload, unknown bank, size | no |
| 503 `unavailable` | Oracle unreachable; the bank should retry | no |

**Write mode** needs `ALLOW_EBS_WRITE=true` and `ORA_CLEAR_USER`, `ORA_CLEAR_PASSWORD` and `EBS_USER_ID`. Without them every unique match answers `would_clear`.

For one receipt, on the clearing connection:

1. `SELECT ... FOR UPDATE NOWAIT`, then re-check that the receipt is REMITTED and the amount matches.
2. `fnd_global.apps_initialize(EBS_USER_ID, 51258, 222)` and `mo_global.set_policy_context('S', 82)`.
3. `ARP_CASHBOOK.clear`: amount cleared = the receipt amount; clear, GL and value date = the bank's value date.
4. Re-read the status; it must be CLEARED. Then COMMIT. Any error rolls everything back.

The procedure's parameters are read from `ALL_ARGUMENTS` at startup. If any parameter isn't understood, write mode refuses to start.

## Set up (once)

```
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r matcher\requirements-dev.txt
cd matcher
..\.venv\Scripts\python -m app.manage make-env
```

Fill in `.env` (layout in `.env.example`):

- **Read connection:** `ORA_USER`, `ORA_PASSWORD`, `ORA_DSN`, `ORA_TEST_DB_NAME`.
  - Use a read-only user, not APPS/SYS, with SELECT on the two AR tables.
- **Accounts:** `BANK_ACCOUNTS=ABL:<account no>:11268,MCB:<account no>:11272,UBL:<account no>:11271,HBL:<account no>:11269,...`
- **Write mode:** the clearing user needs to run `ARP_CASHBOOK`, `FND_GLOBAL` and `MO_GLOBAL`.

## Commands (all read-only)

```
..\.venv\Scripts\python -m app.manage check-oracle   # TEST database? REMITTED per account, mode
..\.venv\Scripts\python -m app.manage clear-api      # ARP_CASHBOOK.clear parameters (ALL_ARGUMENTS)
..\.venv\Scripts\python -m app.manage shadow-test    # every REMITTED receipt: would it clear?
```

## Start and stop

Double-click `start.bat`, or run `python -m uvicorn app.main:app --port 8000` in `matcher`.

- **Refusal to start:** the server refuses to start if a setting is wrong, Oracle is unreachable, or `ORA_DSN` isn't the `ORA_TEST_DB_NAME` database.
- **Status:** `GET /health` returns the database and the mode.
- **Stop:** double-click `stop.bat`.

## Postman

1. Import `postman/collection.json` and `postman/environment.example.json`.
2. Copy each `BANK_SECRET_<BANK>` from `.env` into the environment.
3. Set `account_no`, `account_type`, `amount`, `cheque_no` (empty for cash) and `value_date` to a REMITTED receipt on EBS TEST.
4. For the duplicate case, also set `cleared_amount`, `cleared_cheque_no` and `cleared_value_date` to a CLEARED receipt on the same account.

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
