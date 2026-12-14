"""Finance review page: server-rendered HTML (Jinja2), no JavaScript.

Pages: /login, /dashboard, /review (queue), /review/{id} (item + actions),
/cleared and /audit (read-only searches), /reconciliation (daily statements),
and /testbank (only when APP_ENV=dev; 404 otherwise).
"""

import secrets
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import auth, db, fakebank, recon, review
from .config import ACCOUNTS, BANK_SLUGS, bank_secret, is_dev
from .models import BankTxn
from .money import to_decimal

PKT = timezone(timedelta(hours=5), "PKT")      # Pakistan time, no daylight saving
LOGIN_CSRF_COOKIE = "apc_login_csrf"

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["money"] = lambda d: "" if d is None else f"{Decimal(d):,.2f}"
templates.env.filters["pkt"] = lambda s: (
    datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(PKT).strftime("%d %b %Y %H:%M")
    if s else "")

router = APIRouter()


# ---------------------------------------------------------------- helpers
def _cookie_args() -> dict[str, Any]:
    return {"httponly": True, "samesite": "strict", "path": "/"}


def _raw_session(request: Request) -> dict | None:
    return auth.session_for(request.cookies.get(auth.COOKIE_NAME))


def _current(request: Request) -> dict | None:
    """The session for every normal page. A user with a temporary password gets None,
    so every page sends them to /login, which forwards them to /change-password."""
    session = _raw_session(request)
    if session and session["must_change_password"]:
        return None
    return session


def _to_login() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _user(session: dict) -> review.User:
    return review.User(session["username"], session["full_name"], session["role"])


def _render(request: Request, name: str, session: dict | None, status: int = 200,
            **ctx: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {"me": session, "is_dev": is_dev(), **ctx},
                                      status_code=status)


def _day_range(day: date) -> tuple[str, str]:
    start = datetime.combine(day, time.min, PKT)
    end = start + timedelta(days=1)
    return (start.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
            end.astimezone(timezone.utc).isoformat(timespec="milliseconds"))


def _parse_search(col_no: str, txn_id: str, amount: str, day: str) -> tuple[dict[str, Any], str | None]:
    f: dict[str, Any] = {"col_no": col_no.strip() or None, "txn_id": txn_id.strip() or None,
                         "amount": None, "start": None, "end": None}
    try:
        if amount.strip():
            f["amount"] = to_decimal(amount.replace(",", "").strip())
        if day.strip():
            f["start"], f["end"] = _day_range(date.fromisoformat(day.strip()))
    except (ValueError, TypeError, ArithmeticError):
        return f, "Amount must look like 750000.00 and date like 2026-12-14."
    return f, None


def _with_db(fn, *args, **kwargs):
    conn = db.connect()
    try:
        return fn(conn, *args, **kwargs)
    finally:
        conn.close()


# ---------------------------------------------------------------- login / logout
@router.get("/", include_in_schema=False)
def home() -> RedirectResponse:
    return RedirectResponse("/dashboard", status_code=303)


@router.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_page(request: Request) -> Response:
    session = _raw_session(request)
    if session:
        return RedirectResponse("/change-password" if session["must_change_password"] else "/dashboard",
                                status_code=303)
    token = secrets.token_urlsafe(32)
    resp = _render(request, "login.html", None, login_csrf=token, error=None)
    resp.set_cookie(LOGIN_CSRF_COOKIE, token, max_age=1800, **_cookie_args())
    return resp


@router.post("/login", include_in_schema=False)
async def login_submit(request: Request, username: str = Form(""), password: str = Form(""),
                       csrf: str = Form("")) -> Response:
    cookie = request.cookies.get(LOGIN_CSRF_COOKIE)
    if not cookie or not csrf or not secrets.compare_digest(cookie, csrf):
        return _render(request, "login.html", None, 403, login_csrf=cookie or "",
                       error="The form expired. Please try again.")
    try:
        token, session = await run_in_threadpool(auth.login, username, password)
    except auth.LoginError as exc:
        return _render(request, "login.html", None, 401, login_csrf=cookie, error=str(exc))
    resp = RedirectResponse("/change-password" if session["must_change_password"] else "/dashboard",
                            status_code=303)
    resp.set_cookie(auth.COOKIE_NAME, token, max_age=auth.SESSION_HOURS * 3600, **_cookie_args())
    resp.delete_cookie(LOGIN_CSRF_COOKIE, path="/")
    return resp


