"""Daily bank statement reconciliation.

A statement is one CSV per bank account per day, with this header:

    statement_date,bank,account_no,txn_ref,value_date,type,amount,cheque_no,description

type is CREDIT, CHEQUE_RETURNED or OTHER_DEBIT (bank charges etc., listed but not
compared). amount is positive, e.g. 750000.00 (no commas, never a float).

Each import is checked against the bank transactions the webhook delivered for that
account and value date (matched on bank + txn_ref = txn_id):

  RECON_MISSING_WEBHOOK   on the statement, never received by webhook. Stored as a
                          bank txn with source STATEMENT; finance can clear it manually
                          (same rules as any manual clear: exact amount, bank, account).
  RECON_NOT_IN_STATEMENT  received by webhook, not on the statement.
  RECON_AMOUNT_MISMATCH   same reference, different amount.
  RECON_DETAIL_MISMATCH   same reference, different type, cheque no. or value date.

Every difference becomes a HIGH review item. Re-importing a statement never creates
a second item for the same (bank, txn, difference). The whole import is one
transaction: a file with any error changes nothing.
"""

import csv
import hashlib
import io
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from . import db
from .config import ACCOUNTS
from .matching import decide
from .models import BankTxn
from .money import to_decimal
from .workdays import DEFAULT_HOLIDAYS

HEADER = ["statement_date", "bank", "account_no", "txn_ref", "value_date", "type", "amount",
          "cheque_no", "description"]
LINE_TYPES = ("CREDIT", "CHEQUE_RETURNED", "OTHER_DEBIT")
MAX_FILE_BYTES = 1024 * 1024
MAX_LINES = 5000


class StatementError(ValueError):
    """The file was refused; nothing was imported."""


@dataclass(frozen=True)
class Line:
    line_no: int
    txn_ref: str
    value_date: date
    line_type: str
    amount: Decimal
    cheque_no: str | None
    description: str | None

    def as_json(self, s: "Statement") -> str:
        return json.dumps({"source": "statement", "file": s.file_name, "line": self.line_no,
                           "txn_ref": self.txn_ref, "value_date": self.value_date.isoformat(),
                           "type": self.line_type, "amount": f"{self.amount:.2f}",
                           "cheque_no": self.cheque_no, "description": self.description})


@dataclass
class Statement:
    bank: str
    account_no: str
    account_type: str
    statement_date: date
    file_name: str
    sha256: str
    lines: list[Line] = field(default_factory=list)

    @property
    def credits(self) -> list[Line]:
        return [ln for ln in self.lines if ln.line_type == "CREDIT"]

    @property
    def credits_total(self) -> Decimal:
        return sum((ln.amount for ln in self.credits), Decimal("0.00"))


@dataclass
class ImportResult:
    run_id: int
    bank: str
    account_no: str
    statement_date: date
    lines: int
    matched: int
    differences: dict[str, int]
    new_review_items: int
    credits_total: Decimal

    @property
    def differences_n(self) -> int:
        return sum(self.differences.values())


