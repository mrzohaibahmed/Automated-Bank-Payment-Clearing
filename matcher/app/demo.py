"""Demo page: GET /demo. Only when DEMO_ENABLED=true in .env; otherwise every /demo path is 404.

Shows the matcher at work against Oracle EBS TEST, for a walkthrough:
  header      mode (SHADOW / WRITE), the TEST database it is connected to
  REMITTED    live list from Oracle (org 82), account numbers masked to the last 4 digits
  send        build a bank's notification (by clicking a receipt, or typed) for a scenario,
              sign it here with that bank's secret; the BROWSER then POSTs it to the real
              /webhooks/{bank}, so it takes exactly the path a bank's request takes
  decision    every check (signature, account, amount, cheque, date window, status),
              the receipts read, the decision and the status before/after
  Oracle      history rows and AR_DISTRIBUTIONS_ALL lines of the receipt, next to the
              reference receipt REFERENCE_RECEIPT_ID
  session log the requests sent from this page and their outcomes, in memory only

The demo itself never writes to Oracle: it only SELECTs (through the read connection). A
receipt is cleared only by the webhook, under its usual rules (shadow unless
ALLOW_EBS_WRITE=true). No secret or full account number is sent to the browser.

Because /demo/api/sign signs with the banks' secrets, every /demo path also answers 404
unless the request comes from this computer (loopback client AND loopback Host header, the
latter against DNS rebinding). Never set DEMO_ENABLED=true on a production server.
"""

import hashlib
import html
import json
import logging
import os
import secrets as _secrets
import threading
import time
from collections import deque
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import adapters, db, webhooks
from .config import BANK_SLUGS, account_key, bank_secret, secret_env_name
from .matching import VALUE_DATE_WINDOW_WORKING_DAYS
from .models import CLEARED, REMITTED, SourceDataError
from .money import to_decimal, to_paisa
from .security import sign

log = logging.getLogger("matcher.demo")
router = APIRouter()

REFERENCE_RECEIPT_ID = 11462846       # a receipt cleared by hand in EBS TEST: what "right" looks like
REMITTED_LIST_LIMIT = 500
SESSION_LOG_SIZE = 200
SCENARIOS = {
    "clean": "Clean match",
    "wrong_amount": "Wrong amount (+1.00)",
    "duplicate": "Duplicate (an already CLEARED receipt)",
    "bad_signature": "Bad signature",
    "returned_cheque": "Returned cheque",
    "unknown_account": "Unknown account",
}
SLUG_OF = {code: slug for slug, code in BANK_SLUGS.items()}
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# A request through a reverse proxy on this computer also arrives from loopback. These headers
# mean it was forwarded from somewhere else, so the demo refuses it whatever it claims.
_FORWARDED_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip")
_STATIC = Path(__file__).parent / "static"
_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


# ================================================================ access
def enabled() -> bool:
    return os.environ.get("DEMO_ENABLED", "").strip().lower() == "true"


def _host_name(host_header: str) -> str:
    host = host_header.strip().lower()
    if host.startswith("["):                       # [::1]:8000
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _guard(request: Request) -> None:
    """404 unless the demo is on and the request is from this computer (not via a proxy)."""
    client = request.client.host if request.client else ""
    if not enabled() or client not in _LOOPBACK \
            or _host_name(request.headers.get("host", "")) not in _LOOPBACK \
            or any(h in request.headers for h in _FORWARDED_HEADERS):
        raise HTTPException(status_code=404, detail="Not Found")


def _secure(resp: Response) -> Response:
    resp.headers["Content-Security-Policy"] = _CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _json(content: Any, status: int = 200) -> Response:
    return _secure(JSONResponse(status_code=status, content=content))


# ================================================================ formatting
def mask(account: str | None) -> str:
    """Account number with everything but the last 4 digits hidden."""
    digits = "".join(ch for ch in (account or "") if ch.isdigit())
    if not digits:
        return "-"
    return "••••" + digits[-4:] if len(digits) > 4 else "••••"


