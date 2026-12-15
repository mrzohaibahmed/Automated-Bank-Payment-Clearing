"""Matching rules: pure functions, no database access.

The safety rule: a receipt is cleared only when EXACTLY ONE REMITTED receipt
survives every rule, and no already-CLEARED receipt does. Anything else is
answered without changing EBS.

Rules, in order, applied to REMITTED and CLEARED receipts alike:
  1. same company bank account (digits only) and exactly equal amount
  2. cheque number: if the bank sends one, the receipt must be a cheque with
     exactly that number (ATTRIBUTE7; leading zeros count)
  3. value date within 3 working days of the maturity date (cheque) or the
     receipt date (cash)
Then: 1 REMITTED + 0 CLEARED -> match; 0 REMITTED + CLEARED -> duplicate;
none -> no_match; anything else -> ambiguous.
"""

from collections.abc import Callable, Iterable, Sequence
from datetime import date

from .models import CLEARED, REMITTED, BankTxn, Receipt, Verdict
from .workdays import DEFAULT_HOLIDAYS, within_working_days

VALUE_DATE_WINDOW_WORKING_DAYS = 3

Step = tuple[str, tuple[int, ...]]


def _ids(rs: Sequence[Receipt]) -> tuple[int, ...]:
    return tuple(r.cash_receipt_id for r in rs)


def _filter(name: str, rs: list[Receipt], keep: Callable[[Receipt], bool],
            trace: list[Step]) -> list[Receipt]:
    out = [r for r in rs if keep(r)]
    trace.append((name, _ids(out)))
    return out


def digits(account: str | None) -> str:
    """Account numbers are compared as digits only (EBS may store dashes or spaces)."""
    return "".join(ch for ch in (account or "") if ch.isdigit())


def match(txn: BankTxn, receipts: Iterable[Receipt],
          holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> Verdict:
    """Decide for one bank transaction. `receipts` may be any REMITTED/CLEARED receipts:
    every rule is applied here, so the Oracle query can stay simple."""
    hol = frozenset(holidays)
    trace: list[Step] = []

    def verdict(status: str, reason: str, cands: Sequence[Receipt] = (),
                receipt: Receipt | None = None) -> Verdict:
        return Verdict(status, reason, receipt, tuple(cands), tuple(trace))

    if txn.txn_type == "CHEQUE_RETURNED":
        return verdict("returned_cheque",
                       f"Returned cheque {txn.cheque_no or '(no number)'}: nothing is cleared. "
                       "If it was already cleared, it must be reversed in EBS by finance.")
    if txn.currency != "PKR":
        return verdict("no_match", f"Currency {txn.currency!r}: only PKR is matched")

    rs = [r for r in receipts if r.status in (REMITTED, CLEARED)]
    account = digits(txn.account_no)
    rs = _filter("same bank account", rs, lambda r: account != "" and r.bank_account_num == account,
                 trace)
    rs = _filter("exact amount", rs, lambda r: r.amount == txn.amount, trace)
    if not rs:
        return verdict("no_match", f"No REMITTED or CLEARED receipt on account {txn.account_no} "
                                   f"with amount exactly {txn.amount}")

    if txn.cheque_no is not None:
        before = rs
        rs = _filter("same cheque no", rs,
                     lambda r: r.payment_mode == "CHEQUE" and r.cheque_no == txn.cheque_no, trace)
        if not rs:
            return verdict("no_match", f"Cheque {txn.cheque_no!r} matches none of the "
                                       f"{len(before)} receipt(s) with this account and amount", before)
    else:
        trace.append(("same cheque no (bank sent none; step skipped)", _ids(rs)))

    if txn.value_date is None:
        return verdict("no_match", "The bank sent no value date, so the date rule can't be checked",
                       rs)
    before = rs

    def in_window(r: Receipt) -> bool:
        base = r.maturity_date if r.payment_mode == "CHEQUE" else r.receipt_date
        return base is not None and within_working_days(
            txn.value_date, base, VALUE_DATE_WINDOW_WORKING_DAYS, hol)

    rs = _filter(f"value date within {VALUE_DATE_WINDOW_WORKING_DAYS} working days", rs,
                 in_window, trace)
    if not rs:
        return verdict("no_match", f"Value date {txn.value_date} is outside the "
                                   f"{VALUE_DATE_WINDOW_WORKING_DAYS}-working-day window of all "
                                   f"{len(before)} receipt(s) with this account and amount", before)

    remitted = [r for r in rs if r.status == REMITTED]
    cleared = [r for r in rs if r.status == CLEARED]
    if len(remitted) == 1 and not cleared:
        r = remitted[0]
        return verdict("match", f"Exactly one REMITTED receipt matches: {r.cash_receipt_id} "
                                f"({r.receipt_number})", rs, r)
    if not remitted:
        return verdict("duplicate", "Already CLEARED: "
                       + ", ".join(f"{r.cash_receipt_id} ({r.receipt_number})" for r in cleared), rs)
    if cleared:
        return verdict("ambiguous", f"{len(remitted)} REMITTED and {len(cleared)} CLEARED receipt(s) "
                                    "match: this may be a repeat of a payment already cleared", rs)
    return verdict("ambiguous", f"{len(remitted)} REMITTED receipts match equally", rs)