@router.post("/logout", include_in_schema=False)
def logout(request: Request, csrf: str = Form("")) -> Response:
    session = _raw_session(request)
    if session and auth.csrf_ok(session, csrf):
        auth.logout(request.cookies.get(auth.COOKIE_NAME), session["username"])
    resp = _to_login()
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


# ---------------------------------------------------------------- change password
@router.get("/change-password", response_class=HTMLResponse, include_in_schema=False)
def change_password_page(request: Request) -> Response:
    session = _raw_session(request)
    if not session:
        return _to_login()
    return _render(request, "change_password.html", session, error=None)


@router.post("/change-password", include_in_schema=False)
def change_password_submit(request: Request, csrf: str = Form(""), current: str = Form(""),
                           new: str = Form(""), repeat: str = Form("")) -> Response:
    session = _raw_session(request)
    if not session:
        return _to_login()
    if not auth.csrf_ok(session, csrf):
        return _render(request, "change_password.html", session, 403,
                       error="Security check failed. Nothing was changed.")
    try:
        auth.change_password(request.cookies.get(auth.COOKIE_NAME), current, new, repeat)
    except auth.PasswordChangeError as exc:
        return _render(request, "change_password.html", session, 400, error=str(exc))
    return RedirectResponse("/dashboard", status_code=303)


# ---------------------------------------------------------------- dashboard
@router.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request, day: str = "") -> Response:
    session = _current(request)
    if not session:
        return _to_login()
    try:
        d = date.fromisoformat(day) if day else datetime.now(PKT).date()
    except ValueError:
        d = datetime.now(PKT).date()
    totals = _with_db(db.dashboard_totals, *_day_range(d))
    sums = {k: sum((r[k] for r in totals["rows"]), Decimal("0.00") if k.endswith("amt") else 0)
            for k in ("auto_n", "auto_amt", "manual_n", "manual_amt", "review_n", "review_amt")}
    return _render(request, "dashboard.html", session, day=d, totals=totals, sums=sums,
                   rejected_total=sum(totals["rejected"].values()))


# ---------------------------------------------------------------- review queue + item
@router.get("/review", response_class=HTMLResponse, include_in_schema=False)
def review_queue(request: Request, status: str = "OPEN") -> Response:
    session = _current(request)
    if not session:
        return _to_login()
    status = status.upper() if status.upper() in ("OPEN", "RESOLVED", "ALL") else "OPEN"
    items = _with_db(db.list_reviews, None if status == "ALL" else status)
    return _render(request, "queue.html", session, items=items, tab=status)


def _item_page(request: Request, session: dict, review_id: int, *, status: int = 200,
               error: str | None = None, msg: str | None = None) -> HTMLResponse:
    def load(conn):
        item = db.get_review(conn, review_id)
        if item is None:
            return None
        cands = []
        if item["txn_type"] == "CREDIT":
            cands = db.manual_candidates(conn, item["bank"], item["account_no"],
                                         item["account_type"], item["amount"])
        related = db.get_collection(conn, item["col_no"]) if item["col_no"] else None
        cleared_col = db.collection_cleared_by_txn(conn, item["bank"], item["txn_id"])
        history = db.audit_for_txn(conn, item["bank"], item["txn_id"])
        return item, cands, related, cleared_col, history

    loaded = _with_db(load)
    if loaded is None:
        return _render(request, "error.html", session, 404, message="No such review item.")
    item, cands, related, cleared_col, history = loaded
    return _render(request, "item.html", session, status, item=item, candidates=cands,
                   related=related, cleared_col=cleared_col, history=history,
                   allowed=review.actions_allowed(item), error=error, msg=msg)


@router.get("/review/{review_id}", response_class=HTMLResponse, include_in_schema=False)
def review_item(request: Request, review_id: int, msg: str = "") -> Response:
    session = _current(request)
    if not session:
        return _to_login()
    return _item_page(request, session, review_id, msg=msg or None)


def _act(request: Request, review_id: int, csrf: str, action) -> Response:
    session = _current(request)
    if not session:
        return _to_login()
    if not auth.csrf_ok(session, csrf):
        return _item_page(request, session, review_id, status=403,
                          error="Security check failed (the form was stale or not from this site). "
                                "Nothing was changed.")
    try:
        message = action(_user(session))
    except review.ActionError as exc:
        return _item_page(request, session, review_id, status=exc.status, error=str(exc))
    return RedirectResponse(f"/review/{review_id}?msg={quote(message)}", status_code=303)


