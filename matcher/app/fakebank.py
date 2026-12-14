"""Fake bank simulator: sends signed notifications to the matcher, in each bank's format.

  python -m app.fakebank one COL-10001     send one payment that matches a seed record
  python -m app.fakebank batch 10          send 10 payments for random REMITTED records
  python -m app.fakebank tricky            send the tricky cases (no pass/fail check)
  python -m app.fakebank scenario          full scripted run with expected results;
                                           exits 1 if any result differs
  python -m app.fakebank statement --date 2026-12-11 [--differences]
                                           write that day's bank statements (CSV, one per
                                           account with activity) to statements/<date>/;
                                           --differences adds deliberate differences
Options: --url http://127.0.0.1:8000 (default), --seed N (batch only)

Run `python -m app.manage reset-db` before `scenario`: it expects the fresh seed data.
"""

import argparse
import csv
import io
import json
import random
import sys
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx

from . import db
from .config import ACCOUNTS, BANK_SLUGS, STATEMENTS_DIR, bank_secret
from .models import Collection
from .money import to_paisa
from .security import sign
from .workdays import add_working_days

SLUG_OF = {code: slug for slug, code in BANK_SLUGS.items()}
DEFAULT_URL = "http://127.0.0.1:8000"


# ---------------------------------------------------------------- canonical message
@dataclass(frozen=True)
class Msg:
    """What the fake bank wants to say, before it is written in that bank's format."""

    bank: str
    txn_id: str
    account_no: str
    account_type: str            # CD / PLS
    amount: Decimal
    value_date: date
    txn_type: str = "CREDIT"     # CREDIT / CHEQUE_RETURNED
    cheque_no: str | None = None
    drawee_bank: str | None = None
    currency: str = "PKR"
    narration: str = ""

    def summary(self) -> str:
        what = "RETURN" if self.txn_type == "CHEQUE_RETURNED" else "credit"
        chq = f" chq {self.cheque_no}" if self.cheque_no else ""
        return f"{what} {self.amount:,}{chq} -> {self.account_no}/{self.account_type}"


def new_txn_id(bank: str) -> str:
    return f"{bank}-{uuid.uuid4().hex[:10].upper()}"


def msg_for_record(c: Collection) -> Msg:
    """A credit that should match seed record c (value date: 1 working day after base)."""
    base = c.maturity_date if c.payment_mode == "CHEQUE" else c.receipt_date
    return Msg(
        bank=c.remit_bank,
        txn_id=c.bank_ref or new_txn_id(c.remit_bank),   # matcher rule: bank_ref == txn_id
        account_no=c.remit_account, account_type=c.account_type, amount=c.amount,
        value_date=add_working_days(base, 1),
        cheque_no=c.cheque_no if c.payment_mode == "CHEQUE" else None,
        drawee_bank=c.customer_bank if c.payment_mode == "CHEQUE" else None,
        narration=f"{c.payment_mode} {c.customer}")


# ---------------------------------------------------------------- per-bank formats
def _iso(d: date) -> str:
    return d.isoformat()


def encode_abl(m: Msg) -> dict:
    return {"txnRef": m.txn_id, "accountNumber": m.account_no, "accountType": m.account_type,
            "amount": f"{m.amount:.2f}", "currency": m.currency,
            "type": "CREDIT" if m.txn_type == "CREDIT" else "CHQ_RETURN",
            "chequeNo": m.cheque_no, "draweeBank": m.drawee_bank, "valueDate": _iso(m.value_date),
            "postedAt": f"{_iso(m.value_date)}T10:15:00+05:00", "narration": m.narration}


def encode_ubl(m: Msg) -> dict:
    return {"transaction": {"id": m.txn_id, "type": "CR" if m.txn_type == "CREDIT" else "RET",
                            "amount_paisa": to_paisa(m.amount), "currency": m.currency,
                            "value_date": m.value_date.strftime("%Y%m%d"),
                            "timestamp": f"{_iso(m.value_date)}T11:00:00+05:00"},
            "account": {"number": m.account_no,
                        "category": "CURRENT" if m.account_type == "CD" else "PLS_SAVING"},
            "instrument": ({"kind": "CHEQUE", "number": m.cheque_no, "drawee": m.drawee_bank}
                           if m.cheque_no else None),
            "remarks": m.narration}


