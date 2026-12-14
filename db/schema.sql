-- =====================================================================
-- Automatic Payment Clearing - SQLite schema
--   * Money is INTEGER paisa (amount_paisa). 1 PKR = 100 paisa. Never REAL.
--     STRICT tables make SQLite refuse a non-integer value in these columns.
--   * Dates are TEXT 'YYYY-MM-DD'; timestamps are TEXT ISO-8601.
-- The connection must run PRAGMA foreign_keys = ON (matcher/app/db.py does this).
-- =====================================================================

-- ---------------------------------------------------------------------
-- BANK_TXNS: every bank message received. Key = (bank, txn_id):
-- a txn_id is only unique WITHIN one bank.
-- ---------------------------------------------------------------------
CREATE TABLE bank_txns (
    id            INTEGER PRIMARY KEY,
    txn_id        TEXT    NOT NULL,
    bank          TEXT    NOT NULL CHECK (bank IN ('ABL','UBL','HBL','JS','MEEZAN','BOK')),
    account_no    TEXT    NOT NULL,
    account_type  TEXT    CHECK (account_type IN ('CD','PLS')),
    amount_paisa  INTEGER NOT NULL CHECK (amount_paisa > 0),
    currency      TEXT    NOT NULL DEFAULT 'PKR',
    txn_type      TEXT    NOT NULL CHECK (txn_type IN ('CREDIT','CHEQUE_RETURNED')),
    cheque_no     TEXT,
    drawee_bank   TEXT,
    value_date    TEXT    CHECK (value_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    txn_time      TEXT,
    narration     TEXT,
    raw_payload   TEXT    NOT NULL,
    received_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    match_status  TEXT    CHECK (match_status IN ('CLEARED','REVIEW','IGNORED')),  -- NULL = not decided
    match_reason  TEXT,
    -- WEBHOOK = sent by the bank; STATEMENT = only found when importing the daily statement
    source        TEXT    NOT NULL DEFAULT 'WEBHOOK' CHECK (source IN ('WEBHOOK','STATEMENT')),
    CONSTRAINT bank_txns_bank_txn_uk UNIQUE (bank, txn_id)
) STRICT;

CREATE INDEX bank_txns_pending_ix ON bank_txns (match_status, received_at);
CREATE INDEX bank_txns_day_ix ON bank_txns (bank, account_no, value_date);

-- ---------------------------------------------------------------------
-- COLLECTIONS: the EBS collection records (COL-xxxxx)
-- ---------------------------------------------------------------------
CREATE TABLE collections (
    col_no          TEXT    PRIMARY KEY CHECK (col_no GLOB 'COL-[0-9][0-9][0-9][0-9][0-9]*'),
    customer        TEXT    NOT NULL,
    oracle_account  TEXT    NOT NULL,
    amount_paisa    INTEGER NOT NULL CHECK (amount_paisa > 0),
    payment_mode    TEXT    NOT NULL CHECK (payment_mode IN ('CHEQUE','CASH')),
    receipt_date    TEXT    NOT NULL CHECK (receipt_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    maturity_date   TEXT    CHECK (maturity_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    customer_bank   TEXT,
    cheque_no       TEXT,
    bank_ref        TEXT,
    remit_bank      TEXT    NOT NULL CHECK (remit_bank IN ('ABL','UBL','HBL','JS','MEEZAN','BOK')),
    remit_account   TEXT    NOT NULL,
    account_type    TEXT    NOT NULL CHECK (account_type IN ('CD','PLS')),
    status          TEXT    NOT NULL DEFAULT 'REMITTED' CHECK (status IN ('REMITTED','CLEARED','REVERSED')),
    cleared_at      TEXT,
    cleared_by      TEXT,
    matched_bank    TEXT,
    matched_txn_id  TEXT,
    -- Set only by "Record reversed in Oracle": the reversal must be done in Oracle first
    reversed_at     TEXT,
    reversed_by     TEXT,
    reversal_ref    TEXT,
    -- A cheque must carry its cheque number, drawee bank and maturity date
    CONSTRAINT col_cheque_ck CHECK (payment_mode = 'CASH'
        OR (cheque_no IS NOT NULL AND customer_bank IS NOT NULL AND maturity_date IS NOT NULL)),
    -- A CLEARED record must say when, by whom and against which bank txn
    CONSTRAINT col_cleared_ck CHECK (status <> 'CLEARED'
        OR (cleared_at IS NOT NULL AND cleared_by IS NOT NULL
            AND matched_bank IS NOT NULL AND matched_txn_id IS NOT NULL)),
    -- The bank txn key is both columns or neither
    -- A REVERSED record must say when, by whom and the Oracle reversal reference
    CONSTRAINT col_reversed_ck CHECK (status <> 'REVERSED'
        OR (reversed_at IS NOT NULL AND reversed_by IS NOT NULL
            AND reversal_ref IS NOT NULL AND length(trim(reversal_ref)) > 0)),
    CONSTRAINT col_matched_pair_ck CHECK ((matched_bank IS NULL) = (matched_txn_id IS NULL)),
    CONSTRAINT col_matched_txn_fk FOREIGN KEY (matched_bank, matched_txn_id)
        REFERENCES bank_txns (bank, txn_id)
) STRICT;

-- One bank transaction can clear at most one collection
CREATE UNIQUE INDEX col_matched_txn_uk ON collections (matched_bank, matched_txn_id)
    WHERE matched_txn_id IS NOT NULL;
-- Candidate lookup for the matcher
CREATE INDEX col_match_ix  ON collections (status, remit_account, amount_paisa);
CREATE INDEX col_cheque_ix ON collections (cheque_no);

-- ---------------------------------------------------------------------
-- REVIEW_QUEUE: transactions a person must resolve
-- ---------------------------------------------------------------------
CREATE TABLE review_queue (
    review_id        INTEGER PRIMARY KEY,
    bank             TEXT    NOT NULL,
    txn_id           TEXT    NOT NULL,
    priority         TEXT    NOT NULL DEFAULT 'NORMAL' CHECK (priority IN ('HIGH','NORMAL')),
    reason_code      TEXT    NOT NULL,
    reason_detail    TEXT,
    candidate_cols   TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(candidate_cols)),
    col_no           TEXT    REFERENCES collections (col_no),  -- the record concerned, if known
    status           TEXT    NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','RESOLVED')),
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    resolved_at      TEXT,
    resolved_by      TEXT,
    resolved_col_no  TEXT    REFERENCES collections (col_no),
    resolution       TEXT    CHECK (resolution IN ('CLEARED_MANUALLY','REJECTED_NOT_OURS','REVERSAL_HANDLED',
                                             'DIFFERENCE_EXPLAINED')),
    resolution_note  TEXT,
    CONSTRAINT rq_txn_fk FOREIGN KEY (bank, txn_id) REFERENCES bank_txns (bank, txn_id),
    -- A resolved item must say how, when, by whom and why (a non-empty comment)
    CONSTRAINT rq_resolved_ck CHECK (status = 'OPEN'
        OR (resolved_at IS NOT NULL AND resolved_by IS NOT NULL AND resolution IS NOT NULL
            AND resolution_note IS NOT NULL AND length(trim(resolution_note)) > 0)),
    CONSTRAINT rq_open_ck CHECK (status = 'RESOLVED'
        OR (resolved_at IS NULL AND resolved_by IS NULL AND resolution IS NULL)),
    -- "Cleared manually" must name the record it was cleared against
    CONSTRAINT rq_manual_clear_ck CHECK (resolution IS NOT 'CLEARED_MANUALLY' OR resolved_col_no IS NOT NULL)
) STRICT;

CREATE INDEX rq_open_ix ON review_queue (status, priority, created_at);

-- ---------------------------------------------------------------------
-- AUDIT_LOG: every decision, with the raw message. Append-only.
-- ---------------------------------------------------------------------
CREATE TABLE audit_log (
    audit_id     INTEGER PRIMARY KEY,
    event_time   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    actor        TEXT    NOT NULL,          -- 'AUTO' (the matcher), 'seed' or a user id
    action       TEXT    NOT NULL CHECK (action IN
        ('RECEIVED','DUPLICATE','CLEARED','REVIEW','IGNORED','REJECTED',
         'REVERSED','MANUAL_CLEAR','MANUAL_REJECT','REVERSAL_HANDLED',
         'RECORD_REVERSED','DIFFERENCE_EXPLAINED','RECON_IMPORTED','RECON_DIFFERENCE',
         'DEMO_RESET','LOGIN','LOGIN_FAILED','LOGOUT','PASSWORD_CHANGED','SEED')),
    bank         TEXT,
    txn_id       TEXT,
    col_no       TEXT,
    decision     TEXT    CHECK (decision IN ('CLEARED','REVIEW','IGNORED','NONE')),
    reason       TEXT,
    raw_message  TEXT,
    details      TEXT    CHECK (details IS NULL OR json_valid(details)),
    CONSTRAINT audit_txn_pair_ck CHECK (txn_id IS NULL OR bank IS NOT NULL)
) STRICT;

CREATE INDEX audit_txn_ix ON audit_log (bank, txn_id);
CREATE INDEX audit_col_ix ON audit_log (col_no);

CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'AUDIT_LOG is append-only');
END;

CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'AUDIT_LOG is append-only');
END;

