"""Test page for the MySQL test environment (DB_BACKEND=mysql only): GET {prefix}/test.

Like the Oracle demo page (demo.py), for the test database:
  header      the MySQL TEST database and the mode (WRITE clears test receipts, SHADOW only answers)
  flow        Bank -> Matcher -> Test database -> Result, lit up for the last request
  receipts    every test receipt with its current status; Reset adds fresh ones dated today
  send        build a bank's notification for a scenario, signed here with that bank's TEST secret;
              the BROWSER then POSTs it to the real {prefix}/webhooks/{bank}, the path a bank takes
  decision    every check, the receipts read, the decision, status before -> after
  receipt     the receipt's history rows (REMITTED / CLEARED)
  log         webhook_log: every request the app answered (also those from Postman)

Results are read back from webhook_log (by the body's SHA-256), not from memory: on the server
Passenger may run several processes, and the request may be answered by another one.

Access, because /test/api/sign signs with the (test) bank secrets:
  this computer   (loopback client and Host, no proxy headers): open, as with start-local-test.bat
  anything else   HTTP Basic login, user "test", password TEST_PAGE_PASSWORD (16+ characters);
                  without that setting every /test path is 404
"""

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets as _secrets
import threading
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from . import adapters, db_mysql, manage_mysql
from .config import BANK_SLUGS, account_key, bank_secret, secret_env_name
from .matching import VALUE_DATE_WINDOW_WORKING_DAYS
from .models import CLEARED, REMITTED, SourceDataError
from .money import to_decimal
from .payloads import build_payload
from .security import sign

log = logging.getLogger("matcher.testpage")
router = APIRouter()

USER = "test"
MIN_PASSWORD = 16
LOG_ROWS = 50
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
_FORWARDED_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip", "cf-connecting-ip")
_STATIC = Path(__file__).parent / "static"
_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


# ================================================================ access
def _host_name(host_header: str) -> str:
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def is_local(request: Request) -> bool:
    client = request.client.host if request.client else ""
    return (client in _LOOPBACK and _host_name(request.headers.get("host", "")) in _LOOPBACK
            and not any(h in request.headers for h in _FORWARDED_HEADERS))


def _password() -> str:
    pw = os.environ.get("TEST_PAGE_PASSWORD", "").strip()
    return pw if len(pw) >= MIN_PASSWORD else ""


def _login_ok(request: Request, password: str) -> bool:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        return False
    try:
        user, _, given = base64.b64decode(auth[6:].strip()).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        return False
    return hmac.compare_digest(user.encode(), USER.encode()) & \
        hmac.compare_digest(given.encode(), password.encode())


class _Login(Exception):
    pass


def _guard(request: Request) -> None:
    """Pass, or raise: 404 (no password set, not local) / _Login (ask for the password)."""
    if is_local(request):
        return
    password = _password()
    if not password:
        raise HTTPException(status_code=404, detail="Not Found")
    if not _login_ok(request, password):
        raise _Login()


def _secure(resp: Response) -> Response:
    resp.headers["Content-Security-Policy"] = _CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _json(content: Any, status: int = 200) -> Response:
    return _secure(JSONResponse(status_code=status, content=content))


def _ask_login() -> Response:
    return _secure(Response("Login required", status_code=401, media_type="text/plain",
                            headers={"WWW-Authenticate": 'Basic realm="Payment matcher test", charset="UTF-8"'}))


def _checked(request: Request) -> Response | None:
    try:
        _guard(request)
    except _Login:
        return _ask_login()
    return None


# ================================================================ formatting
def money(value: Any) -> str:
    return f"{Decimal(value):,.2f}" if value is not None else ""


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _day(value: Any) -> Any:
    """A DATE column (EBS DATE: a day at midnight) as just the day."""
    return _plain(value.date() if isinstance(value, datetime) else value)


def _rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: _plain(v) for k, v in r.items()} for r in rows]