def encode_hbl(m: Msg) -> dict:
    if m.txn_type == "CHEQUE_RETURNED":
        code, dr_cr = "RTN", "D"
    else:
        code, dr_cr = ("CLG" if m.cheque_no else "CSH"), "C"
    return {"TXN_ID": m.txn_id, "ACCT_NO": m.account_no, "ACCT_TYPE": m.account_type,
            "TXN_AMT": f"{m.amount:,.2f}", "CCY": m.currency, "DR_CR": dr_cr, "TXN_CODE": code,
            "CHQ_NO": m.cheque_no, "DRAWEE": m.drawee_bank,
            "VALUE_DT": m.value_date.strftime("%d-%m-%Y"),
            "TXN_DTTM": f"{m.value_date.strftime('%d-%m-%Y')} 12:30:00", "NARR": m.narration}


def encode_js(m: Msg) -> dict:
    return {"event": "account.credited" if m.txn_type == "CREDIT" else "cheque.returned",
            "event_id": str(uuid.uuid4()),
            "occurred_at": f"{_iso(m.value_date)}T09:45:00+05:00",
            "data": {"txn_ref": m.txn_id,
                     "account": {"number": m.account_no,
                                 "product": "CURRENT_DEPOSIT" if m.account_type == "CD" else "PLS_SAVINGS"},
                     "money": {"value": f"{m.amount:.2f}", "currency": m.currency},
                     "cheque": {"serial": m.cheque_no, "bank": m.drawee_bank} if m.cheque_no else None,
                     "booking_date": _iso(m.value_date), "value_date": _iso(m.value_date),
                     "description": m.narration}}


def encode_meezan(m: Msg) -> dict:
    returned = m.txn_type == "CHEQUE_RETURNED"
    return {"MsgId": str(uuid.uuid4()), "NtryRef": m.txn_id,
            "Acct": {"Id": m.account_no, "Tp": "CACC" if m.account_type == "CD" else "SVGS"},
            "Amt": {"Ccy": m.currency, "Value": f"{m.amount:.2f}"},
            "CdtDbtInd": "DBIT" if returned else "CRDT", "RtrInd": returned,
            "ValDt": _iso(m.value_date), "BookgDtTm": f"{_iso(m.value_date)}T14:00:00+05:00",
            "ChqNb": m.cheque_no, "DrweBk": m.drawee_bank, "AddtlInf": m.narration}


def encode_bok(m: Msg) -> dict:
    # BOK sends the amount as a raw JSON number (see body_for: written without quotes)
    return {"ref_no": m.txn_id, "acc": m.account_no, "acc_type": m.account_type.lower(),
            "amt": m.amount, "ccy": m.currency,
            "txn": "credit" if m.txn_type == "CREDIT" else "return",
            "chq": m.cheque_no, "chq_bank": m.drawee_bank,
            "val_date": m.value_date.strftime("%Y/%m/%d"), "time": "15:20:00", "memo": m.narration}


ENCODERS = {"ABL": encode_abl, "UBL": encode_ubl, "HBL": encode_hbl,
            "JS": encode_js, "MEEZAN": encode_meezan, "BOK": encode_bok}


def body_for(m: Msg, drop: tuple[str, ...] = ()) -> bytes:
    payload = ENCODERS[m.bank](m)
    for key in drop:
        payload.pop(key, None)
    if m.bank == "BOK" and "amt" in payload:
        # Write the Decimal's exact digits as a bare JSON number (no float involved)
        amt = f"{payload['amt']:.2f}"
        payload["amt"] = "__AMT__"
        return json.dumps(payload).replace('"__AMT__"', amt).encode("utf-8")
    return json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------- sending
def _post(url: str, **kwargs):
    """The one place that makes the HTTP call (tests replace it)."""
    return httpx.post(url, **kwargs)


