"""Process one bank transaction end to end, in ONE database transaction.

  duplicate check -> store txn + audit RECEIVED -> decide (pure engine)
  -> CLEAR (update record, audit) or REVIEW (queue item, audit) -> commit

If anything fails, everything for this transaction is rolled back:
no half-cleared record, no bank txn without its decision.
"""

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date

from . import db
from .matching import decide
from .models import BankTxn
from .workdays import DEFAULT_HOLIDAYS

ACTOR = "AUTO"


@dataclass(frozen=True)
class Result:
    outcome: str              # 'CLEARED', 'REVIEW' or 'DUPLICATE'
    reason_code: str
    reason_detail: str
    col_no: str | None = None
    priority: str | None = None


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
                       holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> Result:
    """Process on a fresh connection, retrying if a concurrent request got in the way.

    Example: a bank retries while the first delivery is still being processed.
    The second attempt then finds the first one committed and returns DUPLICATE.
    Each attempt is a full, separate transaction, so a retry can't double-apply.
    """
    connect = connect or db.connect
    last: Exception | None = None
    for _ in range(attempts):
        conn = connect()
        try:
            return process_bank_txn(conn, txn, holidays)
        except db.RETRYABLE_ERRORS as exc:
            last = exc
        finally:
            conn.close()
    raise last  # type: ignore[misc]


def process_bank_txn(conn, txn: BankTxn, holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> Result:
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
        records = db.collections_for_account(conn, txn.bank, txn.account_no)
        decision = decide(txn, records, holidays)
        details = {"candidates": list(decision.candidates),
                   "trace": [{"step": s, "remaining": list(r)} for s, r in decision.trace]}

        # 4a. Clear
        if decision.outcome == "CLEAR":
            changed = db.clear_collection(conn, decision.col_no, txn.bank, txn.txn_id,
                                          cleared_by=ACTOR, cleared_at=now)
            if changed == 1:
                db.set_bank_txn_match(conn, txn.bank, txn.txn_id, "CLEARED", decision.reason_detail)
                db.add_audit(conn, actor=ACTOR, action="CLEARED", bank=txn.bank, txn_id=txn.txn_id,
                             col_no=decision.col_no, decision="CLEARED",
                             reason=decision.reason_detail, raw_message=txn.raw_payload,
                             details=details, event_time=now)
                return Result("CLEARED", decision.reason_code, decision.reason_detail,
                              col_no=decision.col_no)
            # The record stopped being REMITTED between reading and writing.
            code, detail, priority = ("RECORD_CHANGED_DURING_MATCH",
                                      f"{decision.col_no} was no longer REMITTED when clearing",
                                      "NORMAL")
            col_no = decision.col_no
        else:
            code, detail, priority = decision.reason_code, decision.reason_detail, decision.priority
            col_no = decision.col_no

        # 4b. Review
        db.add_review(conn, bank=txn.bank, txn_id=txn.txn_id, priority=priority, reason_code=code,
                      reason_detail=detail, candidates=decision.candidates, col_no=col_no,
                      created_at=now)
        db.set_bank_txn_match(conn, txn.bank, txn.txn_id, "REVIEW", f"{code}: {detail}")
        db.add_audit(conn, actor=ACTOR, action="REVIEW", bank=txn.bank, txn_id=txn.txn_id,
                     col_no=col_no, decision="REVIEW", reason=f"{code}: {detail}",
                     raw_message=txn.raw_payload, details=details, event_time=now)
        return Result("REVIEW", code, detail, col_no=col_no, priority=priority)
