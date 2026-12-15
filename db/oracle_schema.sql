-- =====================================================================
-- Automatic Payment Clearing - our own tables on the Oracle EBS TEST database
--
-- Run as OUR test user (never APPS, SYS or SYSTEM), in that user's own schema:
--   python -m app.manage create-oracle-schema
-- or run this file in SQL*Plus / SQL Developer (F5, "Run Script").
-- Every statement ends with a "/" line, so both ways read it the same.
--
-- Nothing here changes EBS. EBS receipts are identified by CASH_RECEIPT_ID.
-- Shadow mode: a unique match is stored in DECISIONS as WOULD_CLEAR and EBS is
-- left as it is. Write mode (ALLOW_EBS_WRITE=true): the receipt is cleared in
-- EBS and DECISIONS records CLEARED with the EBS status before and after.
--
-- Needs Oracle 12.1.0.2 or later (identity columns, IS JSON).
-- Money: NUMBER(14,2) rupees; the matcher only ever passes Decimal values.
-- =====================================================================

-- ---------------------------------------------------------------------
-- BANK_TXNS: every bank message received. Key = (bank, txn_id).
-- ---------------------------------------------------------------------
CREATE TABLE bank_txns (
    id            NUMBER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    txn_id        VARCHAR2(100)  NOT NULL,
    bank          VARCHAR2(10)   NOT NULL CONSTRAINT bt_bank_ck CHECK (bank IN ('ABL','UBL','HBL','JS','MEEZAN','BOK')),
    account_no    VARCHAR2(40)   NOT NULL,
    account_type  VARCHAR2(3)    CONSTRAINT bt_acct_type_ck CHECK (account_type IN ('CD','PLS')),
    amount        NUMBER(14,2)   NOT NULL CONSTRAINT bt_amount_ck CHECK (amount > 0),
    currency      VARCHAR2(3)    DEFAULT 'PKR' NOT NULL,
    txn_type      VARCHAR2(20)   NOT NULL CONSTRAINT bt_txn_type_ck CHECK (txn_type IN ('CREDIT','CHEQUE_RETURNED')),
    cheque_no     VARCHAR2(40),
    drawee_bank   VARCHAR2(100),
    value_date    DATE,
    txn_time      VARCHAR2(40),
    narration     VARCHAR2(400),
    raw_payload   CLOB           NOT NULL,
    received_at   TIMESTAMP WITH TIME ZONE NOT NULL,
    match_status  VARCHAR2(12)   CONSTRAINT bt_match_ck CHECK (match_status IN ('WOULD_CLEAR','CLEARED','REVIEW','IGNORED')),
    match_reason  VARCHAR2(1000),
    source        VARCHAR2(10)   DEFAULT 'WEBHOOK' NOT NULL CONSTRAINT bt_source_ck CHECK (source IN ('WEBHOOK','STATEMENT')),
    CONSTRAINT bank_txns_bank_txn_uk UNIQUE (bank, txn_id)
)
/

CREATE INDEX bank_txns_day_ix ON bank_txns (bank, account_no, value_date)
/

-- ---------------------------------------------------------------------
-- DECISIONS: what the matcher decided for each bank txn, in either mode.
-- ---------------------------------------------------------------------
CREATE TABLE decisions (
    decision_id     NUMBER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bank            VARCHAR2(10)   NOT NULL,
    txn_id          VARCHAR2(100)  NOT NULL,
    mode_name       VARCHAR2(10)   NOT NULL CONSTRAINT dec_mode_ck CHECK (mode_name IN ('SHADOW','WRITE')),
    outcome         VARCHAR2(12)   NOT NULL CONSTRAINT dec_outcome_ck CHECK (outcome IN ('WOULD_CLEAR','CLEARED','REVIEW')),
    cash_receipt_id NUMBER,                       -- the EBS receipt cleared / concerned
    amount          NUMBER(14,2)   NOT NULL,
    reason_code     VARCHAR2(60)   NOT NULL,
    reason_detail   VARCHAR2(1000),
    candidate_ids   CLOB           DEFAULT '[]' NOT NULL CONSTRAINT dec_cands_json_ck CHECK (candidate_ids IS JSON),
    ebs_status_before VARCHAR2(30),               -- write mode: re-read from EBS around the clear
    ebs_status_after  VARCHAR2(30),
    decided_at      TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT dec_txn_fk FOREIGN KEY (bank, txn_id) REFERENCES bank_txns (bank, txn_id),
    CONSTRAINT dec_clear_ck CHECK (outcome = 'REVIEW' OR cash_receipt_id IS NOT NULL),
    CONSTRAINT dec_cleared_ck CHECK (outcome <> 'CLEARED'
        OR (mode_name = 'WRITE' AND ebs_status_before = 'REMITTED' AND ebs_status_after = 'CLEARED'))
)
/