def send(url: str, bank_slug: str, body: bytes, *, secret: bytes | None,
         timestamp: int | None = None, bad_signature: bool = False,
         omit_signature: bool = False) -> tuple[int, dict]:
    ts = str(timestamp if timestamp is not None else int(time.time()))
    headers = {"Content-Type": "application/json", "X-Timestamp": ts}
    if not omit_signature:
        sig = sign(secret or b"x" * 32, ts, body)
        if bad_signature:
            sig = sign(b"not-the-real-secret-not-the-real", ts, body)
        headers["X-Signature"] = sig
    r = _post(f"{url}/webhooks/{bank_slug}", content=body, headers=headers, timeout=10)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {"raw": r.text}


@dataclass
class Case:
    label: str
    msg: Msg | None
    expect_http: int
    expect: str                       # decision, or rejection code
    expect_col: str | None = None
    expect_priority: str | None = None
    bank_slug: str | None = None      # override (unknown bank)
    body: bytes | None = None         # override body
    ts_offset: int = 0
    bad_signature: bool = False
    omit_signature: bool = False
    got: dict = field(default_factory=dict)
    got_http: int = 0

    def run(self, url: str) -> None:
        bank = self.msg.bank if self.msg else "ABL"
        slug = self.bank_slug or SLUG_OF[bank]
        body = self.body if self.body is not None else body_for(self.msg)
        self.got_http, self.got = send(url, slug, body, secret=bank_secret(bank),
                                       timestamp=int(time.time()) + self.ts_offset,
                                       bad_signature=self.bad_signature,
                                       omit_signature=self.omit_signature)

    @property
    def got_label(self) -> str:
        g = self.got
        if self.got_http != 200:
            return f"{self.got_http} {g.get('code', '')}"
        txt = f"200 {g.get('decision')}"
        if g.get("decision") != "CLEARED":
            txt += f" {g.get('reason_code')}"
        if g.get("col_no"):
            txt += f" {g['col_no']}"
        if g.get("priority") == "HIGH":
            txt += " [HIGH]"
        return txt

    @property
    def expected_label(self) -> str:
        txt = f"{self.expect_http} {self.expect}"
        if self.expect_col:
            txt += f" {self.expect_col}"
        if self.expect_priority == "HIGH":
            txt += " [HIGH]"
        return txt

    @property
    def ok(self) -> bool:
        g = self.got
        if self.got_http != self.expect_http:
            return False
        if self.got_http != 200:
            return g.get("code") == self.expect
        if self.expect in ("CLEARED", "DUPLICATE"):
            ok = g.get("decision") == self.expect
        else:
            ok = g.get("decision") == "REVIEW" and g.get("reason_code") == self.expect
        if self.expect_col:
            ok = ok and g.get("col_no") == self.expect_col
        if self.expect_priority:
            ok = ok and g.get("priority") == self.expect_priority
        return ok


def print_table(cases: list[Case], check: bool) -> None:
    rows = [("#", "Case", "Bank", "Sent", "Expected" if check else "", "Matcher said", "OK" if check else "")]
    for i, c in enumerate(cases, 1):
        bank = (c.bank_slug or (c.msg.bank if c.msg else "")).upper()
        sent = c.msg.summary() if c.msg else ""
        rows.append((str(i), c.label, bank, sent, c.expected_label if check else "", c.got_label,
                     ("PASS" if c.ok else "FAIL") if check else ""))
    widths = [max(len(r[k]) for r in rows) for k in range(len(rows[0]))]
    for n, r in enumerate(rows):
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())
        if n == 0:
            print("  ".join("-" * w for w in widths))


# ---------------------------------------------------------------- scenarios
def _rec(conn, col_no: str) -> Collection:
    c = db.find_collection(conn, col_no)
    if c is None:
        raise SystemExit(f"{col_no} not found; run: python -m app.manage reset-db")
    return c