# ---------------------------------------------------------------- parsing
def parse_statement(data: bytes, file_name: str) -> Statement:
    if len(data) > MAX_FILE_BYTES:
        raise StatementError(f"File is larger than {MAX_FILE_BYTES // 1024} KB.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise StatementError("File is not UTF-8 text.") from None
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows or [c.strip().lower() for c in rows[0]] != HEADER:
        raise StatementError("First line must be the header: " + ",".join(HEADER))
    if len(rows) - 1 > MAX_LINES:
        raise StatementError(f"More than {MAX_LINES} lines.")

    errors: list[str] = []
    stmt: Statement | None = None
    seen: set[str] = set()
    for n, row in enumerate(rows[1:], start=2):
        if len(row) != len(HEADER):
            errors.append(f"line {n}: expected {len(HEADER)} columns, got {len(row)}")
            continue
        f = dict(zip(HEADER, (c.strip() for c in row)))
        try:
            sdate = date.fromisoformat(f["statement_date"])
            vdate = date.fromisoformat(f["value_date"])
        except ValueError:
            errors.append(f"line {n}: dates must look like 2026-12-14")
            continue
        bank, acct = f["bank"].upper(), f["account_no"]
        if (bank, acct) not in ACCOUNTS:
            errors.append(f"line {n}: {bank} {acct} is not one of the company's accounts")
            continue
        if stmt is None:
            stmt = Statement(bank, acct, ACCOUNTS[(bank, acct)], sdate, file_name,
                             hashlib.sha256(data).hexdigest())
        elif (bank, acct, sdate) != (stmt.bank, stmt.account_no, stmt.statement_date):
            errors.append(f"line {n}: one file must cover one account and one statement date")
            continue
        ltype = f["type"].upper()
        if ltype not in LINE_TYPES:
            errors.append(f"line {n}: type must be one of {', '.join(LINE_TYPES)}")
            continue
        try:
            if "," in f["amount"]:
                raise ValueError
            amount = to_decimal(f["amount"])
            if amount <= 0:
                raise ValueError
        except (ValueError, TypeError, ArithmeticError):
            errors.append(f"line {n}: amount must be positive, like 750000.00 (no commas)")
            continue
        ref = f["txn_ref"]
        if not ref or len(ref) > 64:
            errors.append(f"line {n}: txn_ref is required (max 64 characters)")
            continue
        if ref in seen:
            errors.append(f"line {n}: txn_ref {ref} appears twice")
            continue
        seen.add(ref)
        stmt.lines.append(Line(n, ref, vdate, ltype, amount, f["cheque_no"] or None,
                               f["description"][:200] or None))
    if errors:
        raise StatementError("Statement refused, nothing imported:\n  " + "\n  ".join(errors[:20]))
    if stmt is None:
        # A header-only file still names no account; we can't tell which one it is.
        raise StatementError("The statement has no lines. (For a day with no activity, the bank "
                             "file must still name the account in at least one line.)")
    return stmt


# ---------------------------------------------------------------- comparing
def _difference(conn, s: Statement, *, txn_id: str, code: str, detail: str, actor: str, now: str,
                col_no: str | None = None, candidates: tuple[str, ...] = (),
                raw: str | None = None) -> bool:
    """Record one difference: a HIGH review item (once per bank txn + code) and an audit row."""
    db.add_audit(conn, actor=actor, action="RECON_DIFFERENCE", bank=s.bank, txn_id=txn_id,
                 col_no=col_no, decision="REVIEW", reason=f"{code}: {detail}", raw_message=raw,
                 details={"statement": s.file_name, "statement_date": s.statement_date.isoformat()})
    if db.review_exists(conn, s.bank, txn_id, code):
        return False
    db.add_review(conn, bank=s.bank, txn_id=txn_id, priority="HIGH", reason_code=code,
                  reason_detail=detail, candidates=candidates, col_no=col_no, created_at=now)
    return True


def _store_statement_txn(conn, s: Statement, ln: Line, now: str) -> tuple[str | None, tuple[str, ...], str]:
    """Save a statement line the webhook never sent, as a STATEMENT bank txn. Never clears:
    the engine's view is only shown to finance as a suggestion."""
    txn = BankTxn(bank=s.bank, txn_id=ln.txn_ref, account_no=s.account_no,
                  account_type=s.account_type, amount=ln.amount, txn_type=ln.line_type,
                  cheque_no=ln.cheque_no, value_date=ln.value_date, narration=ln.description,
                  raw_payload=ln.as_json(s))
    db.insert_bank_txn(conn, txn, received_at=now, source="STATEMENT")
    decision = decide(txn, db.collections_for_account(conn, s.bank, s.account_no), DEFAULT_HOLIDAYS)
    cands = decision.candidates or ((decision.col_no,) if decision.col_no else ())
    if decision.outcome == "CLEAR":
        hint = f"The engine would match {decision.col_no}; check it and clear it manually."
    else:
        hint = f"Engine: {decision.reason_code}."
    db.set_bank_txn_match(conn, s.bank, ln.txn_ref, "REVIEW",
                          f"RECON_MISSING_WEBHOOK: found only on the statement. {hint}")
    col_no = decision.col_no if ln.line_type == "CHEQUE_RETURNED" else None
    return col_no, tuple(cands), hint


def import_statement(conn, s: Statement, actor: str) -> ImportResult:
    """Compare one statement with what the webhook delivered; ONE transaction."""
    diffs = {"RECON_MISSING_WEBHOOK": 0, "RECON_NOT_IN_STATEMENT": 0,
             "RECON_AMOUNT_MISMATCH": 0, "RECON_DETAIL_MISMATCH": 0}
    new_items = matched = 0
    with db.transaction(conn):
        now = db.now_utc()
        run_id = db.insert_recon_run(
            conn, bank=s.bank, account_no=s.account_no, account_type=s.account_type,
            statement_date=s.statement_date, file_name=s.file_name, file_sha256=s.sha256,
            imported_at=now, imported_by=actor, lines_n=len(s.lines), credits_n=len(s.credits),
            credits_total=s.credits_total)
        on_statement: set[str] = set()

        def line(ln: Line, result: str, detail: str | None = None) -> None:
            db.insert_recon_line(conn, run_id=run_id, line_no=ln.line_no, txn_ref=ln.txn_ref,
                                 value_date=ln.value_date, line_type=ln.line_type, amount=ln.amount,
                                 cheque_no=ln.cheque_no, description=ln.description, result=result,
                                 detail=detail)

        for ln in s.lines:
            on_statement.add(ln.txn_ref)
            if ln.line_type == "OTHER_DEBIT":
                line(ln, "NOT_CHECKED", "Bank debit (charges etc.); not a dealer payment")
                continue
            stored = db.get_bank_txn(conn, s.bank, ln.txn_ref)
            if stored is None or stored["source"] == "STATEMENT":
                code = "RECON_MISSING_WEBHOOK"
                if stored is None:
                    col_no, cands, hint = _store_statement_txn(conn, s, ln, now)
                else:      # seen on an earlier import of this statement
                    col_no, cands, hint = None, (), "Already found on an earlier import."
                detail = (f"{ln.line_type} {ln.amount:,.2f} ref {ln.txn_ref} is on the {s.bank} "
                          f"statement for {s.statement_date} but was never received by webhook. "
                          + hint)
                line(ln, "MISSING_WEBHOOK", detail)
                diffs[code] += 1
                new_items += _difference(conn, s, txn_id=ln.txn_ref, code=code, detail=detail,
                                         actor=actor, now=now, col_no=col_no, candidates=cands,
                                         raw=ln.as_json(s))
                continue
            cleared_col = db.collection_cleared_by_txn(conn, s.bank, ln.txn_ref)
            if stored["account_no"] != s.account_no:
                code, result = "RECON_DETAIL_MISMATCH", "DETAIL_MISMATCH"
                detail = (f"Ref {ln.txn_ref} is on the statement of account {s.account_no}, but the "
                          f"webhook said account {stored['account_no']}.")
            elif stored["amount"] != ln.amount:
                code, result = "RECON_AMOUNT_MISMATCH", "AMOUNT_MISMATCH"
                detail = (f"Ref {ln.txn_ref}: statement says {ln.amount:,.2f}, webhook said "
                          f"{stored['amount']:,.2f} (difference {ln.amount - stored['amount']:,.2f})."
                          + (f" {cleared_col} was cleared on the webhook amount." if cleared_col else ""))
            else:
                problems = []
                if stored["txn_type"] != ln.line_type:
                    problems.append(f"type {ln.line_type} vs webhook {stored['txn_type']}")
                if (stored["cheque_no"] or None) != ln.cheque_no:
                    problems.append(f"cheque no. {ln.cheque_no or '-'} vs webhook {stored['cheque_no'] or '-'}")
                if stored["value_date"] != ln.value_date:
                    problems.append(f"value date {ln.value_date} vs webhook {stored['value_date']}")
                if not problems:
                    line(ln, "MATCHED")
                    matched += 1
                    continue
                code, result = "RECON_DETAIL_MISMATCH", "DETAIL_MISMATCH"
                detail = f"Ref {ln.txn_ref}: " + "; ".join(problems) + "."
            line(ln, result, detail)
            diffs[code] += 1
            new_items += _difference(conn, s, txn_id=ln.txn_ref, code=code, detail=detail,
                                     actor=actor, now=now, col_no=cleared_col, raw=ln.as_json(s))

        # Webhook txns for this account and day that the statement doesn't have
        for t in db.bank_txns_for_day(conn, s.bank, s.account_no, s.statement_date, source="WEBHOOK"):
            if t["txn_id"] in on_statement:
                continue
            cleared_col = db.collection_cleared_by_txn(conn, s.bank, t["txn_id"])
            detail = (f"{t['txn_type']} {t['amount']:,.2f} ref {t['txn_id']} was received by webhook "
                      f"but is NOT on the {s.bank} statement for {s.statement_date}."
                      + (f" It cleared {cleared_col}: if the money never arrived, reverse it in "
                         f"Oracle and use \"Record reversed in Oracle\"." if cleared_col else ""))
            db.insert_recon_line(conn, run_id=run_id, line_no=None, txn_ref=t["txn_id"],
                                 value_date=t["value_date"], line_type=t["txn_type"],
                                 amount=t["amount"], cheque_no=t["cheque_no"],
                                 description=t["narration"], result="NOT_IN_STATEMENT", detail=detail)
            diffs["RECON_NOT_IN_STATEMENT"] += 1
            new_items += _difference(conn, s, txn_id=t["txn_id"], code="RECON_NOT_IN_STATEMENT",
                                     detail=detail, actor=actor, now=now, col_no=cleared_col,
                                     raw=t["raw_payload"])

        total_diffs = sum(diffs.values())
        db.finish_recon_run(conn, run_id, matched, total_diffs)
        db.add_audit(conn, actor=actor, action="RECON_IMPORTED", bank=s.bank, decision="NONE",
                     reason=(f"Statement {s.file_name}: {s.bank} {s.account_no} {s.statement_date}, "
                             f"{len(s.lines)} lines, {matched} matched, {total_diffs} differences"),
                     details={"run_id": run_id, "sha256": s.sha256,
                              "credits_total": f"{s.credits_total:.2f}", "differences": diffs})
    return ImportResult(run_id, s.bank, s.account_no, s.statement_date, len(s.lines), matched,
                        diffs, new_items, s.credits_total)


def import_file(data: bytes, file_name: str, actor: str) -> ImportResult:
    stmt = parse_statement(data, file_name)
    conn = db.connect()
    try:
        return import_statement(conn, stmt, actor)
    finally:
        conn.close()


# ---------------------------------------------------------------- summary
def day_summary(conn, day: date) -> list[dict]:
    """One row per company account: the bank's statement credit total next to the
    system's cleared total, live, so finance sees at a glance whether they're equal."""
    runs = db.latest_recon_runs(conn, day)
    out = []
    for (bank, acct), atype in ACCOUNTS.items():
        run = runs.get((bank, acct))
        sys_ = db.account_day_totals(conn, bank, acct, day)
        row = {"bank": bank, "account_no": acct, "account_type": atype, "run": run, **sys_,
               "statement_total": run["credits_total"] if run else None,
               "open_n": db.open_recon_count(conn, run["run_id"], bank) if run else 0}
        if run:
            row["gap"] = run["credits_total"] - sys_["cleared_total"]
            row["equal"] = row["gap"] == 0
        else:
            row["gap"], row["equal"] = None, None
        out.append(row)
    return out