-- ---------------------------------------------------------------------
-- USERS and SESSIONS for the finance review page
-- ---------------------------------------------------------------------
CREATE TABLE users (
    username       TEXT    PRIMARY KEY CHECK (username GLOB '[a-z][a-z0-9._-]*' AND length(username) <= 40),
    full_name      TEXT    NOT NULL,
    password_hash  TEXT    NOT NULL CHECK (password_hash GLOB 'scrypt$*'),  -- never a plain password
    role           TEXT    NOT NULL CHECK (role IN ('VIEWER','APPROVER')),
    active         INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    -- 1 = temporary password: the user must choose a new one before using any page
    must_change_password INTEGER NOT NULL DEFAULT 0 CHECK (must_change_password IN (0,1)),
    created_at     TEXT    NOT NULL
) STRICT;

CREATE TABLE sessions (
    token_hash   TEXT    PRIMARY KEY,         -- SHA-256 of the cookie value; the cookie itself is not stored
    username     TEXT    NOT NULL REFERENCES users (username),
    csrf_token   TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    expires_at   TEXT    NOT NULL
) STRICT;

-- ---------------------------------------------------------------------
-- RECONCILIATION: one run per imported bank statement (one bank account, one day)
-- ---------------------------------------------------------------------
CREATE TABLE recon_runs (
    run_id          INTEGER PRIMARY KEY,
    bank            TEXT    NOT NULL CHECK (bank IN ('ABL','UBL','HBL','JS','MEEZAN','BOK')),
    account_no      TEXT    NOT NULL,
    account_type    TEXT    NOT NULL CHECK (account_type IN ('CD','PLS')),
    statement_date  TEXT    NOT NULL CHECK (statement_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    file_name       TEXT    NOT NULL,
    file_sha256     TEXT    NOT NULL,
    imported_at     TEXT    NOT NULL,
    imported_by     TEXT    NOT NULL,
    lines_n         INTEGER NOT NULL,
    credits_n       INTEGER NOT NULL,
    credits_paisa   INTEGER NOT NULL CHECK (credits_paisa >= 0),   -- statement credit total
    matched_n       INTEGER NOT NULL,
    differences_n   INTEGER NOT NULL
) STRICT;

CREATE INDEX recon_runs_day_ix ON recon_runs (statement_date, bank, account_no);

CREATE TABLE recon_lines (
    line_id       INTEGER PRIMARY KEY,
    run_id        INTEGER NOT NULL REFERENCES recon_runs (run_id),
    line_no       INTEGER,                 -- NULL for a webhook txn missing from the statement
    txn_ref       TEXT    NOT NULL,
    value_date    TEXT,
    line_type     TEXT    NOT NULL CHECK (line_type IN ('CREDIT','CHEQUE_RETURNED','OTHER_DEBIT')),
    amount_paisa  INTEGER NOT NULL CHECK (amount_paisa > 0),  -- the statement's amount (or the webhook's)
    cheque_no     TEXT,
    description   TEXT,
    result        TEXT    NOT NULL CHECK (result IN ('MATCHED','MISSING_WEBHOOK','NOT_IN_STATEMENT',
                                                     'AMOUNT_MISMATCH','DETAIL_MISMATCH','NOT_CHECKED')),
    detail        TEXT
) STRICT;

CREATE INDEX recon_lines_run_ix ON recon_lines (run_id);