def tricky_cases(conn) -> list[Case]:
    """Wrong amount, bad signature, old timestamp, duplicate, returned cheque, unknown account."""
    abl1 = msg_for_record(_rec(conn, "COL-10001"))
    abl2 = msg_for_record(_rec(conn, "COL-10002"))
    hbl19 = msg_for_record(_rec(conn, "COL-10019"))
    js25 = msg_for_record(_rec(conn, "COL-10025"))
    hbl16 = msg_for_record(_rec(conn, "COL-10016"))
    ubl9 = msg_for_record(_rec(conn, "COL-10009"))
    abl1_body = body_for(abl1)
    return [
        Case("valid payment (cleared next)", abl1, 200, "CLEARED", "COL-10001", body=abl1_body),
        Case("duplicate (bank retry, same body)", abl1, 200, "DUPLICATE", body=abl1_body),
        Case("wrong amount (+1.00)", replace(hbl19, amount=hbl19.amount + 1, txn_id=new_txn_id("HBL")),
             200, "NO_MATCH"),
        Case("unknown account", replace(ubl9, account_no="2002009999", txn_id=new_txn_id("UBL")),
             200, "NO_MATCH"),
        Case("bad signature", abl2, 401, "BAD_SIGNATURE", bad_signature=True),
        Case("  same payment, correctly signed", abl2, 200, "CLEARED", "COL-10002"),
        Case("old timestamp (10 min)", js25, 401, "STALE_TIMESTAMP", ts_offset=-600),
        Case("  same payment, fresh timestamp", js25, 200, "CLEARED", "COL-10025"),
        Case("no signature header", hbl19, 401, "MISSING_HEADERS", omit_signature=True),
        Case("unknown bank (/webhooks/mcb)", hbl19, 404, "UNKNOWN_BANK", bank_slug="mcb"),
        Case("unreadable payload (no amount)", replace(hbl16, bank="BOK", account_no="6006006001"),
             400, "BAD_PAYLOAD",
             body=body_for(replace(hbl16, bank="BOK", account_no="6006006001"), drop=("amt",))),
        Case("returned cheque after clearing",
             replace(abl1, txn_type="CHEQUE_RETURNED", txn_id=new_txn_id("ABL")),
             200, "CHEQUE_RETURNED_AFTER_CLEARING", "COL-10001", "HIGH"),
        Case("returned cheque, not cleared",
             replace(hbl16, txn_type="CHEQUE_RETURNED", txn_id=new_txn_id("HBL")),
             200, "CHEQUE_RETURNED", "COL-10016"),
    ]


def scenario_cases(conn) -> list[Case]:
    """One clean payment per bank, an ambiguous pair, then all the tricky cases."""
    one_per_bank = [("UBL", "COL-10009"), ("HBL", "COL-10018"), ("JS", "COL-10027"),
                    ("MEEZAN", "COL-10033"), ("BOK", "COL-10041")]
    cases = [Case(f"clean payment ({col})", msg_for_record(_rec(conn, col)), 200, "CLEARED", col)
             for _, col in one_per_bank]
    cases.append(Case("ambiguous: identical cash pair [T2]",
                      replace(msg_for_record(_rec(conn, "COL-10037")), txn_id=new_txn_id("MEEZAN")),
                      200, "MULTIPLE_MATCHES"))
    cases.append(Case("cheque no. resolves pair [T1]", msg_for_record(_rec(conn, "COL-10017")),
                      200, "CLEARED", "COL-10017"))
    return cases + tricky_cases(conn)


# Cases offered on the Test Bank page: key -> (label, builder). Each builder returns the
# messages to send in order (e.g. "duplicate" sends the same message twice).
def page_cases(conn) -> dict[str, tuple[str, list[Case]]]:
    t = {c.label.strip(): c for c in tricky_cases(conn)}
    valid = t["valid payment (cleared next)"]
    dup = t["duplicate (bank retry, same body)"]
    pair = replace(msg_for_record(_rec(conn, "COL-10037")), txn_id=new_txn_id("MEEZAN"))
    return {
        "duplicate": ("Valid payment, then the bank retries it (COL-10001)", [valid, dup]),
        "wrong_amount": ("Wrong amount (+1.00)", [t["wrong amount (+1.00)"]]),
        "unknown_account": ("Unknown account", [t["unknown account"]]),
        "ambiguous": ("Two identical cash records [T2]",
                      [Case("ambiguous: identical cash pair [T2]", pair, 200, "MULTIPLE_MATCHES")]),
        "cheque_no": ("Cheque no. picks one of a pair [T1]",
                      [Case("cheque no. resolves pair [T1]", msg_for_record(_rec(conn, "COL-10017")),
                            200, "CLEARED", "COL-10017")]),
        "bad_signature": ("Bad signature", [t["bad signature"]]),
        "stale": ("Old timestamp (10 minutes)", [t["old timestamp (10 min)"]]),
        "no_signature": ("No signature header", [t["no signature header"]]),
        "unknown_bank": ("Unknown bank (/webhooks/mcb)", [t["unknown bank (/webhooks/mcb)"]]),
        "bad_payload": ("Unreadable payload (no amount)", [t["unreadable payload (no amount)"]]),
        "return_cleared": ("Returned cheque after clearing (COL-10001)",
                           [t["returned cheque after clearing"]]),
        "return_remitted": ("Returned cheque, record not cleared (COL-10016)",
                            [t["returned cheque, not cleared"]]),
    }