@router.post("/review/{review_id}/clear", include_in_schema=False)
def action_clear(request: Request, review_id: int, csrf: str = Form(""), col_no: str = Form(""),
                 comment: str = Form("")) -> Response:
    return _act(request, review_id, csrf,
                lambda u: review.clear_against(review_id, col_no, comment, u))


@router.post("/review/{review_id}/reject", include_in_schema=False)
def action_reject(request: Request, review_id: int, csrf: str = Form(""),
                  comment: str = Form("")) -> Response:
    return _act(request, review_id, csrf, lambda u: review.reject_not_ours(review_id, comment, u))


@router.post("/review/{review_id}/reversal", include_in_schema=False)
def action_reversal(request: Request, review_id: int, csrf: str = Form(""),
                    comment: str = Form("")) -> Response:
    return _act(request, review_id, csrf, lambda u: review.reversal_handled(review_id, comment, u))


@router.post("/review/{review_id}/reversed-in-oracle", include_in_schema=False)
def action_reversed_in_oracle(request: Request, review_id: int, csrf: str = Form(""),
                              reversal_ref: str = Form(""), comment: str = Form("")) -> Response:
    return _act(request, review_id, csrf,
                lambda u: review.record_reversed(review_id, reversal_ref, comment, u))


@router.post("/review/{review_id}/explain", include_in_schema=False)
def action_explain(request: Request, review_id: int, csrf: str = Form(""),
                   comment: str = Form("")) -> Response:
    return _act(request, review_id, csrf, lambda u: review.explain_difference(review_id, comment, u))


# ---------------------------------------------------------------- read-only searches
@router.get("/cleared", response_class=HTMLResponse, include_in_schema=False)
def cleared(request: Request, col_no: str = "", txn_id: str = "", amount: str = "",
            day: str = "") -> Response:
    session = _current(request)
    if not session:
        return _to_login()
    f, error = _parse_search(col_no, txn_id, amount, day)
    rows = [] if error else _with_db(db.search_cleared, **f)
    return _render(request, "cleared.html", session, rows=rows, error=error,
                   q={"col_no": col_no, "txn_id": txn_id, "amount": amount, "day": day})


@router.get("/audit", response_class=HTMLResponse, include_in_schema=False)
def audit(request: Request, col_no: str = "", txn_id: str = "", amount: str = "",
          day: str = "") -> Response:
    session = _current(request)
    if not session:
        return _to_login()
    f, error = _parse_search(col_no, txn_id, amount, day)
    rows = [] if error else _with_db(db.search_audit, **f)
    return _render(request, "audit.html", session, rows=rows, error=error,
                   q={"col_no": col_no, "txn_id": txn_id, "amount": amount, "day": day})



# ---------------------------------------------------------------- reconciliation
def _day_or_today(day: str) -> date:
    try:
        return date.fromisoformat(day) if day else datetime.now(PKT).date()
    except ValueError:
        return datetime.now(PKT).date()


def _recon_page(request: Request, session: dict, d: date, *, status: int = 200,
                error: str | None = None, msg: str | None = None) -> HTMLResponse:
    rows = _with_db(recon.day_summary, d)
    imported = [r for r in rows if r["run"]]
    totals = {
        "statement": sum((r["statement_total"] for r in imported), Decimal("0.00")),
        "cleared": sum((r["cleared_total"] for r in imported), Decimal("0.00")),
        "differences": sum(r["run"]["differences_n"] for r in imported),
        "open": sum(r["open_n"] for r in imported),
        "matched": sum(r["run"]["matched_n"] for r in imported),
    }
    totals["gap"] = totals["statement"] - totals["cleared"]
    return _render(request, "reconciliation.html", session, status, day=d, rows=rows,
                   imported=len(imported), totals=totals, error=error, msg=msg)


@router.get("/reconciliation", response_class=HTMLResponse, include_in_schema=False)
def reconciliation(request: Request, day: str = "", msg: str = "") -> Response:
    session = _current(request)
    if not session:
        return _to_login()
    return _recon_page(request, session, _day_or_today(day), msg=msg or None)


