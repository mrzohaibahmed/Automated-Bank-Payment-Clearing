"""POST /webhooks/{bank}: receive one bank notification.

Order of checks (nothing is saved or matched until all pass):
  1. known bank          -> else 404
  2. body size           -> else 413
  3. secret configured, headers present, HMAC signature valid,
     timestamp within 5 minutes                      -> else 401
  4. payload understood by that bank's adapter       -> else 400
Every rejection is written to AUDIT_LOG (action REJECTED) and never reaches matching.

A valid message is processed (saved + matched) in one database transaction and
answered with 200 and the decision. A repeat of an earlier message is answered
200 {"status": "duplicate"}, so the bank stops retrying.
"""

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import adapters, store
from .clearing import process_with_retry
from .config import BANK_SLUGS, MAX_BODY_BYTES, bank_secret
from .security import AuthError, verify

log = logging.getLogger("matcher.webhooks")
router = APIRouter()

_MAX_LOGGED_BODY = 4000


def _log_rejection(bank: str, code: str, detail: str, body: bytes, client: str | None) -> None:
    """Record a rejected call. Never raises: a logging failure must not change the answer."""
    log.warning("Rejected webhook bank=%s code=%s client=%s: %s", bank, code, client, detail)
    try:
        db = store.current()
        conn = db.connect()
        try:
            with db.transaction(conn):
                db.add_audit(conn, actor="webhook", action="REJECTED", bank=bank[:20],
                             decision="NONE", reason=f"{code}: {detail}",
                             raw_message=body[:_MAX_LOGGED_BODY].decode("utf-8", "replace"),
                             details={"client": client, "body_bytes": len(body)})
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        log.exception("Could not write rejection to the audit log")


def _reject(status: int, bank: str, code: str, detail: str, body: bytes,
            client: str | None) -> JSONResponse:
    _log_rejection(bank, code, detail, body, client)
    return JSONResponse(status_code=status,
                        content={"status": "rejected", "code": code, "detail": detail})


def _handle(bank: str, body: bytes, timestamp: str | None, signature: str | None,
            client: str | None) -> JSONResponse:
    # 3. Authentication: before anything is parsed or saved
    try:
        verify(bank_secret(bank), timestamp, signature, body)
    except AuthError as exc:
        return _reject(401, bank, exc.code, exc.detail, body, client)

    # 4. Understand the payload
    try:
        txn = adapters.to_bank_txn(bank, body)
    except adapters.PayloadError as exc:
        return _reject(400, bank, "BAD_PAYLOAD", str(exc), body, client)

    # 5. Save + match, in one transaction (retried if a concurrent retry got in the way)
    result = process_with_retry(txn)
    content: dict[str, Any] = {
        "status": "duplicate" if result.outcome == "DUPLICATE" else "processed",
        # True on the Oracle backend: nothing is cleared, WOULD_CLEAR is only recorded
        "shadow_mode": store.current().shadow_mode(),
        "bank": txn.bank,
        "txn_id": txn.txn_id,
        "decision": result.outcome,
        "reason_code": result.reason_code,
        "reason": result.reason_detail,
        "col_no": result.col_no,
        "priority": result.priority,
    }
    if result.ebs:
        # Oracle write mode: the EBS receipt and its status re-read before and after clearing
        content["ebs"] = result.ebs
    return JSONResponse(status_code=200, content=content)


@router.post("/webhooks/{bank_slug}")
async def receive(bank_slug: str, request: Request) -> JSONResponse:
    client = request.client.host if request.client else None

    # 1. Known bank?
    bank = BANK_SLUGS.get(bank_slug.lower())
    if bank is None:
        body = await request.body()
        return await run_in_threadpool(_reject, 404, bank_slug, "UNKNOWN_BANK",
                                       f"Unknown bank {bank_slug[:20]!r}", body, client)

    # 2. Size limit (checked on the header first, then on what was actually read)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return await run_in_threadpool(_reject, 413, bank, "TOO_LARGE",
                                       f"Body over {MAX_BODY_BYTES} bytes", b"", client)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return await run_in_threadpool(_reject, 413, bank, "TOO_LARGE",
                                       f"Body over {MAX_BODY_BYTES} bytes", b"", client)

    # Database work runs in a worker thread so the server stays responsive.
    return await run_in_threadpool(_handle, bank, body, request.headers.get("x-timestamp"),
                                   request.headers.get("x-signature"), client)