def _accounts(s: Any) -> dict[int, tuple[str, str]]:
    """use id -> (bank, account digits)."""
    return {use_id: (bank, acct) for (bank, acct), use_id in s.accounts.items()}


# ================================================================ checks shown for a decision
def _step(trace: list[dict[str, Any]], prefix: str) -> dict[str, Any] | None:
    return next((t for t in trace if t["step"].startswith(prefix)), None)


def checks(status: int | None, answer: dict[str, Any], full: dict[str, Any] | None) -> list[dict[str, str]]:
    """Each check with state pass / fail / skip / not_reached and a short detail."""
    out: list[dict[str, str]] = []

    def add(name: str, state: str, detail: str = "") -> None:
        out.append({"check": name, "state": state, "detail": detail})

    if status == 401:
        add("signature", "fail", f"{answer.get('code')}: {answer.get('detail')}")
    else:
        add("signature", "pass", "HMAC-SHA256 with the bank's secret, timestamp fresh")
    if status == 400:
        add("payload", "fail", str(answer.get("detail")))
    names = ["account", "exact amount", "cheque", "date window", "status"]
    if full is None:
        why = "test database unavailable (503)" if status == 503 else "rejected before matching"
        for n in names:
            add(n, "not_reached", why)
        return out
    use_id = full.get("remit_bank_acct_use_id")
    if use_id is None:
        add("account", "fail", "not in BANK_ACCOUNTS: no receipt was read")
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
    elif decision in ("clear_failed", "source_data_problem"):
        add("status", "fail", str(full.get("reason")))
    elif decision == "reversal_needed":
        add("status", "skip", "returned cheque: finance reverses it in EBS")
    else:
        add("status", "not_reached")
    return out


def flow(status: int | None, full: dict[str, Any] | None) -> dict[str, dict[str, str]]:
    """State of each box: done / fail / skip / info."""
    full = full or {}
    decision = full.get("decision")
    f = {"bank": {"state": "done", "note": "signed and sent"}}
    f["matcher"] = ({"state": "done", "note": "authenticated, parsed, matched"} if status == 200
                    else {"state": "fail", "note": f"HTTP {status}"})
    if status == 503:
        f["database"] = {"state": "fail", "note": "unavailable"}
    elif status != 200:
        f["database"] = {"state": "skip", "note": "not read"}
    elif full.get("remit_bank_acct_use_id") is None:
        f["database"] = {"state": "skip", "note": "account unknown: not read"}
    elif decision == "cleared":
        f["database"] = {"state": "done", "note": "receipt set to CLEARED, committed"}
    else:
        f["database"] = {"state": "done", "note": "read only"}
    if decision in ("cleared", "would_clear"):
        f["result"] = {"state": "done" if decision == "cleared" else "info", "note": decision}
    elif decision:
        f["result"] = {"state": "info", "note": f"{decision}: nothing changed"}
    else:
        f["result"] = {"state": "fail", "note": "rejected"}
    return f


# ================================================================ database reads
def _status() -> dict[str, Any]:
    try:
        s = db_mysql.current_settings()
        with db_mysql.connection() as conn:
            name = db_mysql.check_test_database(conn, s)[0]
        return {"ok": True, "mode": s.mode, "shadow_reason": s.shadow_reason, "database": name,
                "host": s.host}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _receipts() -> dict[str, Any]:
    s = db_mysql.current_settings()
    accounts = _accounts(s)
    today = manage_mysql.today()
    with db_mysql.connection() as conn:
        rows = db_mysql.all_receipts(conn)
    out, counts = [], {REMITTED: 0, CLEARED: 0}
    for row in rows:
        try:
            r = db_mysql.receipt_from_row(row)
        except SourceDataError as exc:
            out.append({"cash_receipt_id": _plain(row.get("cash_receipt_id")),
                        "receipt_number": row.get("receipt_number"), "problem": str(exc)})
            continue
        counts[r.status] = counts.get(r.status, 0) + 1
        bank_acct = accounts.get(r.remit_bank_acct_use_id)
        out.append({"cash_receipt_id": r.cash_receipt_id, "receipt_number": r.receipt_number,
                    "customer": row.get("customer_name") or "", "status": r.status,
                    "amount": format(r.amount, "f"), "amount_text": money(r.amount),
                    "bank": bank_acct[0] if bank_acct else None,
                    "account": bank_acct[1] if bank_acct else None,
                    "use_id": r.remit_bank_acct_use_id, "cheque_no": r.cheque_no,
                    "payment_mode": r.payment_mode, "deposit_date": r.deposit_date.isoformat(),
                    "days_waiting": (today - r.deposit_date).days})
    return {"remitted": counts.get(REMITTED, 0), "cleared": counts.get(CLEARED, 0), "receipts": out}