@router.post("/reconciliation/upload", include_in_schema=False)
async def reconciliation_upload(request: Request, csrf: str = Form(""), day: str = Form(""),
                                statement: UploadFile = File(...)) -> Response:
    session = await run_in_threadpool(_current, request)
    if not session:
        return _to_login()
    d = _day_or_today(day)
    if not auth.csrf_ok(session, csrf):
        return await run_in_threadpool(_recon_page, request, session, d, status=403,
                                       error="Security check failed. Nothing was imported.")
    if session["role"] != "APPROVER":
        return await run_in_threadpool(_recon_page, request, session, d, status=403,
                                       error="Only an APPROVER can import a statement.")
    data = await statement.read(recon.MAX_FILE_BYTES + 1)
    name = Path(statement.filename or "statement.csv").name[:120]
    try:
        result = await run_in_threadpool(recon.import_file, data, name, session["username"])
    except recon.StatementError as exc:
        return await run_in_threadpool(_recon_page, request, session, d, status=400, error=str(exc))
    message = (f"Imported {name}: {result.bank} {result.account_no}, {result.lines} lines, "
               f"{result.matched} matched, {result.differences_n} differences "
               f"({result.new_review_items} new HIGH review items).")
    return RedirectResponse(f"/reconciliation?day={result.statement_date.isoformat()}"
                            f"&msg={quote(message)}", status_code=303)


@router.get("/reconciliation/run/{run_id}", response_class=HTMLResponse, include_in_schema=False)
def reconciliation_run(request: Request, run_id: int) -> Response:
    session = _current(request)
    if not session:
        return _to_login()

    def load(conn):
        run = db.get_recon_run(conn, run_id)
        if run is None:
            return None
        lines = db.recon_lines_for_run(conn, run_id)
        items = db.recon_review_items(conn, run["bank"], [ln["txn_ref"] for ln in lines])
        totals = db.account_day_totals(conn, run["bank"], run["account_no"], run["statement_date"])
        return run, lines, items, totals

    loaded = _with_db(load)
    if loaded is None:
        return _render(request, "error.html", session, 404, message="No such reconciliation run.")
    run, lines, items, totals = loaded
    return _render(request, "recon_run.html", session, run=run, lines=lines, items=items,
                   totals=totals, gap=run["credits_total"] - totals["cleared_total"])


# ---------------------------------------------------------------- test bank (APP_ENV=dev only)
def _not_found(request: Request, session: dict | None) -> HTMLResponse:
    return _render(request, "error.html", session, 404, message="Page not found.")


def _testbank_page(request: Request, session: dict, *, status: int = 200, error: str | None = None,
                   msg: str | None = None, results: list | None = None,
                   form: dict | None = None) -> HTMLResponse:
    def load(conn):
        return db.collections_for_picker(conn), fakebank.page_cases(conn)
    records, cases = _with_db(load)
    return _render(request, "testbank.html", session, status, records=records,
                   cases=[(k, v[0]) for k, v in cases.items()], accounts=sorted(ACCOUNTS.items()),
                   error=error, msg=msg, results=results or [],
                   form=form or {"value_date": datetime.now(PKT).date().isoformat()})


@router.get("/testbank", response_class=HTMLResponse, include_in_schema=False)
def testbank(request: Request, msg: str = "") -> Response:
    session = _current(request)
    if not is_dev():
        return _not_found(request, session)
    if not session:
        return _to_login()
    return _testbank_page(request, session, msg=msg or None)


def _manual_msg(f: dict) -> fakebank.Msg:
    """A message from the manual form; ValueError with a plain message if invalid."""
    bank, _, acct = f["account"].partition("|")
    if (bank, acct) not in ACCOUNTS:
        raise ValueError("Pick one of the company accounts.")
    try:
        amount = to_decimal(f["amount"].replace(",", "").strip())
    except (ValueError, TypeError, ArithmeticError):
        raise ValueError("Amount must look like 750000.00.") from None
    if amount <= 0:
        raise ValueError("Amount must be positive.")
    try:
        vdate = date.fromisoformat(f["value_date"])
    except ValueError:
        raise ValueError("Date must look like 2026-12-14.") from None
    if f["txn_type"] not in ("CREDIT", "CHEQUE_RETURNED"):
        raise ValueError("Type must be credit or returned cheque.")
    chq = f["cheque_no"].strip() or None
    if chq and (len(chq) > 20 or not chq.isalnum()):
        raise ValueError("Cheque no. must be letters and digits (max 20).")
    m = fakebank.Msg(bank=bank, txn_id=fakebank.new_txn_id(bank), account_no=acct,
                     account_type=ACCOUNTS[(bank, acct)], amount=amount, value_date=vdate,
                     txn_type=f["txn_type"], cheque_no=chq, drawee_bank="MCB" if chq else None,
                     narration="Test bank page")
    BankTxn(bank=m.bank, txn_id=m.txn_id, account_no=m.account_no, account_type=m.account_type,
            amount=m.amount, txn_type=m.txn_type)            # same validation as the matcher
    return m


