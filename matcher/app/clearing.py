"""Process one bank transaction end to end, in ONE database transaction.

  duplicate check -> store txn + audit RECEIVED -> decide (pure engine)
  -> CLEAR (update record, audit) or REVIEW (queue item, audit) -> commit

If anything fails, everything for this transaction is rolled back:
no half-cleared record, no bank txn without its decision.

The database is `store`: db.py (SQLite) or db_oracle.py (EBS TEST). A store
with SHADOW_MODE = True never clears: a unique match is recorded as
WOULD_CLEAR in its DECISIONS table and the record is left as it is.
"""

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date

from . import db, store as stores
from .matching import decide
from .models import BankTxn, ClearFailed, ClearOutcome, Decision, SourceDataError
from .workdays import DEFAULT_HOLIDAYS

ACTOR = "AUTO"


@dataclass(frozen=True)
class Result:
    outcome: str              # 'CLEARED', 'WOULD_CLEAR' (shadow mode), 'REVIEW' or 'DUPLICATE'
    reason_code: str
    reason_detail: str
    col_no: str | None = None
    priority: str | None = None
    ebs: dict | None = None   # Oracle write mode: receipt and EBS status before/after the clear


def _same_content(stored: dict, txn: BankTxn) -> bool:
    return (stored["account_no"] == txn.account_no
            and stored["account_type"] == txn.account_type
            and stored["amount"] == txn.amount
            and stored["txn_type"] == txn.txn_type
            and stored["cheque_no"] == txn.cheque_no
            and stored["value_date"] == txn.value_date)


def _txn_json(txn: BankTxn) -> str:
    return json.dumps(asdict(txn), default=str)


def process_with_retry(txn: BankTxn, connect=None, attempts: int = 3,
                       holidays: Iterable[date] = DEFAULT_HOLIDAYS, store=None) -> Result:
    """Process on a fresh connection, retrying if a concurrent request got in the way.

    Example: a bank retries while the first delivery is still being processed.
    The second attempt then finds the first one committed and returns DUPLICATE.
    Each attempt is a full, separate transaction, so a retry can't double-apply.
    """
    store = store or stores.current()
    connect = connect or store.connect
    last: Exception | None = None
    for _ in range(attempts):
        conn = connect()
        try:
            return process_bank_txn(conn, txn, holidays, store=store)
        except store.RETRYABLE_ERRORS as exc:
            last = exc
        finally:
            conn.close()
    raise last  # type: ignore[misc]