def money(value: Any) -> str:
    return f"{Decimal(value):,.2f}" if value is not None else ""


def _plain(value: Any) -> Any:
    """Oracle values as JSON: Decimal -> string, dates -> ISO."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: _plain(v) for k, v in r.items()} for r in rows]


def _accounts(s: db.OraSettings) -> dict[int, tuple[str, str]]:
    """use id -> (bank, account digits)."""
    return {use_id: (bank, acct) for (bank, acct), use_id in s.accounts.items()}


# ================================================================ bank payloads
def _dumps(d: dict[str, Any]) -> str:
    return json.dumps(d, separators=(",", ":"))


def build_payload(bank: str, *, txn_id: str, account_no: str, amount: Decimal, value_date: date,
                  cheque_no: str | None, returned: bool) -> str:
    """A notification in `bank`'s (placeholder) format, as adapters.py reads it."""
    amt = format(to_decimal(amount), "f")
    chq = cheque_no or None
    if bank == "ABL":
        d = {"txnRef": txn_id, "accountNumber": account_no, "accountType": "CD", "amount": amt,
             "currency": "PKR", "type": "CHQ_RETURN" if returned else "CREDIT",
             "valueDate": value_date.isoformat(), "narration": "DEMO"}
        if chq:
            d["chequeNo"] = chq
        return _dumps(d)
    if bank == "MCB":
        cheque = returned or chq is not None
        d = {"transactionId": txn_id, "creditAccount": account_no, "txnAmount": amt,
             "currencyCode": "PKR", "drCrIndicator": "R" if returned else "C",
             "instrumentType": "CHQ" if cheque else "CASH",
             "valueDate": value_date.strftime("%d-%m-%Y"), "narration": "DEMO"}
        if cheque:
            d["instrumentNo"] = chq or "0"
        return _dumps(d)
    if bank == "UBL":
        d = {"transaction": {"id": txn_id, "amount_paisa": to_paisa(amt), "currency": "PKR",
                             "type": "RET" if returned else "CR",
                             "value_date": value_date.strftime("%Y%m%d")},
             "account": {"number": account_no, "category": "CURRENT"}, "remarks": "DEMO"}
        if chq:
            d["instrument"] = {"number": chq}
        return _dumps(d)
    if bank == "HBL":
        d = {"TXN_ID": txn_id, "ACCT_NO": account_no, "ACCT_TYPE": "CD",
             "TXN_AMT": f"{Decimal(amt):,.2f}", "CCY": "PKR",
             "TXN_CODE": "RTN" if returned else ("CLG" if chq else "CSH"),
             "DR_CR": "D" if returned else "C", "VALUE_DT": value_date.strftime("%d-%m-%Y"),
             "NARR": "DEMO"}
        if chq:
            d["CHQ_NO"] = chq
        return _dumps(d)
    if bank == "JS":
        data: dict[str, Any] = {"txn_ref": txn_id,
                                "account": {"number": account_no, "product": "CURRENT_DEPOSIT"},
                                "money": {"value": amt, "currency": "PKR"},
                                "value_date": value_date.isoformat(), "description": "DEMO"}
        if chq:
            data["cheque"] = {"serial": chq}
        return _dumps({"event": "cheque.returned" if returned else "account.credited",
                       "event_id": f"EV-{txn_id}", "data": data})
    if bank == "MEEZAN":
        d = {"NtryRef": txn_id, "Acct": {"Id": account_no, "Tp": "CACC"},
             "Amt": {"Value": amt, "Ccy": "PKR"}, "CdtDbtInd": "DBIT" if returned else "CRDT",
             "RtrInd": returned, "ValDt": value_date.isoformat(), "AddtlInf": "DEMO"}
        if chq:
            d["ChqNb"] = chq
        return _dumps(d)
    if bank == "BOK":
        d = {"ref_no": txn_id, "acc": account_no, "acc_type": "cd", "amt": "@AMT@", "ccy": "PKR",
             "txn": "return" if returned else "credit", "val_date": value_date.strftime("%Y/%m/%d"),
             "memo": "DEMO"}
        if chq:
            d["chq"] = chq
        return _dumps(d).replace('"@AMT@"', amt)            # BOK sends the amount as a JSON number
    raise ValueError(f"Unknown bank {bank!r}")


