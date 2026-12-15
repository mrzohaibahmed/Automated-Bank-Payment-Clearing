"""POST /webhooks/{bank}: receive one bank notification and decide, statelessly.

Order of checks (nothing is read from Oracle until all pass):
  1. known bank          -> else 404
  2. body size           -> else 413
  3. secret configured, headers present, HMAC signature valid,
     timestamp within 5 minutes                      -> else 401
  4. payload understood by that bank's adapter       -> else 400
Every rejection is logged to the console and never reaches matching.

Then: find the account's REMIT_BANK_ACCT_USE_ID in BANK_ACCOUNTS, read the REMITTED and
CLEARED receipts on it with exactly that amount from Oracle EBS TEST, apply the
matching rules, and answer 200 with one of:
  would_clear      exactly one REMITTED receipt matches (shadow mode: nothing changed)
  cleared          write mode: the clearing program ran and the receipt is now CLEARED
  clear_failed     write mode: the program could not run or the receipt is not CLEARED
  duplicate        the matching receipt is already CLEARED
  reversal_needed  a returned cheque: never reversed here; candidates listed for finance
  no_match / ambiguous / source_data_problem: nothing changed
Oracle unreachable -> 503, so the bank retries later.
Nothing is stored anywhere: every request and decision is logged to the console only.
"""

import logging
from typing import Any

import oracledb
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import adapters, db
from .config import BANK_SLUGS, MAX_BODY_BYTES, ConfigError, bank_secret
from .matching import match
from .models import BankTxn, SourceDataError
from .security import AuthError, verify

log = logging.getLogger("matcher.webhooks")
router = APIRouter()

_MAX_LOGGED_BODY = 500


def _reject(status: int, bank: str, code: str, detail: str, body: bytes,
            client: str | None) -> JSONResponse:
    log.warning("REJECTED bank=%s code=%s client=%s: %s | body=%r", bank[:20], code, client, detail,
                body[:_MAX_LOGGED_BODY].decode("utf-8", "replace"))
    return JSONResponse(status_code=status,
                        content={"status": "rejected", "code": code, "detail": detail})


def decide(txn: BankTxn) -> dict[str, Any]:
    """Match one bank transaction against EBS and, in write mode, clear it."""
    s = db.current_settings()
    out: dict[str, Any] = {"bank": txn.bank, "txn_id": txn.txn_id, "txn_type": txn.txn_type,
                           "amount": str(txn.amount), "account_no": txn.account_no,
                           "value_date": txn.value_date.isoformat() if txn.value_date else None,
                           "mode": "WRITE" if s.allow_write else "SHADOW"}
    use_id = s.use_id(txn.bank, txn.account_no)
    out["remit_bank_acct_use_id"] = use_id
    with db.connection() as conn:
        try:
            receipts = [] if use_id is None else db.receipts_for(conn, s, use_id, txn.amount)
        except SourceDataError as exc:
            return {**out, "status": "source_data_problem",
                    "reason": f"EBS receipts could not be read safely, so nothing was decided: {exc}"}
        v = match(txn, receipts, use_id)
        out.update(status=v.status, reason=v.reason,
                   candidates=[r.brief() for r in v.candidates],
                   trace=[{"step": name, "remaining": list(ids)} for name, ids in v.trace])
        if v.status != "match":
            return out
        out["receipt"] = v.receipt.brief()
        if not s.allow_write:
            out.update(status="would_clear", reason=v.reason + ". Shadow mode: EBS not changed.")
            return out
        try:
            out["ebs"] = db.clear_receipt(conn, s, v.receipt, txn)
            out["status"] = "cleared"
        except db.ClearError as exc:
            out.update(status="clear_failed", reason=str(exc), ebs=exc.details)
        except oracledb.Error as exc:
            out.update(status="clear_failed", reason=f"Oracle error while clearing: {exc}",
                       ebs={"cash_receipt_id": v.receipt.cash_receipt_id})
    return out


def _handle(bank: str, body: bytes, timestamp: str | None, signature: str | None,
            client: str | None) -> JSONResponse:
    try:
        verify(bank_secret(bank), timestamp, signature, body)
    except AuthError as exc:
        return _reject(401, bank, exc.code, exc.detail, body, client)
    try:
        txn = adapters.to_bank_txn(bank, body)
    except adapters.PayloadError as exc:
        return _reject(400, bank, "BAD_PAYLOAD", str(exc), body, client)

    log.info("RECEIVED %s %s %s %s to %s value_date=%s cheque=%s client=%s", txn.bank, txn.txn_id,
             txn.txn_type, txn.amount, txn.account_no, txn.value_date, txn.cheque_no, client)
    try:
        result = decide(txn)
    except (oracledb.Error, ConfigError) as exc:
        log.error("ORACLE UNAVAILABLE %s %s: %s", txn.bank, txn.txn_id, exc)
        return JSONResponse(status_code=503, content={
            "status": "unavailable", "bank": txn.bank, "txn_id": txn.txn_id,
            "detail": "Oracle EBS TEST could not be read; nothing was decided. Retry later."})
    log.info("DECISION %s %s -> %s: %s%s", txn.bank, txn.txn_id, result["status"], result["reason"],
             f" | ebs={result['ebs']}" if "ebs" in result else "")
    return JSONResponse(status_code=200, content=result)


@router.post("/webhooks/{bank_slug}")
async def receive(bank_slug: str, request: Request) -> JSONResponse:
    client = request.client.host if request.client else None

    bank = BANK_SLUGS.get(bank_slug.lower())
    if bank is None:
        body = await request.body()
        return _reject(404, bank_slug, "UNKNOWN_BANK", f"Unknown bank {bank_slug[:20]!r}", body, client)

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return _reject(413, bank, "TOO_LARGE", f"Body over {MAX_BODY_BYTES} bytes", b"", client)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return _reject(413, bank, "TOO_LARGE", f"Body over {MAX_BODY_BYTES} bytes", b"", client)

    # Oracle work (and the wait for the clearing program) runs in a worker thread.
    return await run_in_threadpool(_handle, bank, body, request.headers.get("x-timestamp"),
                                   request.headers.get("x-signature"), client)