-- One decision per bank txn
CREATE UNIQUE INDEX dec_txn_uk ON decisions (bank, txn_id)
/

-- A receipt can be cleared (or "would clear") by at most one bank txn
CREATE UNIQUE INDEX dec_receipt_clear_uk ON decisions
    (CASE WHEN outcome IN ('WOULD_CLEAR','CLEARED') THEN outcome || ':' || cash_receipt_id END)
/

-- ---------------------------------------------------------------------
-- REVIEW_QUEUE: transactions a person must look at
-- ---------------------------------------------------------------------
CREATE TABLE review_queue (
    review_id        NUMBER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bank             VARCHAR2(10)   NOT NULL,
    txn_id           VARCHAR2(100)  NOT NULL,
    priority         VARCHAR2(6)    DEFAULT 'NORMAL' NOT NULL CONSTRAINT rq_priority_ck CHECK (priority IN ('HIGH','NORMAL')),
    reason_code      VARCHAR2(60)   NOT NULL,
    reason_detail    VARCHAR2(2000),
    candidate_ids    CLOB           DEFAULT '[]' NOT NULL CONSTRAINT rq_cands_json_ck CHECK (candidate_ids IS JSON),
    cash_receipt_id  NUMBER,                       -- the EBS receipt concerned, if known
    status           VARCHAR2(8)    DEFAULT 'OPEN' NOT NULL CONSTRAINT rq_status_ck CHECK (status IN ('OPEN','RESOLVED')),
    created_at       TIMESTAMP WITH TIME ZONE NOT NULL,
    resolved_at      TIMESTAMP WITH TIME ZONE,
    resolved_by      VARCHAR2(40),
    resolved_cash_receipt_id NUMBER,
    resolution       VARCHAR2(30)   CONSTRAINT rq_resolution_ck CHECK (resolution IN
                         ('CLEARED_MANUALLY','REJECTED_NOT_OURS','REVERSAL_HANDLED','DIFFERENCE_EXPLAINED')),
    resolution_note  VARCHAR2(1000),
    CONSTRAINT rq_txn_fk FOREIGN KEY (bank, txn_id) REFERENCES bank_txns (bank, txn_id),
    CONSTRAINT rq_resolved_ck CHECK (status = 'OPEN'
        OR (resolved_at IS NOT NULL AND resolved_by IS NOT NULL AND resolution IS NOT NULL
            AND resolution_note IS NOT NULL)),
    CONSTRAINT rq_open_ck CHECK (status = 'RESOLVED'
        OR (resolved_at IS NULL AND resolved_by IS NULL AND resolution IS NULL))
)
/

CREATE INDEX rq_open_ix ON review_queue (status, priority, created_at)
/

-- ---------------------------------------------------------------------
-- AUDIT_LOG: every decision, with the raw message. Append-only.
-- ---------------------------------------------------------------------
CREATE TABLE audit_log (
    audit_id     NUMBER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_time   TIMESTAMP WITH TIME ZONE NOT NULL,
    actor        VARCHAR2(40)   NOT NULL,
    action       VARCHAR2(30)   NOT NULL CONSTRAINT audit_action_ck CHECK (action IN
        ('RECEIVED','DUPLICATE','CLEARED','WOULD_CLEAR','REVIEW','IGNORED','REJECTED',
         'REVERSED','MANUAL_CLEAR','MANUAL_REJECT','REVERSAL_HANDLED',
         'RECORD_REVERSED','DIFFERENCE_EXPLAINED','RECON_IMPORTED','RECON_DIFFERENCE',
         'LOGIN','LOGIN_FAILED','LOGOUT','PASSWORD_CHANGED')),
    bank         VARCHAR2(20),
    txn_id       VARCHAR2(100),
    cash_receipt_id NUMBER,
    decision     VARCHAR2(12)   CONSTRAINT audit_decision_ck CHECK (decision IN ('CLEARED','WOULD_CLEAR','REVIEW','IGNORED','NONE')),
    reason       VARCHAR2(2000),
    raw_message  CLOB,
    details      CLOB           CONSTRAINT audit_details_json_ck CHECK (details IS JSON),
    CONSTRAINT audit_txn_pair_ck CHECK (txn_id IS NULL OR bank IS NOT NULL)
)
/

CREATE INDEX audit_txn_ix ON audit_log (bank, txn_id)
/

CREATE INDEX audit_receipt_ix ON audit_log (cash_receipt_id)
/

CREATE OR REPLACE TRIGGER audit_log_append_only
BEFORE UPDATE OR DELETE ON audit_log
BEGIN
    RAISE_APPLICATION_ERROR(-20001, 'AUDIT_LOG is append-only');
END;
/