@router.post("/testbank/send", include_in_schema=False)
def testbank_send(request: Request, csrf: str = Form(""), mode: str = Form("manual"),
                  account: str = Form(""), amount: str = Form(""), cheque_no: str = Form(""),
                  value_date: str = Form(""), txn_type: str = Form("CREDIT"),
                  col_no: str = Form(""), case: str = Form("")) -> Response:
    session = _current(request)
    if not is_dev():
        return _not_found(request, session)
    if not session:
        return _to_login()
    form = {"account": account, "amount": amount, "cheque_no": cheque_no, "value_date": value_date,
            "txn_type": txn_type, "col_no": col_no, "case": case}
    if not auth.csrf_ok(session, csrf):
        return _testbank_page(request, session, status=403, form=form,
                              error="Security check failed. Nothing was sent.")
    missing = [b for b in BANK_SLUGS.values() if bank_secret(b) is None]
    if missing:
        return _testbank_page(request, session, status=500, form=form,
                              error=f"No secret for {', '.join(missing)} in .env. "
                                    "Run: python -m app.manage make-env")
    try:
        if mode == "manual":
            m = _manual_msg(form)
            cases = [fakebank.Case(f"manual: {m.summary()}", m, 200, "-")]
        elif mode == "record":
            c = _with_db(db.find_collection, col_no.strip())
            if c is None:
                raise ValueError("Pick a record.")
            cases = [fakebank.Case(f"payment for {c.col_no} ({c.status})",
                                   fakebank.msg_for_record(c), 200, "-")]
        elif mode == "case":
            named = _with_db(fakebank.page_cases)
            if case not in named:
                raise ValueError("Pick a tricky case.")
            cases = named[case][1]
        else:
            raise ValueError("Unknown mode.")
    except ValueError as exc:
        return _testbank_page(request, session, status=400, form=form, error=str(exc))
    # Through the real webhook over HTTP: signature, timestamp, adapter, matching, audit
    fakebank.run_cases(str(request.base_url).rstrip("/"), cases)
    results = [{"label": c.label, "bank": (c.bank_slug or (c.msg.bank if c.msg else "")).upper(),
                "sent": c.msg.summary() if c.msg else "", "got_http": c.got_http, "got": c.got,
                "got_label": c.got_label,
                "expected": c.expected_label if c.expect != "-" else "",
                "ok": c.ok if c.expect != "-" else None} for c in cases]
    return _testbank_page(request, session, results=results, form=form)


@router.post("/testbank/reset", include_in_schema=False)
def testbank_reset(request: Request, csrf: str = Form(""), confirm: str = Form("")) -> Response:
    session = _current(request)
    if not is_dev():
        return _not_found(request, session)
    if not session:
        return _to_login()
    if not auth.csrf_ok(session, csrf):
        return _testbank_page(request, session, status=403,
                              error="Security check failed. Nothing was reset.")
    if session["role"] != "APPROVER":
        return _testbank_page(request, session, status=403,
                              error="Only an APPROVER can reset the demo data.")
    if confirm != "yes":
        return _testbank_page(request, session, status=400,
                              error="Tick the box to confirm. Nothing was reset.")
    try:
        stats = db.reset_demo_data(actor=session["username"])
    except db.SeedCheckError as exc:
        return _testbank_page(request, session, status=500, error=str(exc))
    message = (f"Demo data reset: {stats['remitted_count']} REMITTED records "
               f"({stats['remitted_total']:,}), all bank transactions, review items, "
               f"reconciliations and audit rows cleared. Logins kept.")
    return RedirectResponse(f"/testbank?msg={quote(message)}", status_code=303)