def _receipt(rid: int) -> dict[str, Any]:
    with db_mysql.connection() as conn:
        row = next((r for r in db_mysql.all_receipts(conn) if int(r["cash_receipt_id"]) == rid), None)
        history = db_mysql.receipt_history(conn, rid) if row else []
        lines = db_mysql.receipt_distributions(conn, rid) if row else []
    if row is None:
        return {"cash_receipt_id": rid, "found": False, "error": f"Receipt {rid} not found"}
    who = {db_mysql.SEED_USER_ID: "cashier (seed)", db_mysql.MATCHER_USER_ID: "matcher"}
    return {"cash_receipt_id": rid, "found": True,
            "receipt": {"receipt_number": row.get("receipt_number"), "amount": money(row.get("amount")),
                        "status": row.get("status"), "deposit_date": _day(row.get("deposit_date")),
                        "cheque_no": row.get("cheque_no"), "drawee_bank": row.get("drawee_bank"),
                        "customer": row.get("customer_name"), "dealer_code": row.get("customer_account"),
                        "comments": row.get("comments"),
                        "use_id": _plain(row.get("remit_bank_acct_use_id"))},
            "history": [{**r, "trx_date": _day(h["trx_date"]), "gl_date": _day(h["gl_date"]),
                         "by": f"{r['created_by']} {who.get(h['created_by'], '')}".strip()}
                        for h, r in zip(history, _rows(history))],
            "distributions": _rows(lines)}


def _log() -> dict[str, Any]:
    with db_mysql.connection() as conn:
        return {"entries": _rows(db_mysql.recent_webhooks(conn, LOG_ROWS))}


def _result(ref: str) -> dict[str, Any] | None:
    with db_mysql.connection() as conn:
        row = db_mysql.webhook_by_body(conn, ref)
    if row is None:
        return None
    stored = json.loads(row.get("result_json") or "{}")
    answer, full = stored.get("answer") or {}, stored.get("full")
    status = int(row["http_status"])
    f = full or {}
    return {"http_status": status, "decision": f.get("decision") or answer.get("decision") or answer.get("code"),
            "answer": answer, "reason": f.get("reason") or answer.get("detail"), "mode": f.get("mode"),
            "cash_receipt_id": f.get("cash_receipt_id") or answer.get("cash_receipt_id"),
            "status_before": f.get("status_before"), "status_after": f.get("status_after"),
            "candidate_ids": f.get("candidate_ids") or [], "receipts_read": f.get("receipts_read") or [],
            "trace": f.get("trace") or [], "checks": checks(status, answer, full), "flow": flow(status, full)}


# ================================================================ preparing a request
class TestInputError(ValueError):
    pass


_lock = threading.Lock()
_counter = [0]


def _unknown_account(s: Any, bank: str) -> str:
    while True:
        acct = "8" + "".join(_secrets.choice("0123456789") for _ in range(12))
        if (bank, account_key(acct)) not in s.accounts:
            return acct