# ================================================================ session log (memory only)
_lock = threading.Lock()
_log: deque[dict[str, Any]] = deque(maxlen=SESSION_LOG_SIZE)
_counter = [0]


def _entry_by(key: str, value: Any) -> dict[str, Any] | None:
    for e in _log:
        if e[key] == value:
            return e
    return None


def _on_answer(bank: str, body: bytes, status: int, answer: dict[str, Any],
               full: dict[str, Any] | None) -> None:
    """Webhook listener: record the outcome of requests this page signed (others are ignored)."""
    digest = hashlib.sha256(body).hexdigest()
    with _lock:
        e = _entry_by("body_sha256", digest)
        if e is None or e["bank"] != bank:
            return
        e.update(http_status=status, answer=answer, full=full, answered_at=_now(),
                 decision=answer.get("decision") or answer.get("code") or answer.get("status"))


webhooks.listeners.append(_on_answer)


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def reset_session_log() -> None:
    with _lock:
        _log.clear()


# ================================================================ checks shown for a decision
def _step(trace: list[dict[str, Any]], prefix: str) -> dict[str, Any] | None:
    return next((t for t in trace if t["step"].startswith(prefix)), None)


def checks(e: dict[str, Any]) -> list[dict[str, str]]:
    """Each check with state pass / fail / skip / not_reached and a short detail."""
    status, answer, full = e.get("http_status"), e.get("answer") or {}, e.get("full")
    out: list[dict[str, str]] = []

    def add(name: str, state: str, detail: str = "") -> None:
        out.append({"check": name, "state": state, "detail": detail})

    if status is None:
        add("signature", "not_reached", "no answer yet")
    elif status == 401:
        add("signature", "fail", f"{answer.get('code')}: {answer.get('detail')}")
    else:
        add("signature", "pass", "HMAC-SHA256 with the bank's secret, timestamp fresh")
    if status == 400:
        add("payload", "fail", str(answer.get("detail")))
    names = ["account", "exact amount", "cheque", "date window", "status"]
    if full is None:
        why = "Oracle unavailable (503)" if status == 503 else "rejected before matching"
        for n in names:
            add(n, "not_reached", why if status else "")
        return out
    use_id = full.get("remit_bank_acct_use_id")
    if use_id is None:
        add("account", "fail", "not in BANK_ACCOUNTS: Oracle was not read")
    else:
        add("account", "pass", f"REMIT_BANK_ACCT_USE_ID {use_id}")
    trace = full.get("trace") or []
    amount = _step(trace, "exact amount")
    if amount is None:
        add("exact amount", "not_reached", full.get("reason", "") if use_id is not None else "")
    else:
        n = len(amount["remaining"])
        add("exact amount", "pass" if n else "fail", f"{n} receipt(s) of exactly {full.get('amount')}")
    cheque = _step(trace, "same cheque no")
    if cheque is None:
        add("cheque", "not_reached")
    elif "skipped" in cheque["step"]:
        add("cheque", "skip", "the bank sent no cheque number")
    else:
        n = len(cheque["remaining"])
        add("cheque", "pass" if n else "fail", f"{n} receipt(s) with this cheque number")
    window = _step(trace, "value date within")
    if window is None:
        add("date window", "not_reached",
            "a returned cheque is not date-matched" if full.get("txn_type") == "RETURN" else "")
    else:
        n = len(window["remaining"])
        add("date window", "pass" if n else "fail",
            f"value date {full.get('value_date')}: {n} receipt(s) within "
            f"{VALUE_DATE_WINDOW_WORKING_DAYS} working days of the deposit date")
    decision = full.get("decision")
    if decision in ("would_clear", "cleared"):
        add("status", "pass", f"exactly one {REMITTED} receipt, none {CLEARED}")
    elif decision == "duplicate":
        add("status", "fail", f"already {CLEARED}")
    elif decision == "ambiguous":
        add("status", "fail", f"{len(full.get('candidate_ids') or [])} receipts match")
    elif decision == "clear_failed":
        add("status", "fail", str(full.get("reason")))
    elif decision == "reversal_needed":
        add("status", "skip", "returned cheque: finance reverses it in EBS")
    elif decision == "source_data_problem":
        add("status", "fail", str(full.get("reason")))
    else:
        add("status", "not_reached")
    return out


