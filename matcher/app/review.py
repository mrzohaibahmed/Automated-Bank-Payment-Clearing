"""Finance actions on review items. Each one is ONE all-or-nothing transaction.

Every action starts by *claiming* the item (UPDATE ... WHERE status = 'OPEN').
A double click, a resubmitted form, or two people acting at once: only the first
claim succeeds; the others change nothing and get ActionError("already resolved").
"""

from dataclasses import dataclass
from typing import Any

from . import db

MAX_COMMENT = 1000
RETURN_REASONS = ("CHEQUE_RETURNED_AFTER_CLEARING", "CHEQUE_RETURNED")
RECON_REASONS = ("RECON_MISSING_WEBHOOK", "RECON_NOT_IN_STATEMENT", "RECON_AMOUNT_MISMATCH",
                 "RECON_DETAIL_MISMATCH")


class ActionError(Exception):
    """The action was refused; nothing was changed. `status` is the HTTP status to use."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class User:
    username: str
    full_name: str
    role: str


def _comment(comment: str | None) -> str:
    text = (comment or "").strip()
    if not text:
        raise ActionError("A comment is required.")
    if len(text) > MAX_COMMENT:
        raise ActionError(f"Comment is too long (max {MAX_COMMENT} characters).")
    return text


def _require_approver(user: User) -> None:
    if user.role != "APPROVER":
        raise ActionError("Only an APPROVER can do this.", status=403)


def _claim(conn, review_id: int, user: User, resolution: str, note: str,
           col_no: str | None = None) -> dict[str, Any]:
    """Claim the item first, so a second submit stops here. Returns the item."""
    at = db.now_utc()
    if db.claim_review(conn, review_id, resolution=resolution, resolved_by=user.username,
                       resolved_at=at, note=note, resolved_col_no=col_no) != 1:
        item = db.get_review(conn, review_id)
        if item is None:
            raise ActionError("No such review item.", status=404)
        raise ActionError(f"Already resolved by {item['resolved_by']} at {item['resolved_at']} "
                          f"({item['resolution']}). Nothing was changed.", status=409)
    return db.get_review(conn, review_id)


def actions_allowed(item: dict[str, Any]) -> dict[str, bool]:
    """Which buttons make sense for this item (the server re-checks on submit).

    item needs: status, txn_type, match_status, reason_code, col_no, col_status.
    """
    is_open = item["status"] == "OPEN"
    is_return = item["txn_type"] == "CHEQUE_RETURNED"
    code = item["reason_code"]
    is_recon = code in RECON_REASONS
    return {
        # A statement credit the webhook never sent can be cleared, with the same rules
        # as any manual clear. Other reconciliation differences can't clear anything.
        "clear": (is_open and not is_return and item["match_status"] != "CLEARED"
                  and (not is_recon or code == "RECON_MISSING_WEBHOOK")),
        "reject": is_open and (not is_recon or code == "RECON_MISSING_WEBHOOK"),
        "explain": is_open and is_recon,
        "reversal": is_open and is_return and code in RETURN_REASONS and item["col_no"] is not None,
        # Recording the Oracle reversal is allowed even after the item is resolved:
        # the reversal in Oracle often happens later.
        "record_reversed": (item["col_no"] is not None
                            and item.get("col_status") in ("CLEARED", "REMITTED")
                            and (code in RETURN_REASONS
                                 or (is_recon and item.get("col_status") == "CLEARED"))),
    }


def _ref(reference: str | None) -> str:
    text = (reference or "").strip()
    if not text:
        raise ActionError("The Oracle reversal reference is required.")
    if len(text) > 60 or not all(ch.isalnum() or ch in "-_/. " for ch in text):
        raise ActionError("The Oracle reversal reference must be up to 60 letters, digits, "
                          "spaces or - _ / . characters.")
    return text


def clear_against(review_id: int, col_no: str, comment: str, user: User) -> str:
    """Clear the item's bank credit against one REMITTED record, chosen by a person."""
    _require_approver(user)
    note = _comment(comment)
    col_no = (col_no or "").strip()
    if not col_no:
        raise ActionError("Pick the record to clear against.")
    conn = db.connect()
    try:
        with db.transaction(conn):
            item = _claim(conn, review_id, user, "CLEARED_MANUALLY", note, col_no)
            if not actions_allowed({**item, "status": "OPEN"})["clear"]:
                raise ActionError("This item can't be cleared (returned cheque, or its bank "
                                  "transaction already cleared a record).", status=409)
            allowed = {c["col_no"] for c in db.manual_candidates(
                conn, item["bank"], item["account_no"], item["account_type"], item["amount"])}
            if col_no not in allowed:
                raise ActionError(f"{col_no} is not a REMITTED record on this account with exactly "
                                  f"this amount ({item['amount']:,}). Nothing was changed.", status=409)
            if db.clear_collection(conn, col_no, item["bank"], item["txn_id"],
                                   cleared_by=user.username, cleared_at=db.now_utc()) != 1:
                raise ActionError(f"{col_no} is no longer REMITTED. Nothing was changed.", status=409)
            db.set_bank_txn_match(conn, item["bank"], item["txn_id"], "CLEARED",
                                  f"Cleared manually against {col_no} by {user.username}")
            db.add_audit(conn, actor=user.username, action="MANUAL_CLEAR", bank=item["bank"],
                         txn_id=item["txn_id"], col_no=col_no, decision="CLEARED", reason=note,
                         raw_message=item["raw_payload"],
                         details={"review_id": review_id, "engine_reason": item["reason_code"],
                                  "engine_candidates": item["candidate_cols"]})
        return f"{col_no} cleared against {item['bank']} {item['txn_id']}."
    finally:
        conn.close()


