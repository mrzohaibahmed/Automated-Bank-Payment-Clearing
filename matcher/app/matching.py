"""Matching rules: pure functions, no database access.

The safety rule: a receipt is cleared only when EXACTLY ONE REMITTED receipt
survives every rule, and no already-CLEARED receipt does. Anything else is
answered without changing EBS.

The bank account is identified by REMIT_BANK_ACCT_USE_ID: BANK_ACCOUNTS in .env
maps each company account number to it. Rules, in order, applied to REMITTED and
CLEARED receipts alike:
  1. same REMIT_BANK_ACCT_USE_ID and exactly equal amount
  2. cheque number: if the bank sends one, the receipt must be a cheque with
     that number (ATTRIBUTE7), compared as letters and digits only, ignoring case,
     spaces, dashes and leading zeros
  3. bank value date within 3 working days of the receipt's DEPOSIT_DATE
Duplicates: a CLEARED receipt with the same account, amount and cheque number is
the same payment already cleared, whatever its date. Without a cheque number a
CLEARED receipt only counts if it also passes the date rule (otherwise every cash
payment of a common amount would look like an old one).
Then: 1 REMITTED + 0 CLEARED -> match; 0 REMITTED + CLEARED -> duplicate;
none -> no_match; anything else -> ambiguous.

A returned cheque is never cleared or reversed: the answer is reversal_needed,
with the receipts it may belong to (same account, amount and cheque number).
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


def cheque_key(cheque: str | None) -> str:
    """How cheque numbers are compared: letters and digits only, upper case, leading zeros
    removed. So "000000004668487" = "4668487" and "25 07209265" = "2507209265"."""
    return "".join(ch for ch in (cheque or "").upper() if ch.isalnum()).lstrip("0")


def _cheque_rule(txn: BankTxn, rs: list[Receipt], trace: list[Step]) -> list[Receipt]:
    if txn.cheque_no is None:
        trace.append(("same cheque no (bank sent none; step skipped)", _ids(rs)))
        return rs
    want = cheque_key(txn.cheque_no)
    return _filter("same cheque no", rs,
                   lambda r: bool(want) and r.payment_mode == "CHEQUE" and cheque_key(r.cheque_no) == want,
                   trace)


def match(txn: BankTxn, receipts: Iterable[Receipt], use_id: int | None,
          holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> Verdict:
    """Decide for one bank transaction.

    use_id: the REMIT_BANK_ACCT_USE_ID that BANK_ACCOUNTS gives for the txn's bank and
    account (None: not a company account). `receipts` may be any REMITTED/CLEARED
    receipts: every rule is applied here, so the Oracle query can stay simple.
    """
    hol = frozenset(holidays)
    trace: list[Step] = []

    def verdict(status: str, reason: str, cands: Sequence[Receipt] = (),
                receipt: Receipt | None = None) -> Verdict:
        return Verdict(status, reason, receipt, tuple(cands), tuple(trace))

    if use_id is None:
        return verdict("no_match", f"{txn.bank} account {txn.account_no} is not in BANK_ACCOUNTS "
                                   "(not a company collection account)")
    if txn.currency != "PKR":
        return verdict("no_match", f"Currency {txn.currency!r}: only PKR is matched")

    rs = [r for r in receipts if r.status in (REMITTED, CLEARED)]
    rs = _filter(f"same bank account (use id {use_id})", rs,
                 lambda r: r.remit_bank_acct_use_id == use_id, trace)
    rs = _filter("exact amount", rs, lambda r: r.amount == txn.amount, trace)

    if txn.txn_type == "RETURN":
        rs = _cheque_rule(txn, rs, trace)
        found = ("; it may belong to " + ", ".join(f"{r.cash_receipt_id} ({r.receipt_number}, "
                                                   f"{r.status})" for r in rs)) if rs else \
            "; no receipt with this account, amount and cheque number was found"
        return verdict("reversal_needed",
                       f"Returned cheque {txn.cheque_no or '(no number)'}: nothing is cleared or "
                       f"reversed here; finance must reverse it in EBS{found}", rs)

    if not rs:
        return verdict("no_match", f"No REMITTED or CLEARED receipt on {txn.bank} {txn.account_no} "
                                   f"with amount exactly {txn.amount}")

    before = rs
    rs = _cheque_rule(txn, rs, trace)
    if not rs:
        return verdict("no_match", f"Cheque {txn.cheque_no!r} matches none of the "
                                   f"{len(before)} receipt(s) with this account and amount", before)

    # Same account, amount AND cheque number already CLEARED: a duplicate whatever the date
    same_cheque_cleared = ([r for r in rs if r.status == CLEARED]
                           if txn.cheque_no is not None else [])

    if txn.value_date is None:
        return verdict("no_match", "The bank sent no value date, so the date rule can't be checked",
                       rs)
    before = rs
    rs = _filter(f"value date within {VALUE_DATE_WINDOW_WORKING_DAYS} working days of deposit date",
                 rs, lambda r: within_working_days(txn.value_date, r.deposit_date,
                                                   VALUE_DATE_WINDOW_WORKING_DAYS, hol), trace)
    remitted = [r for r in rs if r.status == REMITTED]
    cleared = same_cheque_cleared or [r for r in rs if r.status == CLEARED]
    rs = remitted + cleared
    if not rs:
        return verdict("no_match", f"Value date {txn.value_date} is outside the "
                                   f"{VALUE_DATE_WINDOW_WORKING_DAYS}-working-day window after the "
                                   f"deposit date of all {len(before)} receipt(s) with this account "
                                   "and amount", before)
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