def flow(e: dict[str, Any]) -> dict[str, dict[str, str]]:
    """State of each box in the flow diagram: done / fail / skip / pending / info."""
    status, full = e.get("http_status"), e.get("full") or {}
    decision = full.get("decision")
    f = {"bank": {"state": "done", "note": f"{e['bank']} signed and sent"}}
    if status is None:
        f["matcher"] = {"state": "pending", "note": "waiting"}
    elif status == 200:
        f["matcher"] = {"state": "done", "note": "authenticated, parsed, matched"}
    else:
        f["matcher"] = {"state": "fail", "note": f"HTTP {status}"}
    if status != 200 and status != 503:
        f["oracle"] = {"state": "skip", "note": "not read"}
    elif status == 503:
        f["oracle"] = {"state": "fail", "note": "unavailable"}
    elif full.get("remit_bank_acct_use_id") is None:
        f["oracle"] = {"state": "skip", "note": "account unknown: not read"}
    elif decision == "cleared":
        f["oracle"] = {"state": "done", "note": "ARP_CASHBOOK.clear, committed"}
    else:
        f["oracle"] = {"state": "done", "note": "read only"}
    if decision == "cleared":
        f["gl"] = {"state": "done", "note": "Dr CASH / Cr REMITTANCE created"}
    elif decision == "would_clear":
        f["gl"] = {"state": "info", "note": "would post Dr CASH / Cr REMITTANCE (shadow)"}
    else:
        f["gl"] = {"state": "skip", "note": "nothing to post"}
    sfdc = next((r.get("sfdc_id") for r in full.get("receipts_read") or []
                 if r["cash_receipt_id"] == full.get("cash_receipt_id") and r.get("sfdc_id")), None)
    f["salesforce"] = {"state": "info" if sfdc else "skip",
                       "note": (f"SFDC id {sfdc}" if sfdc else "no SFDC id on the receipt")
                       + "; not updated by the matcher yet"}
    return f


def _view(e: dict[str, Any], detail: bool = False) -> dict[str, Any]:
    """An entry as the page gets it (no body hash, no secret)."""
    full = e.get("full") or {}
    v = {k: e.get(k) for k in ("txn_id", "time", "answered_at", "scenario", "scenario_label", "bank",
                                "account", "amount", "cheque_no", "value_date", "txn_type",
                                "http_status", "decision")}
    v.update(cash_receipt_id=full.get("cash_receipt_id") or (e.get("answer") or {}).get("cash_receipt_id"),
             status_before=full.get("status_before"), status_after=full.get("status_after"))
    if detail:
        v.update(answer=e.get("answer"), reason=full.get("reason") or (e.get("answer") or {}).get("detail"),
                 mode=full.get("mode"), candidate_ids=full.get("candidate_ids") or [],
                 receipts_read=full.get("receipts_read") or [], trace=full.get("trace") or [],
                 checks=checks(e), flow=flow(e))
    return v


