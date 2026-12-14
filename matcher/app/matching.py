"""Matching engine: pure functions, no database access.

The safety rule: a collection is cleared only when EXACTLY ONE REMITTED record
survives every rule. Anything else is a review item with a reason.
"""

from collections.abc import Callable, Iterable, Sequence
from datetime import date

from .models import BankTxn, Collection, Decision
from .workdays import DEFAULT_HOLIDAYS, within_working_days

VALUE_DATE_WINDOW_WORKING_DAYS = 3

Step = tuple[str, tuple[str, ...]]


def _ids(cols: Sequence[Collection]) -> tuple[str, ...]:
    return tuple(c.col_no for c in cols)


def _filter(name: str, cols: list[Collection], keep: Callable[[Collection], bool],
            trace: list[Step]) -> list[Collection]:
    out = [c for c in cols if keep(c)]
    trace.append((name, _ids(out)))
    return out


def match_credit(txn: BankTxn, records: Iterable[Collection],
                 holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> Decision:
    """Decide what to do with a CREDIT.

    `records` may be any collections for the account (any status); the engine
    applies every rule itself, so the database query can stay simple.
    """
    if txn.txn_type != "CREDIT":
        raise ValueError("match_credit only handles CREDIT transactions")
    hol = frozenset(holidays)
    trace: list[Step] = []

    def review(code: str, detail: str, cands: Sequence[Collection] = (),
               col_no: str | None = None) -> Decision:
        return Decision("REVIEW", code, detail, col_no=col_no,
                        candidates=_ids(cands), trace=tuple(trace))

    if txn.currency != "PKR":
        return review("CURRENCY_NOT_PKR", f"Currency {txn.currency!r}; only PKR is auto-cleared")
    if txn.account_type is None:
        return review("MISSING_ACCOUNT_TYPE", "Bank did not say whether the account is CD or PLS")

    # 1. Candidates: REMITTED, same bank + account + account type, exactly equal amount
    cands = list(records)
    cands = _filter("status REMITTED", cands, lambda c: c.status == "REMITTED", trace)
    cands = _filter("same bank and account", cands,
                    lambda c: c.remit_bank == txn.bank and c.remit_account == txn.account_no, trace)
    cands = _filter("same account type", cands, lambda c: c.account_type == txn.account_type, trace)
    cands = _filter("exact amount", cands, lambda c: c.amount == txn.amount, trace)
    if not cands:
        return review("NO_MATCH",
                      f"No REMITTED record for {txn.bank} {txn.account_no} ({txn.account_type}) "
                      f"with amount exactly {txn.amount}")

    # 2. bank_ref == txn_id: positive evidence. If any candidate carries this bank
    #    reference, keep only those; if none does, the step removes nobody.
    if any(c.bank_ref == txn.txn_id for c in cands):
        cands = _filter("bank_ref = txn_id", cands, lambda c: c.bank_ref == txn.txn_id, trace)
    else:
        trace.append(("bank_ref = txn_id (no candidate has it; step skipped)", _ids(cands)))

    # 3. Cheque number: if the bank gives one, the record must be a cheque with
    #    exactly that number (exact text, leading zeros count).
    if txn.cheque_no is not None:
        before = cands
        cands = _filter("same cheque_no", cands,
                        lambda c: c.payment_mode == "CHEQUE" and c.cheque_no == txn.cheque_no, trace)
        if not cands:
            return review("NO_MATCH",
                          f"Cheque {txn.cheque_no!r} matches none of the "
                          f"{len(before)} amount-matching record(s)", before)
    else:
        trace.append(("same cheque_no (bank sent none; step skipped)", _ids(cands)))

    # 4. Value date within 3 working days of maturity (cheque) or receipt (cash)
    if txn.value_date is None:
        return review("MISSING_VALUE_DATE", "Bank sent no value date, so the date rule can't be checked",
                      cands)
    before = cands

    def in_window(c: Collection) -> bool:
        base = c.maturity_date if c.payment_mode == "CHEQUE" else c.receipt_date
        return base is not None and within_working_days(
            txn.value_date, base, VALUE_DATE_WINDOW_WORKING_DAYS, hol)

    cands = _filter(f"value date within {VALUE_DATE_WINDOW_WORKING_DAYS} working days",
                    cands, in_window, trace)
    if not cands:
        return review("NO_MATCH",
                      f"Value date {txn.value_date} is outside the "
                      f"{VALUE_DATE_WINDOW_WORKING_DAYS}-working-day window of all "
                      f"{len(before)} amount-matching record(s)", before)

    # 5. The decision
    if len(cands) == 1:
        c = cands[0]
        return Decision("CLEAR", "UNIQUE_MATCH",
                        f"Exactly one REMITTED record matches: {c.col_no}",
                        col_no=c.col_no, candidates=_ids(cands), trace=tuple(trace))
    return review("MULTIPLE_MATCHES",
                  f"{len(cands)} REMITTED records match equally; a person must choose", cands)


def match_return(txn: BankTxn, records: Iterable[Collection]) -> Decision:
    """Decide what to do with a CHEQUE_RETURNED. It never clears anything."""
    if txn.txn_type != "CHEQUE_RETURNED":
        raise ValueError("match_return only handles CHEQUE_RETURNED transactions")
    trace: list[Step] = []
    cands = list(records)
    cands = _filter("same bank and account", cands,
                    lambda c: c.remit_bank == txn.bank and c.remit_account == txn.account_no, trace)
    cands = _filter("cheque, exact amount", cands,
                    lambda c: c.payment_mode == "CHEQUE" and c.amount == txn.amount, trace)
    if txn.cheque_no is not None:
        cands = _filter("same cheque_no", cands, lambda c: c.cheque_no == txn.cheque_no, trace)
    cleared = [c for c in cands if c.status == "CLEARED"]
    remitted = [c for c in cands if c.status == "REMITTED"]

    if cleared:
        one = cleared[0].col_no if len(cleared) == 1 else None
        return Decision(
            "REVIEW", "CHEQUE_RETURNED_AFTER_CLEARING",
            f"Returned cheque {txn.cheque_no or '(no number)'} belongs to CLEARED record(s) "
            f"{', '.join(_ids(cleared))}: reversal needed",
            col_no=one, priority="HIGH", candidates=_ids(cleared), trace=tuple(trace))
    if remitted:
        one = remitted[0].col_no if len(remitted) == 1 else None
        return Decision(
            "REVIEW", "CHEQUE_RETURNED",
            f"Returned cheque {txn.cheque_no or '(no number)'} for REMITTED record(s) "
            f"{', '.join(_ids(remitted))}; not cleared",
            col_no=one, candidates=_ids(remitted), trace=tuple(trace))
    return Decision("REVIEW", "CHEQUE_RETURNED_NO_MATCH",
                    f"Returned cheque {txn.cheque_no or '(no number)'} matches no REMITTED "
                    f"or CLEARED record", trace=tuple(trace))


def decide(txn: BankTxn, records: Iterable[Collection],
           holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> Decision:
    if txn.txn_type == "CREDIT":
        return match_credit(txn, records, holidays)
    return match_return(txn, records)