def run_cases(url: str, cases: list[Case]) -> list[Case]:
    for c in cases:
        c.run(url)
    return cases


# ---------------------------------------------------------------- daily statements
STATEMENT_HEADER = ["statement_date", "bank", "account_no", "txn_ref", "value_date", "type",
                    "amount", "cheque_no", "description"]


@dataclass
class StatementLine:
    bank: str
    account_no: str
    txn_ref: str
    value_date: date
    type: str
    amount: Decimal
    cheque_no: str | None
    description: str


def statement_lines(conn, day: date, differences: bool = False) -> tuple[dict, list[str]]:
    """What the bank's books say for `day`, per account: every transaction it sent by
    webhook with that value date. With differences=True, deliberately:
      1. add a credit the webhook never sent (for a REMITTED record with a unique amount)
      2. leave out one auto-cleared webhook credit
      3. change the amount of another webhook credit by +100.00
    plus one bank-charges debit (never compared). Returns ({(bank, acct): lines}, notes)."""
    books: dict[tuple[str, str], list[StatementLine]] = {}
    for (bank, acct) in ACCOUNTS:
        for t in db.bank_txns_for_day(conn, bank, acct, day, source="WEBHOOK"):
            books.setdefault((bank, acct), []).append(StatementLine(
                bank, acct, t["txn_id"], day, t["txn_type"], t["amount"], t["cheque_no"],
                t["narration"] or ""))
    notes: list[str] = []
    if not differences:
        return books, notes

    credits = [(k, ln) for k, lines in books.items() for ln in lines if ln.type == "CREDIT"]
    cleared = [(k, ln) for k, ln in credits
               if db.collection_cleared_by_txn(conn, ln.bank, ln.txn_ref)]
    if cleared:
        k, ln = cleared[0]
        books[k].remove(ln)
        notes.append(f"left out {ln.bank} {ln.txn_ref} ({ln.amount:,.2f}, cleared "
                     f"{db.collection_cleared_by_txn(conn, ln.bank, ln.txn_ref)})")
        credits.remove((k, ln))
    if credits:
        k, ln = credits[-1]
        ln.amount += Decimal("100.00")
        notes.append(f"changed the amount of {ln.bank} {ln.txn_ref} to {ln.amount:,.2f}")
    remitted = db.remitted_collections(conn)
    counts: dict[tuple, int] = {}
    for c in remitted:
        counts[(c.remit_bank, c.remit_account, c.amount)] = counts.get(
            (c.remit_bank, c.remit_account, c.amount), 0) + 1
    active = set(books) or set(ACCOUNTS)
    pick = next((c for c in remitted if counts[(c.remit_bank, c.remit_account, c.amount)] == 1
                 and (c.remit_bank, c.remit_account) in active), None)
    if pick:
        ref = new_txn_id(pick.remit_bank)
        books.setdefault((pick.remit_bank, pick.remit_account), []).append(StatementLine(
            pick.remit_bank, pick.remit_account, ref, day, "CREDIT", pick.amount,
            pick.cheque_no if pick.payment_mode == "CHEQUE" else None,
            f"{pick.payment_mode} {pick.customer}"))
        notes.append(f"added {pick.remit_bank} {ref} ({pick.amount:,.2f}) that the webhook never "
                     f"sent; it fits {pick.col_no}")
    if books:
        k = sorted(books)[0]
        books[k].append(StatementLine(k[0], k[1], f"{k[0]}-CHG-{day:%Y%m%d}", day, "OTHER_DEBIT",
                                      Decimal("250.00"), None, "BANK CHARGES"))
        notes.append(f"added a 250.00 bank-charges debit on {k[0]} {k[1]} (not compared)")
    return books, notes


