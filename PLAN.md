# Automatic Payment Clearing — Prototype Plan

## Goal

Automate the step where finance checks each bank credit and changes an Oracle EBS
collection record (`COL-xxxxx`) from **REMITTED** to **CLEARED**.

**The rule that overrides everything else:** a collection is cleared automatically
**only when exactly one REMITTED record matches a bank transaction**. Every other case
goes to a **review queue** with a reason: no match, several matches, missing data, a
returned cheque, or anything unexpected. Every decision is written to an append-only audit
log together with the raw bank message.

## Architecture

```
  Bank APIs (6 banks x CD/PLS)  ->  POST /webhooks/{bank}  (signed; polling later)
  Bank statements (CSV, daily)   ->  /reconciliation upload or `manage reconcile`
                                      |
                     webhooks.py: known bank? signature? timestamp?
                     adapters.py: that bank's JSON -> BankTxn
                                      |
                                      v
 +--------------------------------------------------------------+
 | matcher (Python 3.12)                                        |
 |                                                              |
 |  clearing.py   one bank txn = ONE database transaction:      |
 |                 1. duplicate check on (bank, txn_id)         |
 |                 2. store txn + audit RECEIVED (raw message)  |
 |                 3. decide  ---------> matching.py (pure)     |
 |                 4. CLEAR record + audit, or REVIEW + audit   |
 |                 5. commit (or roll everything back)          |
 |                                                              |
 |  db.py         ALL SQL lives here (standard SQL, :binds)     |
 |  main.py       FastAPI: /health (webhooks come later)        |
 +--------------------------------------------------------------+
                                      |
                                      v
            SQLite file db/dev.sqlite   or   Oracle EBS TEST (DB_BACKEND=oracle):
                                             EBS read only + our own schema, shadow mode
            COLLECTIONS  BANK_TXNS  REVIEW_QUEUE  AUDIT_LOG
```

### Why it is split like this

- **`matching.py` is pure.** It takes a bank transaction and a list of collection
  records, and returns a decision. It never touches the database, so every rule can be
  tested quickly and in isolation.
- **Only `db.py` (SQLite) and `db_oracle.py` (Oracle) contain SQL.** They offer the same
  functions to the clearing step, and `store.py` picks one from `DB_BACKEND`. The Oracle
  backend reads EBS collections (view and column names from `.env`), writes only to our own
  schema, and runs in **shadow mode**: a unique match is recorded as `WOULD_CLEAR`, and EBS
  is never updated. `clear_in_ebs()` is the single place where the real EBS call will go,
  once the Oracle team provides the official API.
- **`clearing.py` makes each bank transaction all-or-nothing.** The clearing, the bank
  transaction's status and the audit row commit together. If any step fails, nothing is
  saved.

### Data model

| Table | Holds | Protections enforced by the database |
|---|---|---|
| COLLECTIONS | EBS collection records | A CLEARED record must have `cleared_at`, `cleared_by`, `matched_bank` and `matched_txn_id`. One bank txn can clear at most one record (unique index). The matched txn must exist (foreign key). A cheque must have a cheque no, drawee bank and maturity date. |
| BANK_TXNS | Every bank message received | Key **(bank, txn_id)** is unique. |
| REVIEW_QUEUE | Items a person must resolve | Has a priority (HIGH/NORMAL), a reason code, a readable reason and the candidate records. |
| AUDIT_LOG | Every decision, with the raw message | Triggers block UPDATE and DELETE. |

**Money** is integer paisa in SQLite (STRICT tables refuse anything else) and `Decimal` in
Python. Floats are refused. There is no tolerance: a 1-paisa difference is not a match.

## Matching rules (implemented)

For a **CREDIT**:

1. Currency must be PKR, and the account type (CD/PLS) must be given. Otherwise: review.
2. **Candidates:** REMITTED records with the same bank, `remit_account` and
   `account_type`, and an **exactly equal** amount. If there are none: review (`NO_MATCH`).
3. **Narrow, in this order:**
   1. `bank_ref == txn_id`. If any candidate has this reference, keep only those. If none
      has it, this step removes nobody.
   2. **Cheque number.** If the bank sends one, keep only cheques with exactly that number.
   3. **Value date.** It must fall between the base date and 3 working days after it. The
      base date is `maturity_date` for a cheque and `receipt_date` for cash.