# ================================================================ Oracle reads (SELECT only)
def _status() -> dict[str, Any]:
    try:
        s = db.current_settings()
        with db.connection() as conn:
            names = db.check_test_database(conn, s)
        return {"ok": True, "mode": s.mode, "shadow_reason": s.shadow_reason, "database": names[0],
                "container": names[1], "server": names[2], "org_id": s.org_id}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _remitted() -> dict[str, Any]:
    s = db.current_settings()
    accounts = _accounts(s)
    today = date.today()
    with db.connection() as conn:
        count, total = db.remitted_summary(conn, s)
        rows = db.remitted_receipts(conn, s, REMITTED_LIST_LIMIT)
        customers = db.remitted_customers(conn, s, REMITTED_LIST_LIMIT)
    out = []
    for row in rows:
        try:
            r = db.receipt_from_row(row)
        except SourceDataError as exc:
            out.append({"cash_receipt_id": _plain(row.get("cash_receipt_id")),
                        "receipt_number": row.get("receipt_number"), "problem": str(exc)})
            continue
        bank_acct = accounts.get(r.remit_bank_acct_use_id)
        out.append({"cash_receipt_id": r.cash_receipt_id, "receipt_number": r.receipt_number,
                    "customer": customers.get(r.cash_receipt_id, ""),
                    "amount": format(r.amount, "f"), "amount_text": money(r.amount),
                    "bank": bank_acct[0] if bank_acct else None,
                    "account": mask(bank_acct[1]) if bank_acct else None,
                    "use_id": r.remit_bank_acct_use_id, "cheque_no": r.cheque_no,
                    "payment_mode": r.payment_mode, "deposit_date": r.deposit_date.isoformat(),
                    "days_waiting": (today - r.deposit_date).days, "sfdc_id": r.sfdc_id})
    shown_total = sum((Decimal(r["amount"]) for r in out if "amount" in r), Decimal(0))
    configured = [r for r in out if r.get("bank")]
    return {"count": count, "total": format(total, "f"), "total_text": money(total),
            "shown": len(out), "shown_total_text": money(shown_total),
            "configured": len(configured),
            "configured_total_text": money(sum((Decimal(r["amount"]) for r in configured), Decimal(0))),
            "limit": REMITTED_LIST_LIMIT, "receipts": out}


def _oracle_detail(conn, s: db.OraSettings, rid: int) -> dict[str, Any]:
    row = db.receipt_by_id(conn, s, rid)
    if row is None:
        return {"cash_receipt_id": rid, "found": False,
                "error": f"Receipt {rid} not found in org {s.org_id} ({db.CURRENCY})"}
    accounts = _accounts(s)
    use_id = row.get("remit_bank_acct_use_id")
    bank_acct = accounts.get(int(use_id)) if use_id is not None else None
    out = {"cash_receipt_id": rid, "found": True,
           "receipt": {"receipt_number": row.get("receipt_number"), "amount": money(row.get("amount")),
                       "status": row.get("status"), "deposit_date": _plain(row.get("deposit_date")),
                       "cheque_no": row.get("cheque_no"),
                       "bank": bank_acct[0] if bank_acct else None,
                       "account": mask(bank_acct[1]) if bank_acct else None, "use_id": _plain(use_id)}}
    try:
        out["history"] = _rows(db.receipt_history(conn, s, rid))
    except Exception as exc:  # noqa: BLE001
        out["history_error"] = f"{exc}"
    try:
        out["distributions"] = _rows(db.receipt_distributions(conn, s, rid))
    except Exception as exc:  # noqa: BLE001
        out["distributions_error"] = (f"{exc} (ORA-00942: ORA_USER needs SELECT on "
                                      "AR_DISTRIBUTIONS_ALL)" if "ORA-00942" in str(exc) else f"{exc}")
    return out


def _oracle(rid: int) -> dict[str, Any]:
    s = db.current_settings()
    with db.connection() as conn:
        return {"receipt": _oracle_detail(conn, s, rid),
                "reference": _oracle_detail(conn, s, REFERENCE_RECEIPT_ID)}


# ================================================================ preparing a request
class DemoInputError(ValueError):
    pass