def statement_csv(day: date, lines: list[StatementLine]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(STATEMENT_HEADER)
    for ln in lines:
        w.writerow([day.isoformat(), ln.bank, ln.account_no, ln.txn_ref, ln.value_date.isoformat(),
                    ln.type, f"{ln.amount:.2f}", ln.cheque_no or "", ln.description])
    return buf.getvalue().encode("utf-8")


def write_statements(conn, day: date, differences: bool, out_dir: Path) -> tuple[list[Path], list[str]]:
    books, notes = statement_lines(conn, day, differences)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for (bank, acct), lines in sorted(books.items()):
        path = out_dir / f"{bank}_{acct}_{day.isoformat()}.csv"
        path.write_bytes(statement_csv(day, lines))
        paths.append(path)
    return paths, notes


# ---------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.fakebank", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=DEFAULT_URL)
    sub = p.add_subparsers(dest="cmd", required=True)
    one = sub.add_parser("one", help="send one payment matching a seed record")
    one.add_argument("col_no")
    batch = sub.add_parser("batch", help="send payments for random REMITTED records")
    batch.add_argument("n", type=int, nargs="?", default=10)
    batch.add_argument("--seed", type=int, default=None)
    sub.add_parser("tricky", help="send the tricky cases")
    sub.add_parser("scenario", help="full scripted run with expected results")
    st = sub.add_parser("statement", help="write the day's bank statement CSVs")
    st.add_argument("--date", required=True, type=date.fromisoformat)
    st.add_argument("--differences", action="store_true", help="add deliberate differences")
    st.add_argument("--out", type=Path, default=None, help="folder (default statements/<date>)")
    args = p.parse_args(argv)

    if args.cmd == "statement":
        conn = db.connect()
        try:
            paths, notes = write_statements(conn, args.date, args.differences,
                                            args.out or STATEMENTS_DIR / args.date.isoformat())
        finally:
            conn.close()
        for path in paths:
            print(f"wrote {path}")
        if not paths:
            print(f"No bank activity with value date {args.date}; no statement written.")
        for n in notes:
            print(f"difference: {n}")
        return 0

    missing = [b for b in BANK_SLUGS.values() if bank_secret(b) is None]
    if missing:
        print(f"No secret for {', '.join(missing)}. Run: python -m app.manage make-env",
              file=sys.stderr)
        return 2

    conn = db.connect()
    try:
        if args.cmd == "one":
            m = msg_for_record(_rec(conn, args.col_no))
            cases = [Case(f"payment for {args.col_no}", m, 200, "-")]
            check = False
        elif args.cmd == "batch":
            rng = random.Random(args.seed)
            recs = db.remitted_collections(conn)
            picks = rng.sample(recs, min(args.n, len(recs)))
            cases = [Case(f"random: {c.col_no}", msg_for_record(c), 200, "-") for c in picks]
            check = False
        elif args.cmd == "tricky":
            cases, check = tricky_cases(conn), False
        else:
            cases, check = scenario_cases(conn), True
    finally:
        conn.close()

    try:
        run_cases(args.url, cases)
    except httpx.ConnectError:
        print(f"Can't reach the matcher at {args.url}. Start it with: "
              f"uvicorn app.main:app --port 8000", file=sys.stderr)
        return 2

    print_table(cases, check)
    if args.cmd in ("one", "batch"):
        print()
        for c in cases:
            print(f"{c.label}: {json.dumps(c.got)}")
    if check:
        failed = [c for c in cases if not c.ok]
        print(f"\n{len(cases) - len(failed)} of {len(cases)} as expected"
              + (f"; {len(failed)} FAILED" if failed else ""))
        return 1 if failed else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