def prepare(req: dict[str, Any]) -> dict[str, Any]:
    """Build and sign one bank notification (reads the database only for 'duplicate')."""
    scenario = str(req.get("scenario") or "clean")
    if scenario not in SCENARIOS:
        raise TestInputError(f"Unknown scenario {scenario!r}")
    s = db_mysql.current_settings()
    accounts = _accounts(s)
    bank = str(req.get("bank") or "").upper()
    use_id = req.get("use_id")
    cheque = (str(req.get("cheque_no") or "").strip() or None)
    amount_raw, date_raw = req.get("amount"), req.get("value_date")
    note = ""

    if scenario == "duplicate":
        with db_mysql.connection() as conn:
            rows = [r for r in db_mysql.all_receipts(conn)
                    if r["status"] == CLEARED and int(r["remit_bank_acct_use_id"]) in accounts]
        if not rows:
            raise TestInputError("No CLEARED receipt on the accounts in BANK_ACCOUNTS to repeat")
        r = db_mysql.receipt_from_row(sorted(rows, key=lambda x: x["cheque_no"] is None)[0])
        bank, use_id = accounts[r.remit_bank_acct_use_id][0], r.remit_bank_acct_use_id
        amount_raw, cheque, date_raw = format(r.amount, "f"), r.cheque_no, r.deposit_date.isoformat()
        note = f"repeats CLEARED receipt {r.cash_receipt_id} ({r.receipt_number})"

    if bank not in SLUG_OF:
        raise TestInputError("Choose a bank")
    secret = bank_secret(bank)
    if secret is None:
        raise TestInputError(f"{secret_env_name(bank)} is not set (32+ characters)")
    try:
        amount = to_decimal(str(amount_raw or "").replace(",", "").strip())
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise TestInputError(f"Amount {amount_raw!r} is not an amount like 750000.00") from exc
    if amount <= 0:
        raise TestInputError("Amount must be positive")
    try:
        value_date = date.fromisoformat(str(date_raw or ""))
    except ValueError as exc:
        raise TestInputError(f"Value date {date_raw!r} is not YYYY-MM-DD") from exc

    if scenario == "unknown_account":
        account_no = _unknown_account(s, bank)
        note = "an account number not in BANK_ACCOUNTS"
    else:
        try:
            use_id = int(use_id)
        except (TypeError, ValueError) as exc:
            raise TestInputError("Choose the company account") from exc
        if accounts.get(use_id, ("",))[0] != bank:
            raise TestInputError(f"Use id {use_id} is not one of {bank}'s accounts in BANK_ACCOUNTS")
        account_no = accounts[use_id][1]
    if scenario == "wrong_amount":
        amount += Decimal("1.00")
        note = "amount raised by 1.00"
    returned = scenario == "returned_cheque"

    with _lock:
        _counter[0] += 1
        txn_id = f"TEST-{int(time.time())}-{os.getpid() % 1000:03d}{_counter[0]:04d}"
    body = build_payload(bank, txn_id=txn_id, account_no=account_no, amount=amount,
                         value_date=value_date, cheque_no=cheque, returned=returned)
    txn = adapters.to_bank_txn(bank, body.encode("utf-8"))        # what the webhook will read
    if (txn.amount, txn.account_no, txn.value_date, txn.txn_type) != \
            (amount, account_no, value_date, "RETURN" if returned else "CREDIT"):
        raise TestInputError("The payload built does not read back the same (adapter changed?)")
    ts = str(int(time.time()))
    key = _secrets.token_bytes(32) if scenario == "bad_signature" else secret
    if scenario == "bad_signature":
        note = "signed with a random key, not the bank's secret"
    signature = sign(key, ts, body.encode("utf-8"))
    log.info("TEST PAGE prepared %s %s scenario=%s amount=%s", bank, txn_id, scenario, amount)
    return {"txn_id": txn_id, "ref": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "path": f"webhooks/{SLUG_OF[bank]}", "body": body,
            "headers": {"Content-Type": "application/json", "X-Timestamp": ts, "X-Signature": signature},
            "sent": {"bank": bank, "account": account_no, "amount": format(amount, "f"),
                     "cheque_no": txn.cheque_no, "value_date": value_date.isoformat(),
                     "txn_type": txn.txn_type, "scenario_label": SCENARIOS[scenario], "note": note},
            "form": {"bank": bank, "use_id": use_id if scenario != "unknown_account" else None,
                     "amount": format(amount, "f"), "cheque_no": cheque or "",
                     "value_date": value_date.isoformat()}}