def _unknown_account(s: db.OraSettings, bank: str) -> str:
    while True:
        acct = "9" + "".join(_secrets.choice("0123456789") for _ in range(12))
        if (bank, account_key(acct)) not in s.accounts:
            return acct


def prepare(req: dict[str, Any]) -> dict[str, Any]:
    """Build, sign and record one bank notification. Reads Oracle only for 'duplicate'."""
    scenario = str(req.get("scenario") or "clean")
    if scenario not in SCENARIOS:
        raise DemoInputError(f"Unknown scenario {scenario!r}")
    s = db.current_settings()
    accounts = _accounts(s)
    bank = str(req.get("bank") or "").upper()
    use_id = req.get("use_id")
    cheque = (str(req.get("cheque_no") or "").strip() or None)
    amount_raw, date_raw = req.get("amount"), req.get("value_date")
    note = ""

    if scenario == "duplicate":
        with db.connection() as conn:
            row = db.latest_cleared_receipt(conn, s, sorted(accounts))
        if row is None:
            raise DemoInputError("No CLEARED receipt on the accounts in BANK_ACCOUNTS to repeat")
        r = db.receipt_from_row(row)
        bank, use_id = accounts[r.remit_bank_acct_use_id][0], r.remit_bank_acct_use_id
        amount_raw, cheque, date_raw = format(r.amount, "f"), r.cheque_no, r.deposit_date.isoformat()
        note = f"repeats CLEARED receipt {r.cash_receipt_id} ({r.receipt_number})"

    if bank not in SLUG_OF:
        raise DemoInputError("Choose a bank")
    secret = bank_secret(bank)
    if secret is None:
        raise DemoInputError(f"{secret_env_name(bank)} is not set (32+ characters) in .env")
    try:
        amount = to_decimal(str(amount_raw or "").replace(",", "").strip())
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise DemoInputError(f"Amount {amount_raw!r} is not an amount like 750000.00") from exc
    if amount <= 0:
        raise DemoInputError("Amount must be positive")
    try:
        value_date = date.fromisoformat(str(date_raw or ""))
    except ValueError as exc:
        raise DemoInputError(f"Value date {date_raw!r} is not YYYY-MM-DD") from exc

    if scenario == "unknown_account":
        account_no = _unknown_account(s, bank)
        note = "an account number not in BANK_ACCOUNTS"
    else:
        try:
            use_id = int(use_id)
        except (TypeError, ValueError) as exc:
            raise DemoInputError("Choose the company account") from exc
        if accounts.get(use_id, ("",))[0] != bank:
            raise DemoInputError(f"Use id {use_id} is not one of {bank}'s accounts in BANK_ACCOUNTS")
        account_no = accounts[use_id][1]
    if scenario == "wrong_amount":
        amount += Decimal("1.00")
        note = "amount raised by 1.00"
    returned = scenario == "returned_cheque"

    with _lock:
        _counter[0] += 1
        txn_id = f"DEMO-{int(time.time())}-{_counter[0]:04d}"
    body = build_payload(bank, txn_id=txn_id, account_no=account_no, amount=amount,
                         value_date=value_date, cheque_no=cheque, returned=returned)
    txn = adapters.to_bank_txn(bank, body.encode("utf-8"))        # what the webhook will read
    if (txn.amount, txn.account_no, txn.value_date, txn.txn_type) != \
            (amount, account_no, value_date, "RETURN" if returned else "CREDIT"):
        raise DemoInputError("The payload built does not read back the same (adapter changed?)")
    ts = str(int(time.time()))
    key = _secrets.token_bytes(32) if scenario == "bad_signature" else secret
    if scenario == "bad_signature":
        note = "signed with a random key, not the bank's secret"
    signature = sign(key, ts, body.encode("utf-8"))
    entry = {"txn_id": txn_id, "time": _now(), "scenario": scenario, "scenario_label": SCENARIOS[scenario],
             "note": note, "bank": bank, "account": mask(account_no), "amount": format(amount, "f"),
             "cheque_no": txn.cheque_no, "value_date": value_date.isoformat(), "txn_type": txn.txn_type,
             "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(), "http_status": None,
             "decision": None, "answer": None, "full": None, "answered_at": None}
    with _lock:
        _log.appendleft(entry)
    log.info("DEMO prepared %s %s scenario=%s amount=%s", bank, txn_id, scenario, amount)
    return {"txn_id": txn_id, "url": f"/webhooks/{SLUG_OF[bank]}", "body": body,
            "headers": {"Content-Type": "application/json", "X-Timestamp": ts, "X-Signature": signature},
            "sent": {k: entry[k] for k in ("bank", "account", "amount", "cheque_no", "value_date",
                                            "txn_type", "scenario_label", "note")},
            "form": {"bank": bank, "use_id": use_id if scenario != "unknown_account" else None,
                     "amount": format(amount, "f"), "cheque_no": cheque or "",
                     "value_date": value_date.isoformat()}}