4. **Exactly 1 left:** CLEAR it, with `cleared_by='AUTO'`, `matched_bank` and
   `matched_txn_id`, and an AUDIT_LOG row, all in one transaction.
   **0 left:** review (`NO_MATCH`). **2 or more left:** review (`MULTIPLE_MATCHES`).

For a **CHEQUE_RETURNED** (it never clears anything):

- It belongs to a CLEARED record: **HIGH** priority review (`CHEQUE_RETURNED_AFTER_CLEARING`). A person reverses it.
- It belongs to a REMITTED record: review (`CHEQUE_RETURNED`). The record stays REMITTED.
- It belongs to no record: review (`CHEQUE_RETURNED_NO_MATCH`).

**The same (bank, txn_id) received again:**

- Same content: ignored, with a DUPLICATE row in the audit log.
- Different content: **HIGH** priority review (`DUPLICATE_DIFFERENT_CONTENT`). The new
  message isn't processed.

## Decisions on the open questions (safe defaults)

Each of these is the cautious choice: when in doubt, the transaction goes to review rather
than being cleared. Any of them can be changed once the business confirms.

| # | Question | Safe default now in the code |
|---|---|---|
| 1 | Are bank txn_ids unique across banks? | **No.** The key is **(bank, txn_id)** everywhere. *(Your decision.)* |
| 2 | Ignore leading zeros in cheque numbers? | **No.** Exact text compare: `12345` doesn't match `00012345`, so the item goes to review. |
| 3 | Value-date window? | **Base date to base + 3 working days** (your rule). A value date *before* the base date is never a match. Working days are Mon–Fri minus holidays. |
| 3a | Which holidays? | Fixed-date Pakistan holidays (5 Feb, 23 Mar, 1 May, 1 Jul bank holiday, 14 Aug, 9 Nov, 25 Dec). **Eid and other moving holidays must be added** from the SBP list before production use. |
| 4 | How is CLEARED written back to EBS? | The prototype writes only its own table. Production must use the supported EBS route (AR receipt APIs or Cash Management), not direct table updates. **Not decided; needs IT.** |
| 5 | Currencies? | **PKR only.** Anything else goes to review (`CURRENCY_NOT_PKR`). |
| 6 | What is `oracle_account`? | Assumed to be the dealer's customer account number. It is not used in matching. |
| 7 | Must the bank match as well as the account no? | **Yes.** Account numbers could repeat across banks, so the bank is part of the match. |
| 8 | Use the drawee bank? | **No.** Banks name drawee banks inconsistently. The cheque number, amount, account and date are used instead. |
| 9 | No value date from the bank? | Review (`MISSING_VALUE_DATE`). |
| 10 | Record changed by someone else while matching? | The clearing update only applies if the record is still REMITTED. If not, the item goes to review (`RECORD_CHANGED_DURING_MATCH`). |

## Build steps

| # | Step | Status |
|---|---|---|
| 1 | Schema, seed data (52 rows, tricky cases T1–T12), seed self-check, `/health` | **Done** (SQLite) |
| 2 | Matching engine and one-transaction clearing/review, with 72 pytest tests | **Done** |
| 3 | `POST /webhooks/{bank}`: HMAC signature + 5-minute timestamp checks, one adapter per bank, fake bank simulator, end-to-end scenario (143 tests) | **Done** |
| 4 | Finance review page: login (VIEWER/APPROVER), dashboard, review queue (HIGH first), side-by-side item view, manual clear / reject / reversal handled, cleared list and audit search (197 tests) | **Done** |
| 5 | Reversal split ("Mark reversal handled" vs "Record reversed in Oracle" with the Oracle reference); Test Bank page and Reset demo data (dev only); daily statement reconciliation (CSV import, differences as HIGH review items, statement total vs cleared total per account) | **Done**, in review |
| 6 | Polling for banks that can't push webhooks | Waiting for real bank API docs |
| 7 | Oracle backend for EBS TEST: python-oracledb thin mode, EBS read only, our own schema (`db/oracle_schema.sql`), shadow mode (`WOULD_CLEAR`), `check-oracle`; Postman collection for the webhooks | **Built**, in review. Needs the EBS view name, column mapping and a test user to run |
| 8 | Hardening: webhook signatures, secrets, retries, monitoring | |