# ================================================================ page
def _page(st: dict[str, Any], s: Any, base: str) -> str:
    e = html.escape
    if st["ok"]:
        mode = st["mode"]
        status = (f'<span class="ok">Connected OK</span> to MySQL TEST database <b>{e(st["database"])}</b> '
                  f'on {e(st["host"])}')
        mode_note = ("a clean match WILL set the test receipt to CLEARED" if mode == "WRITE"
                     else f"nothing is changed ({e(st['shadow_reason'])})")
    else:
        mode, status = "?", f'<span class="bad">Not connected</span>: {e(st["error"])}'
        mode_note = ""
    banks = "".join(f'<option value="{b}">{b}</option>' for b in SLUG_OF)
    accts = ""
    if s is not None:
        accts = "".join(f'<option value="{u}" data-bank="{e(b)}">{e(b)} {e(a)} (use id {u})</option>'
                        for u, (b, a) in sorted(_accounts(s).items(), key=lambda x: (x[1][0], x[0])))
    scen = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in SCENARIOS.items())
    boxes = "".join(f'<div class="box" id="flow-{k}"><b>{label}</b><small></small></div>'
                    + ('<div class="arrow">&rarr;</div>' if k != "result" else "")
                    for k, label in (("bank", "Bank"), ("matcher", "Matcher"),
                                     ("database", "Test database (MySQL)"), ("result", "Result")))
    b = e(base)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Payment Clearing matcher: test</title>
<link rel="stylesheet" href="{b}/test/test.css">
</head><body data-base="{b}">
<header>
  <h1>Payment Clearing matcher <small>test environment (MySQL, no Oracle)</small></h1>
  <div class="mode mode-{e(mode)}">{e(mode)}</div>
  <div class="status">{status}<br><small>{mode_note}</small></div>
</header>
<section id="flow" class="flow">{boxes}</section>
<main>
<section class="card wide">
  <h2>Test receipts <button id="refresh" type="button">Refresh</button>
      <button id="reset" type="button" class="secondary">Reset test data</button></h2>
  <div id="totals" class="totals">Loading…</div>
  <div class="scroll"><table id="receipts"><thead><tr>
    <th>Receipt id</th><th>Number</th><th>Customer</th><th class="num">Amount</th><th>Bank account</th>
    <th>Cheque</th><th>Deposit date</th><th>Status</th></tr></thead>
    <tbody></tbody></table></div>
  <p class="hint">Click a receipt to prefill "Bank sends payment" and show its history.</p>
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
  <h2>Receipt history <small>(ar_cash_receipt_history_all, ar_distributions_all)</small></h2>
  <div id="detail"><p class="hint">The matched (or clicked) receipt's status rows.</p></div>
</section>
<section class="card wide">
  <h2>Webhook log <small>(webhook_log: every request answered, also from Postman)</small>
      <button id="reloadlog" type="button">Refresh</button></h2>
  <div class="scroll"><table id="log"><thead><tr><th>Received</th><th>Bank</th><th>Txn</th><th>HTTP</th>
  <th>Decision</th><th>Receipt</th><th>Reason</th></tr></thead><tbody></tbody></table></div>