# ================================================================ page
def _page(st: dict[str, Any], s: db.OraSettings | None) -> str:
    e = html.escape
    if st["ok"]:
        mode = st["mode"]
        status = (f'<span class="ok">Connected OK</span> to <b>{e(st["database"])}</b> '
                  f'(container {e(st["container"])}, server {e(st["server"])}), org {st["org_id"]}')
        mode_note = ("a clean match WILL clear the receipt in EBS TEST" if mode == "WRITE"
                     else f"nothing is changed in EBS ({e(st['shadow_reason'])})")
    else:
        mode, status = "?", f'<span class="bad">Not connected</span>: {e(st["error"])}'
        mode_note = ""
    banks = "".join(f'<option value="{b}">{b}</option>' for b in SLUG_OF)
    accts = ""
    if s is not None:
        accts = "".join(f'<option value="{u}" data-bank="{e(b)}">{e(b)} {e(mask(a))} (use id {u})</option>'
                        for u, (b, a) in sorted(_accounts(s).items(), key=lambda x: (x[1][0], x[0])))
    scen = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in SCENARIOS.items())
    boxes = "".join(f'<div class="box" id="flow-{k}"><b>{label}</b><small></small></div>'
                    + ('<div class="arrow">&rarr;</div>' if k != "salesforce" else "")
                    for k, label in (("bank", "Bank"), ("matcher", "Matcher"), ("oracle", "Oracle EBS"),
                                     ("gl", "GL"), ("salesforce", "Salesforce")))
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Payment Clearing matcher: demo</title>
<link rel="stylesheet" href="/demo/demo.css">
</head><body>
<header>
  <h1>Payment Clearing matcher <small>demo</small></h1>
  <div class="mode mode-{e(mode)}">{e(mode)}</div>
  <div class="status">{status}<br><small>{mode_note}</small></div>
</header>
<section id="flow" class="flow">{boxes}</section>
<main>
<section class="card wide">
  <h2>REMITTED receipts in Oracle <button id="refresh" type="button">Refresh</button></h2>
  <div id="totals" class="totals">Loading…</div>
  <div class="scroll"><table id="remitted"><thead><tr>
    <th>Receipt id</th><th>Number</th><th>Customer</th><th class="num">Amount</th><th>Bank account</th>
    <th>Cheque</th><th>Deposit date</th><th class="num">Days waiting</th></tr></thead>
    <tbody></tbody></table></div>
  <p class="hint">Click a receipt to prefill "Bank sends payment" and show its Oracle detail.</p>
</section>
<section class="card">
  <h2>Bank sends payment</h2>
  <form id="send" autocomplete="off">
    <label>Bank <select name="bank" required><option value="">-</option>{banks}</select></label>
    <label>Account <select name="use_id"><option value="">-</option>{accts}</select></label>
    <label>Amount <input name="amount" inputmode="decimal" placeholder="750000.00"></label>
    <label>Cheque no <input name="cheque_no" placeholder="(none)"></label>
    <label>Value date <input name="value_date" type="date"></label>
    <label>Scenario <select name="scenario">{scen}</select></label>
    <button type="submit">Send</button>
  </form>
  <div id="sent" class="sent"></div>
