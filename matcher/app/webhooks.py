"""POST /webhooks/{bank}: receive one bank notification and decide, statelessly.

Order of checks (nothing is read from Oracle until all pass):
  1. known bank          -> else 404
  2. body size           -> else 413
  3. secret configured, headers present, HMAC signature valid,
     timestamp within 5 minutes                      -> else 401
  4. payload understood by that bank's adapter       -> else 400
Every rejection is logged to the console and never reaches matching.

Then: find the account's REMIT_BANK_ACCT_USE_ID in BANK_ACCOUNTS, read the REMITTED and
CLEARED receipts on it with exactly that amount from Oracle EBS TEST (read-only), apply
the matching rules, and answer 200 with a "decision":
  would_clear      exactly one REMITTED receipt matches (shadow mode: nothing changed)
  cleared          write mode: cleared with ARP_CASHBOOK.clear, re-read as CLEARED, committed
  clear_failed     write mode: clearing failed and was rolled back (EBS unchanged)
  duplicate        the matching receipt is already CLEARED
  no_match / ambiguous   0 / 2+ receipts (candidate_ids listed); nothing changed
  reversal_needed  a returned cheque: never reversed here
  source_data_problem    a receipt couldn't be read safely; nothing decided
with cash_receipt_id, receipt_number and status_before / status_after.
Oracle unreachable -> 503, so the bank retries later.
Nothing is stored in a database: every request and decision is logged (console + daily log file).
DB_BACKEND=mysql (the hosted test environment, app/store.py) reads and clears test copies of
the receipts in its own MySQL database instead; this module works the same with either.
The caller gets only PUBLIC_FIELDS; the matching trace stays in the log.
"""

import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import adapters
from .config import BANK_SLUGS, MAX_BODY_BYTES, ConfigError, bank_secret
from .matching import match
from .models import BankTxn, SourceDataError
from .security import AuthError, verify
from .store import ERRORS as DB_ERRORS
from .store import LABEL as DB_LABEL
from .store import db

log = logging.getLogger("matcher.webhooks")
router = APIRouter()

_MAX_LOGGED_BODY = 500
# What the caller (the bank) gets back. Everything else (trace, account, amount, mode, EBS
# outputs) stays in the log only, so other receipts' ids never leave the server.
PUBLIC_FIELDS = ("decision", "cash_receipt_id", "receipt_number", "status_before", "status_after",
                 "candidate_ids", "reason", "txn_id")
# For these decisions the internal reason can hold Oracle error text or receipt data: the bank
# gets a fixed reason instead; the full one is in the log (and on the demo page).
PUBLIC_REASONS = {
    "clear_failed": "Clearing failed and was rolled back; EBS is unchanged. Finance will review.",
    "source_data_problem": "EBS receipts could not be read safely, so nothing was decided. "
                           "Finance will review.",
}


# In-process observers of each answered request (the demo page's session log). Called with
# (bank, body, http status, the answer the bank got, the full internal result or None).
# They never change the answer; an observer that fails is logged and ignored.
Listener = Callable[[str, bytes, int, dict[str, Any], dict[str, Any] | None], None]
listeners: list[Listener] = []


def _notify(bank: str, body: bytes, status: int, answer: dict[str, Any],
            full: dict[str, Any] | None) -> None:
    for fn in list(listeners):
        try:
            fn(bank, body, status, answer, full)
        except Exception:  # noqa: BLE001
            log.exception("A decision listener failed (the answer is not affected)")


def _rejected(status: int, bank: str, code: str, detail: str, body: bytes,
              client: str | None) -> tuple[int, dict[str, Any]]:
    log.warning("REJECTED bank=%r code=%s client=%s: %s | body=%r", bank[:20], code, client, detail,
                body[:_MAX_LOGGED_BODY].decode("utf-8", "replace"))
    return status, {"status": "rejected", "code": code, "detail": detail}


def _reject(status: int, bank: str, code: str, detail: str, body: bytes,
            client: str | None) -> JSONResponse:
    status, content = _rejected(status, bank, code, detail, body, client)
    return JSONResponse(status_code=status, content=content)


def _answer(txn: BankTxn, s: Any, use_id: int | None) -> dict[str, Any]:
    return {"decision": None, "cash_receipt_id": None, "receipt_number": None,
            "status_before": None, "status_after": None, "candidate_ids": [], "reason": "",
            "bank": txn.bank, "txn_id": txn.txn_id, "txn_type": txn.txn_type,
            "amount": str(txn.amount), "account_no": txn.account_no,
            "value_date": txn.value_date.isoformat() if txn.value_date else None,
            "remit_bank_acct_use_id": use_id, "mode": s.mode}