def reject_not_ours(review_id: int, comment: str, user: User) -> str:
    """Close the item without clearing anything (e.g. the credit isn't a dealer payment)."""
    _require_approver(user)
    note = _comment(comment)
    conn = db.connect()
    try:
        with db.transaction(conn):
            item = _claim(conn, review_id, user, "REJECTED_NOT_OURS", note)
            if item["match_status"] != "CLEARED":
                db.set_bank_txn_match(conn, item["bank"], item["txn_id"], "IGNORED",
                                      f"Rejected / not ours by {user.username}")
            db.add_audit(conn, actor=user.username, action="MANUAL_REJECT", bank=item["bank"],
                         txn_id=item["txn_id"], col_no=item["col_no"], decision="IGNORED",
                         reason=note, raw_message=item["raw_payload"],
                         details={"review_id": review_id, "engine_reason": item["reason_code"]})
        return "Item closed as rejected / not ours. Nothing was cleared."
    finally:
        conn.close()


def reversal_handled(review_id: int, comment: str, user: User) -> str:
    """For a returned cheque: resolve the item with a comment. The record's status is
    NOT changed; that needs "Record reversed in Oracle" with the Oracle reference."""
    _require_approver(user)
    note = _comment(comment)
    conn = db.connect()
    try:
        with db.transaction(conn):
            item = _claim(conn, review_id, user, "REVERSAL_HANDLED", note)
            if not actions_allowed({**item, "status": "OPEN"})["reversal"]:
                raise ActionError("Only a returned-cheque item linked to one record can be "
                                  "marked as reversal handled.", status=409)
            db.add_audit(conn, actor=user.username, action="REVERSAL_HANDLED", bank=item["bank"],
                         txn_id=item["txn_id"], col_no=item["col_no"], decision="NONE", reason=note,
                         raw_message=item["raw_payload"],
                         details={"review_id": review_id, "record_status": item["col_status"]})
        if item["col_status"] == "REVERSED":
            return f"Review item closed. {item['col_no']} is already REVERSED in the system."
        return (f"Review item closed. {item['col_no']} is still {item['col_status']}: use "
                f"\"Record reversed in Oracle\" once the reversal is done in Oracle.")
    finally:
        conn.close()


def record_reversed(review_id: int, reversal_ref: str, comment: str, user: User) -> str:
    """The reversal was done in Oracle: mark the item's record REVERSED, with the
    Oracle reference. Works whether the review item is open or resolved, and leaves
    the item as it is. A second submit finds the record already REVERSED and stops."""
    _require_approver(user)
    note = _comment(comment)
    ref = _ref(reversal_ref)
    conn = db.connect()
    try:
        with db.transaction(conn):
            item = db.get_review(conn, review_id)
            if item is None:
                raise ActionError("No such review item.", status=404)
            col_no = item["col_no"]
            if col_no is None:
                raise ActionError("This item is not linked to a record.", status=409)
            before = db.get_collection(conn, col_no)
            if before["status"] == "REVERSED":
                raise ActionError(f"{col_no} is already REVERSED (by {before['reversed_by']}, "
                                  f"Oracle ref {before['reversal_ref']}). Nothing was changed.",
                                  status=409)
            if not actions_allowed(item)["record_reversed"]:
                raise ActionError(f"{col_no} can't be reversed from this item.", status=409)
            if db.record_reversal(conn, col_no, reversed_by=user.username,
                                  reversed_at=db.now_utc(), reversal_ref=ref) != 1:
                raise ActionError(f"{col_no} changed meanwhile. Nothing was changed.", status=409)
            db.add_audit(conn, actor=user.username, action="RECORD_REVERSED", bank=item["bank"],
                         txn_id=item["txn_id"], col_no=col_no, decision="NONE", reason=note,
                         details={"review_id": review_id, "oracle_reversal_ref": ref,
                                  "status_before": before["status"], "status_after": "REVERSED"})
        return f"{col_no} is now REVERSED (was {before['status']}), Oracle ref {ref}."
    finally:
        conn.close()


def explain_difference(review_id: int, comment: str, user: User) -> str:
    """Close a reconciliation difference with an explanation. Changes nothing else."""
    _require_approver(user)
    note = _comment(comment)
    conn = db.connect()
    try:
        with db.transaction(conn):
            item = _claim(conn, review_id, user, "DIFFERENCE_EXPLAINED", note)
            if item["reason_code"] not in RECON_REASONS:
                raise ActionError("Only a reconciliation difference can be closed this way.",
                                  status=409)
            db.add_audit(conn, actor=user.username, action="DIFFERENCE_EXPLAINED", bank=item["bank"],
                         txn_id=item["txn_id"], col_no=item["col_no"], decision="NONE", reason=note,
                         details={"review_id": review_id, "difference": item["reason_code"]})
        return "Difference closed with your explanation. Nothing else was changed."
    finally:
        conn.close()