</section>
<section class="card">
  <h2>Decision</h2>
  <div id="decision"><p class="hint">Send a payment to see every check.</p></div>
</section>
<section class="card wide">
  <h2>Oracle detail <small>(read-only)</small></h2>
  <div id="oracle" class="pair"><p class="hint">The matched receipt, next to reference receipt
  {REFERENCE_RECEIPT_ID}.</p></div>
</section>
<section class="card wide">
  <h2>Session log <small>(this server's memory only)</small></h2>
  <table id="log"><thead><tr><th>Time</th><th>Txn</th><th>Scenario</th><th>Bank</th>
  <th>Account</th><th class="num">Amount</th><th>Cheque</th><th>HTTP</th><th>Decision</th>
  <th>Receipt</th><th>Status</th></tr></thead><tbody></tbody></table>
</section>
</main>
<script src="/demo/demo.js"></script>
</body></html>
"""


@router.get("/demo", include_in_schema=False)
async def demo_page(request: Request) -> Response:
    _guard(request)
    st = await run_in_threadpool(_status)
    try:
        s = db.current_settings()
    except Exception:  # noqa: BLE001
        s = None
    return _secure(HTMLResponse(_page(st, s)))


@router.get("/demo/demo.js", include_in_schema=False)
def demo_js(request: Request) -> Response:
    _guard(request)
    return _secure(Response((_STATIC / "demo.js").read_text(encoding="utf-8"),
                            media_type="text/javascript; charset=utf-8"))


@router.get("/demo/demo.css", include_in_schema=False)
def demo_css(request: Request) -> Response:
    _guard(request)
    return _secure(Response((_STATIC / "demo.css").read_text(encoding="utf-8"),
                            media_type="text/css; charset=utf-8"))


def _oracle_error(exc: Exception) -> Response:
    return _json({"error": f"Oracle EBS TEST could not be read: {exc}"}, 503)


@router.get("/demo/api/remitted", include_in_schema=False)
def api_remitted(request: Request) -> Response:
    _guard(request)
    try:
        return _json(_remitted())
    except Exception as exc:  # noqa: BLE001
        return _oracle_error(exc)


@router.get("/demo/api/oracle/{rid}", include_in_schema=False)
def api_oracle(rid: int, request: Request) -> Response:
    _guard(request)
    try:
        return _json(_oracle(rid))
    except Exception as exc:  # noqa: BLE001
        return _oracle_error(exc)


@router.post("/demo/api/sign", include_in_schema=False)
async def api_sign(request: Request) -> Response:
    """Build and sign a notification. Needs a JSON body, so another site can't post it."""
    _guard(request)
    if not request.headers.get("content-type", "").startswith("application/json"):
        return _json({"error": "Content-Type must be application/json"}, 415)
    try:
        req = json.loads(await request.body() or b"{}")
        if not isinstance(req, dict):
            raise ValueError("not an object")
    except ValueError:
        return _json({"error": "Body must be a JSON object"}, 400)
    try:
        return _json(await run_in_threadpool(prepare, req))
    except DemoInputError as exc:
        return _json({"error": str(exc)}, 400)
    except Exception as exc:  # noqa: BLE001
        return _oracle_error(exc)


@router.get("/demo/api/result/{txn_id}", include_in_schema=False)
def api_result(txn_id: str, request: Request) -> Response:
    _guard(request)
    with _lock:
        e = _entry_by("txn_id", txn_id)
        view = _view(e, detail=True) if e else None
    if view is None:
        return _json({"error": f"{txn_id} was not sent from this page"}, 404)
    return _json(view)


@router.get("/demo/api/log", include_in_schema=False)
def api_log(request: Request) -> Response:
    _guard(request)
    with _lock:
        return _json({"entries": [_view(e) for e in _log]})