</section>
</main>
<script src="{b}/test/test.js"></script>
</body></html>
"""


def _base(request: Request) -> str:
    return str(request.scope.get("root_path") or "").rstrip("/")


@router.get("/", include_in_schema=False)
def home(request: Request) -> Response:
    """{prefix}/ opens the test page."""
    return RedirectResponse(_base(request) + "/test", status_code=303)


@router.get("/test", include_in_schema=False)
async def test_page(request: Request) -> Response:
    if (denied := _checked(request)) is not None:
        return denied
    st = await run_in_threadpool(_status)
    try:
        s = db_mysql.current_settings()
    except Exception:  # noqa: BLE001
        s = None
    return _secure(HTMLResponse(_page(st, s, _base(request))))


@router.get("/test/test.js", include_in_schema=False)
def test_js(request: Request) -> Response:
    if (denied := _checked(request)) is not None:
        return denied
    return _secure(Response((_STATIC / "testpage.js").read_text(encoding="utf-8"),
                            media_type="text/javascript; charset=utf-8"))


@router.get("/test/test.css", include_in_schema=False)
def test_css(request: Request) -> Response:
    if (denied := _checked(request)) is not None:
        return denied
    return _secure(Response((_STATIC / "testpage.css").read_text(encoding="utf-8"),
                            media_type="text/css; charset=utf-8"))


def _db_error(exc: Exception) -> Response:
    log.error("TEST PAGE database error: %s", exc)
    return _json({"error": f"The MySQL test database could not be read: {exc}"}, 503)


@router.get("/test/api/receipts", include_in_schema=False)
def api_receipts(request: Request) -> Response:
    if (denied := _checked(request)) is not None:
        return denied
    try:
        return _json(_receipts())
    except Exception as exc:  # noqa: BLE001
        return _db_error(exc)


@router.get("/test/api/receipt/{rid}", include_in_schema=False)
def api_receipt(rid: int, request: Request) -> Response:
    if (denied := _checked(request)) is not None:
        return denied
    try:
        return _json(_receipt(rid))
    except Exception as exc:  # noqa: BLE001
        return _db_error(exc)


@router.get("/test/api/log", include_in_schema=False)
def api_log(request: Request) -> Response:
    if (denied := _checked(request)) is not None:
        return denied
    try:
        return _json(_log())
    except Exception as exc:  # noqa: BLE001
        return _db_error(exc)


@router.get("/test/api/result/{ref}", include_in_schema=False)
def api_result(ref: str, request: Request) -> Response:
    if (denied := _checked(request)) is not None:
        return denied
    if len(ref) != 64 or any(c not in "0123456789abcdef" for c in ref):
        return _json({"error": "Not a request reference"}, 400)
    try:
        view = _result(ref)
    except Exception as exc:  # noqa: BLE001
        return _db_error(exc)
    return _json(view) if view else _json({"error": "No answer recorded for this request yet"}, 404)


async def _json_body(request: Request) -> dict[str, Any] | Response:
    """A JSON object body. Requiring application/json means another site can't post it."""
    if not request.headers.get("content-type", "").startswith("application/json"):
        return _json({"error": "Content-Type must be application/json"}, 415)
    try:
        req = json.loads(await request.body() or b"{}")
    except ValueError:
        req = None
    return req if isinstance(req, dict) else _json({"error": "Body must be a JSON object"}, 400)


@router.post("/test/api/sign", include_in_schema=False)
async def api_sign(request: Request) -> Response:
    if (denied := _checked(request)) is not None:
        return denied
    req = await _json_body(request)
    if isinstance(req, Response):
        return req
    try:
        return _json(await run_in_threadpool(prepare, req))
    except TestInputError as exc:
        return _json({"error": str(exc)}, 400)
    except Exception as exc:  # noqa: BLE001
        return _db_error(exc)


@router.post("/test/api/reset", include_in_schema=False)
async def api_reset(request: Request) -> Response:
    """Delete the test receipts and add fresh ones dated today (webhook_log is kept)."""
    if (denied := _checked(request)) is not None:
        return denied
    req = await _json_body(request)
    if isinstance(req, Response):
        return req
    try:
        day, rows = await run_in_threadpool(manage_mysql.seed_receipts, True)
    except Exception as exc:  # noqa: BLE001
        return _db_error(exc)
    log.info("TEST PAGE reset: %d test receipts dated %s", len(rows), day)
    return _json({"added": len(rows), "date": day.isoformat()})