def process_bank_txn(conn, txn: BankTxn, holidays: Iterable[date] = DEFAULT_HOLIDAYS,
                     store=db) -> Result:
    db = store                        # the rest of this function reads db.* from the chosen store
    shadow = store.shadow_mode()
    keeps_decisions = hasattr(store, "record_decision")    # the Oracle backend's DECISIONS table
    with db.transaction(conn):
        now = db.now_utc()

        # 1. Same (bank, txn_id) already received?
        stored = db.get_bank_txn(conn, txn.bank, txn.txn_id)
        if stored is not None:
            if _same_content(stored, txn):
                detail = "Same (bank, txn_id) already received with the same content; ignored"
                db.add_audit(conn, actor=ACTOR, action="DUPLICATE", bank=txn.bank, txn_id=txn.txn_id,
                             decision="IGNORED", reason=detail, raw_message=txn.raw_payload,
                             event_time=now)
                return Result("DUPLICATE", "DUPLICATE", detail)
            detail = ("Same (bank, txn_id) already received with DIFFERENT content; "
                      "not processed. Check with the bank.")
            db.add_review(conn, bank=txn.bank, txn_id=txn.txn_id, priority="HIGH",
                          reason_code="DUPLICATE_DIFFERENT_CONTENT",
                          reason_detail=detail + f" New message: {_txn_json(txn)}",
                          candidates=(), created_at=now)
            db.add_audit(conn, actor=ACTOR, action="DUPLICATE", bank=txn.bank, txn_id=txn.txn_id,
                         decision="REVIEW", reason=detail, raw_message=txn.raw_payload,
                         event_time=now)
            return Result("DUPLICATE", "DUPLICATE_DIFFERENT_CONTENT", detail, priority="HIGH")

        # 2. Store it, with the raw message
        db.insert_bank_txn(conn, txn, received_at=now)
        db.add_audit(conn, actor=ACTOR, action="RECEIVED", bank=txn.bank, txn_id=txn.txn_id,
                     decision="NONE", reason=f"{txn.txn_type} {txn.amount} to {txn.account_no}",
                     raw_message=txn.raw_payload, event_time=now)

        # 3. Decide (pure function)
        try:
            records = db.collections_for_account(conn, txn.bank, txn.account_no)
        except SourceDataError as exc:
            # Never decide on partial data: a skipped record could make another look unique
            decision = Decision("REVIEW", "SOURCE_DATA_PROBLEM",
                                f"Collection records could not be read safely: {exc}",
                                priority="HIGH")
        else:
            decision = decide(txn, records, holidays)
        details = {"candidates": list(decision.candidates),
                   "trace": [{"step": s, "remaining": list(r)} for s, r in decision.trace]}

        # 4a. Shadow mode: record what would happen, change nothing in the source system
        if decision.outcome == "CLEAR" and shadow:
            db.record_decision(conn, bank=txn.bank, txn_id=txn.txn_id, outcome="WOULD_CLEAR",
                               amount=txn.amount, reason_code=decision.reason_code,
                               reason_detail=decision.reason_detail,
                               candidates=decision.candidates, col_no=decision.col_no,
                               decided_at=now)
            db.set_bank_txn_match(conn, txn.bank, txn.txn_id, "WOULD_CLEAR", decision.reason_detail)
            db.add_audit(conn, actor=ACTOR, action="WOULD_CLEAR", bank=txn.bank, txn_id=txn.txn_id,
                         col_no=decision.col_no, decision="WOULD_CLEAR",
                         reason=f"Shadow mode, EBS not changed. {decision.reason_detail}",
                         raw_message=txn.raw_payload, details=details, event_time=now)
            return Result("WOULD_CLEAR", decision.reason_code, decision.reason_detail,
                          col_no=decision.col_no)

        # 4b. Clear (in the same transaction as our rows: they commit together or not at all)
        ebs = None
        if decision.outcome == "CLEAR":
            try:
                out = db.clear_collection(conn, decision.col_no, txn.bank, txn.txn_id,
                                          cleared_by=ACTOR, cleared_at=now,
                                          value_date=txn.value_date, amount=txn.amount)
            except ClearFailed as exc:
                # The backend already undid its changes in EBS; keep the bank txn, flag it
                out, failure = None, str(exc)
            else:
                failure = None
            if isinstance(out, ClearOutcome):
                changed, ebs = out.changed, out.ebs or None
            else:
                changed = out
            if changed == 1:
                if ebs:
                    details["ebs"] = ebs
                if keeps_decisions:
                    db.record_decision(conn, bank=txn.bank, txn_id=txn.txn_id, outcome="CLEARED",
                                       amount=txn.amount, reason_code=decision.reason_code,
                                       reason_detail=decision.reason_detail,
                                       candidates=decision.candidates, col_no=decision.col_no,
                                       decided_at=now, ebs=ebs)
                db.set_bank_txn_match(conn, txn.bank, txn.txn_id, "CLEARED", decision.reason_detail)
                db.add_audit(conn, actor=ACTOR, action="CLEARED", bank=txn.bank, txn_id=txn.txn_id,
                             col_no=decision.col_no, decision="CLEARED",
                             reason=decision.reason_detail, raw_message=txn.raw_payload,
                             details=details, event_time=now)
                return Result("CLEARED", decision.reason_code, decision.reason_detail,
                              col_no=decision.col_no, ebs=ebs)
            col_no = decision.col_no
            if failure is not None:
                code, detail, priority = "EBS_CLEAR_FAILED", failure, "HIGH"
            else:
                # The record stopped being REMITTED between reading and writing.
                now_status = f" (now {ebs['status_after']})" if ebs else ""
                code, detail, priority = ("RECORD_CHANGED_DURING_MATCH",
                                          f"{decision.col_no} was no longer REMITTED when clearing"
                                          f"{now_status}", "NORMAL")
        else:
            code, detail, priority = decision.reason_code, decision.reason_detail, decision.priority
            col_no = decision.col_no

        # 4c. Review
        if keeps_decisions:
            db.record_decision(conn, bank=txn.bank, txn_id=txn.txn_id, outcome="REVIEW",
                               amount=txn.amount, reason_code=code, reason_detail=detail,
                               candidates=decision.candidates, col_no=col_no, decided_at=now,
                               ebs=ebs)
        db.add_review(conn, bank=txn.bank, txn_id=txn.txn_id, priority=priority, reason_code=code,
                      reason_detail=detail, candidates=decision.candidates, col_no=col_no,
                      created_at=now)
        db.set_bank_txn_match(conn, txn.bank, txn.txn_id, "REVIEW", f"{code}: {detail}")
        db.add_audit(conn, actor=ACTOR, action="REVIEW", bank=txn.bank, txn_id=txn.txn_id,
                     col_no=col_no, decision="REVIEW", reason=f"{code}: {detail}",
                     raw_message=txn.raw_payload, details=details, event_time=now)
        return Result("REVIEW", code, detail, col_no=col_no, priority=priority, ebs=ebs)
