# Automatic Payment Clearing — matcher (Oracle EBS TEST)

A stateless service. A bank sends a signed notification to `POST /webhooks/{bank}`.
The matcher finds the account's `REMIT_BANK_ACCT_USE_ID` in `BANK_ACCOUNTS`. It then reads
the REMITTED and CLEARED AR cash receipts on it with exactly that amount from
**Oracle EBS TEST** (never production). It applies
the matching rules and answers. Nothing is stored: every request and decision is
logged to the server's console.

- Banks: `abl`, `mcb`, `ubl`, `hbl`, `js`, `meezan`, `bok`, each with its own message format
  (MCB's format is still to be confirmed with MCB).
- Checks before anything is read:
  - known bank;
  - body at most 64 KB;
  - `X-Signature` = hex HMAC-SHA256(bank secret, `X-Timestamp + "." + body`);
  - `X-Timestamp` within 5 minutes;
  - the payload readable by that bank's adapter.
- Receipts are read from org_id 82, PKR only, with `AR_CASH_RECEIPTS_ALL` + the
  current `AR_CASH_RECEIPT_HISTORY_ALL` row + `CE_BANK_ACCT_USES_ALL` + `CE_BANK_ACCOUNTS`.
  - Cheque no = ATTRIBUTE7.
  - SFDC id = `[SFDC:...]` in COMMENTS, shown when present but not required (it is on only ~0.2% of receipts).
- Matching rules, applied in order:
  1. same `REMIT_BANK_ACCT_USE_ID` and exact amount;
  2. if the bank sends a cheque number, the receipt must be a cheque with exactly that number;
  3. bank value date within 3 working days of the receipt's DEPOSIT_DATE.

## Answers (HTTP 200 unless noted)

| status | meaning | EBS changed? |
|---|---|---|
| `would_clear` | exactly one REMITTED receipt matches; shadow mode | no |
| `cleared` | write mode: the clearing program ran, receipt re-read as CLEARED (`ebs` has before/after) | yes |
| `clear_failed` | write mode: program refused, failed, timed out, or receipt not CLEARED after it (`ebs` has details) | possibly, see `ebs` |
| `duplicate` | only already-CLEARED receipts match | no |
| `no_match` / `ambiguous` | 0, or 2+ (or REMITTED and CLEARED together), with `candidates` | no |
| `reversal_needed` | a returned cheque: never cleared or reversed here; `candidates` lists the receipts it may belong to, for finance to reverse in EBS | no |
| `source_data_problem` | a receipt couldn't be read safely; nothing decided | no |
| 401 / 400 / 404 / 413 `rejected` | signature, timestamp, payload, unknown bank, size | no |
| 503 `unavailable` | Oracle unreachable; the bank should retry | no |

Write mode submits the standard **Automatic Clearing for Receipts** program through
`FND_REQUEST.SUBMIT_REQUEST` for the receipt's bank account, with the bank's value date
as the clear date. It waits with
`FND_CONCURRENT.WAIT_FOR_REQUEST` and then re-reads the receipt's status. The program
clears by bank account and date range, so the answer's `ebs.also_cleared_by_this_run`
lists any other receipts on that account the same run cleared.

## Set up (once)

```
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r matcher\requirements-dev.txt
cd matcher
..\.venv\Scripts\python -m app.manage make-env
```

Then fill in `.env` (see `.env.example`):

- **Accounts:** `BANK_ACCOUNTS` maps each company account number to its `REMIT_BANK_ACCT_USE_ID`:
  `BANK:ACCOUNT_NUMBER:USE_ID`, comma separated. The use ids known so far are ABL 11268,
  MCB 11272, UBL 11271 and HBL 11269. The server refuses to start while this is empty.
- **Connection:** `ORA_USER`, `ORA_PASSWORD`, `ORA_DSN` and `ORA_TEST_DB_NAME`.
  - The user must be the matcher's own test user, not APPS/SYS.
  - It needs SELECT on the four tables above.
- **Write mode:** also set `ALLOW_EBS_WRITE=true`, `EBS_CLEAR_PROGRAM`, `EBS_CLEAR_ARGS`, `EBS_USER_ID`, `EBS_RESP_ID` and `EBS_RESP_APPL_ID`.
  - The user also needs EXECUTE on `FND_GLOBAL`, `MO_GLOBAL`, `FND_REQUEST`, `FND_CONCURRENT` and `FND_MESSAGE`.
  - The program's short name and parameter order come from EBS:

    ```
    ..\.venv\Scripts\python -m app.manage clear-program
    ```

The commands below only read from Oracle:

```
..\.venv\Scripts\python -m app.manage check-oracle     # TEST database? REMITTED count/total per account, mode
..\.venv\Scripts\python -m app.manage clear-program    # the clearing program's parameters
```

## Start and stop

Double-click `start.bat` (or run `python -m uvicorn app.main:app --port 8000` in `matcher`).

- **Refusal to start:** the server refuses to start if a setting is wrong or `ORA_DSN` doesn't reach the database named in `ORA_TEST_DB_NAME`.
- **Logs:** the server window shows every request and decision.
- **Status:** `GET /health` returns the database name and the mode.
- **Stop:** double-click `stop.bat`.

## Test with Postman

1. Import `postman/collection.json` and `postman/environment.example.json`, then select the environment "Payment Clearing - EBS TEST".
2. Copy each `BANK_SECRET_<BANK>` from `.env` into the environment (type *secret*).
3. Set `account_no`, `account_type` (CD/PLS), `amount` (e.g. `750000.00`), `cheque_no` (empty for cash) and `value_date` (`YYYY-MM-DD`) to a REMITTED receipt on EBS TEST.
4. Send any bank's request.
   - The collection's pre-request script puts the values into that bank's format and sets a new `txn_id`.
   - It then adds `X-Timestamp` and `X-Signature` the same way the webhook verifies them.
   - The Test Results tab shows the answer.

## Tests

```
cd matcher
..\.venv\Scripts\python -m pytest
```

The tests need no database:

- the matching rules;
- the bank adapters;
- signature and timestamp checks;
- money and working days;
- the Oracle module's settings and the TEST-database refusal (with stand-ins);
- the request flow;
- the Postman script (run in Node.js, if installed).

Oracle itself is only exercised live, on EBS TEST.

## Rules

- **Clearing:** clear only when exactly ONE REMITTED receipt matches. Everything else is answered without changing EBS.
- **Money:** always `Decimal`, never float.
- **Secrets:** only in `.env`, never in code or in git.
- **Oracle:** EBS TEST only. Nothing is created or altered in Oracle; the only write is the clearing request in write mode.