def decide(txn: BankTxn) -> dict[str, Any]:
    """Match one bank transaction against EBS (read-only) and, in write mode, clear it."""
    s = db.current_settings()
    use_id = s.use_id(txn.bank, txn.account_no)
    out = _answer(txn, s, use_id)
    with db.connection() as conn:
        try:
            receipts = [] if use_id is None else db.receipts_for(conn, s, use_id, txn.amount)
        except SourceDataError as exc:
            return {**out, "decision": "source_data_problem",
                    "reason": f"EBS receipts could not be read safely, so nothing was decided: {exc}"}
    out["receipts_read"] = [r.brief() for r in receipts]      # internal: never sent to the bank
    v = match(txn, receipts, use_id)
    out.update(decision=v.status, reason=v.reason,
               candidate_ids=[r.cash_receipt_id for r in v.candidates],
               trace=[{"step": name, "remaining": list(ids)} for name, ids in v.trace])
    one = v.receipt or (v.candidates[0] if len(v.candidates) == 1 else None)
    if one is not None:
        out.update(cash_receipt_id=one.cash_receipt_id, receipt_number=one.receipt_number,
                   status_before=one.status, status_after=one.status)
    if v.status != "match":
        return out
    if s.clear is None:
        out.update(decision="would_clear",
                   reason=f"{v.reason}. Shadow mode ({s.shadow_reason}): EBS not changed.")
        return out
    try:
        r = db.clear_in_ebs(v.receipt.cash_receipt_id, txn.value_date, v.receipt.amount)
        out.update(decision="cleared", status_before=r["status_before"],
                   status_after=r["status_after"], receipt_number=r["receipt_number"],
                   ebs={k: v_ for k, v_ in r.items() if k.startswith("p_")})
    except db.ClearError as exc:
        out.update(decision="clear_failed", reason=str(exc),
                   status_before=exc.details["status_before"], status_after=exc.details["status_after"])
    return out


def _handle(bank: str, body: bytes, timestamp: str | None, signature: str | None,
            client: str | None) -> JSONResponse:
    status, answer, full = _process(bank, body, timestamp, signature, client)
    _notify(bank, body, status, answer, full)
    return JSONResponse(status_code=status, content=answer)


def _process(bank: str, body: bytes, timestamp: str | None, signature: str | None,
             client: str | None) -> tuple[int, dict[str, Any], dict[str, Any] | None]:
    """(HTTP status, the answer for the bank, the full internal result if one was decided)."""
    try:
        verify(bank_secret(bank), timestamp, signature, body)
    except AuthError as exc:
        return (*_rejected(401, bank, exc.code, exc.detail, body, client), None)
    try:
        txn = adapters.to_bank_txn(bank, body)
    except adapters.PayloadError as exc:
        return (*_rejected(400, bank, "BAD_PAYLOAD", str(exc), body, client), None)

    log.info("RECEIVED %s %r %s %s to %r value_date=%s cheque=%r client=%s", txn.bank, txn.txn_id,
             txn.txn_type, txn.amount, txn.account_no, txn.value_date, txn.cheque_no, client)
    try:
        result = decide(txn)
    except (*DB_ERRORS, ConfigError) as exc:
        log.error("DATABASE UNAVAILABLE (%s) %s %r: %s", DB_LABEL, txn.bank, txn.txn_id, exc)
        return 503, {"status": "unavailable", "bank": txn.bank, "txn_id": txn.txn_id,
                     "detail": f"{DB_LABEL} could not be read; nothing was decided. "
                               "Retry later."}, None
    log.info("DECISION %s %r -> %s receipt=%s (%s -> %s) candidates=%s: %s", txn.bank, txn.txn_id,
             result.get("decision"), result.get("cash_receipt_id"), result.get("status_before"),
             result.get("status_after"), result.get("candidate_ids"), result.get("reason"))
    if result.get("trace"):
        log.info("TRACE %s %r use_id=%s mode=%s ebs=%s: %s", txn.bank, txn.txn_id,
                 result.get("remit_bank_acct_use_id"), result.get("mode"), result.get("ebs"),
                 " | ".join(f"{t['step']}: {t['remaining']}" for t in result["trace"]))
    answer = {k: result.get(k) for k in PUBLIC_FIELDS}
    if answer["decision"] in PUBLIC_REASONS:
        answer["reason"] = PUBLIC_REASONS[answer["decision"]]
    return 200, answer, result


async def _read_body(request: Request) -> bytes | None:
    """The body, or None as soon as it is over MAX_BODY_BYTES (never read further). Chunked
    bodies have no Content-Length, so the limit is enforced while reading, not only up front."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/webhooks/{bank_slug}")
async def receive(bank_slug: str, request: Request) -> JSONResponse:
    client = request.client.host if request.client else None

    bank = BANK_SLUGS.get(bank_slug.lower())
    body = await _read_body(request)
    if bank is None:
        return _reject(404, bank_slug, "UNKNOWN_BANK", f"Unknown bank {bank_slug[:20]!r}",
                       body or b"", client)
    if body is None:
        return _reject(413, bank, "TOO_LARGE", f"Body over {MAX_BODY_BYTES} bytes", b"", client)

    # Oracle work (and the wait for the clearing program) runs in a worker thread.
    return await run_in_threadpool(_handle, bank, body, request.headers.get("x-timestamp"),
                                   request.headers.get("x-signature"), client)
