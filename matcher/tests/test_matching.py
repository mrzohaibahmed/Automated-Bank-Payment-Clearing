"""The matching rules (pure Python, no database): one test per rule and outcome."""

from datetime import date

import pytest

from app.matching import match
from conftest import receipt, txn

ACCT = "1001001001"
HOLIDAYS = {date(2026, 12, 25)}


def run(t, rs):
    return match(t, rs, HOLIDAYS)


# ------------------------------------------------------------ the one case that clears
def test_exactly_one_remitted_cash_receipt_matches():
    v = run(txn(ACCT, "750000.00", "2026-12-10"),
            [receipt(1, "750000.00"), receipt(2, "750000.01"), receipt(3, "750000.00", account="999")])
    assert v.status == "match" and v.receipt.cash_receipt_id == 1


def test_cheque_matches_on_cheque_number_and_maturity_date():
    rs = [receipt(1, "500000.00", mode="CHEQUE", cheque_no="10045871", maturity="2026-12-14"),
          receipt(2, "500000.00", mode="CHEQUE", cheque_no="10045872", maturity="2026-12-14")]
    v = run(txn(ACCT, "500000.00", "2026-12-15", cheque_no="10045871"), rs)
    assert v.status == "match" and v.receipt.cash_receipt_id == 1


def test_account_compared_as_digits_only():
    v = run(txn("1001-001-001", "10.00", "2026-12-09"), [receipt(1, "10.00")])
    assert v.status == "match"


# ------------------------------------------------------------ nothing changed
def test_no_receipt_with_exact_amount_is_no_match():
    v = run(txn(ACCT, "750000.00", "2026-12-10"), [receipt(1, "749999.99")])
    assert v.status == "no_match" and v.receipt is None


def test_wrong_cheque_number_is_no_match_and_leading_zeros_count():
    rs = [receipt(1, "100.00", mode="CHEQUE", cheque_no="0012345", maturity="2026-12-09")]
    v = run(txn(ACCT, "100.00", "2026-12-09", cheque_no="12345"), rs)
    assert v.status == "no_match" and [c.cash_receipt_id for c in v.candidates] == [1]


def test_cash_receipt_never_matches_a_cheque_credit():
    v = run(txn(ACCT, "100.00", "2026-12-09", cheque_no="12345"), [receipt(1, "100.00")])
    assert v.status == "no_match"


@pytest.mark.parametrize("value_date, status", [
    ("2026-12-14", "match"),       # Wed 9 Dec + 3 working days = Mon 14 Dec
    ("2026-12-15", "no_match"),    # 4th working day
    ("2026-12-08", "no_match"),    # before the receipt date
])
def test_value_date_window_is_3_working_days(value_date, status):
    assert run(txn(ACCT, "100.00", value_date), [receipt(1, "100.00")]).status == status


def test_holiday_does_not_count_in_the_window():
    # maturity Tue 22 Dec: 23, 24, (25 holiday), 28 -> 28 Dec is still inside
    rs = [receipt(1, "100.00", mode="CHEQUE", cheque_no="7", maturity="2026-12-22")]
    assert run(txn(ACCT, "100.00", "2026-12-28", cheque_no="7"), rs).status == "match"


def test_cheque_uses_maturity_not_receipt_date():
    rs = [receipt(1, "100.00", mode="CHEQUE", cheque_no="7", receipt_date="2026-12-01",
                  maturity="2026-12-21")]
    assert run(txn(ACCT, "100.00", "2026-12-21", cheque_no="7"), rs).status == "match"


def test_two_remitted_matches_are_ambiguous():
    v = run(txn(ACCT, "100.00", "2026-12-09"), [receipt(1, "100.00"), receipt(2, "100.00")])
    assert v.status == "ambiguous" and {c.cash_receipt_id for c in v.candidates} == {1, 2}
    assert v.receipt is None


def test_only_cleared_match_is_duplicate():
    v = run(txn(ACCT, "100.00", "2026-12-09"), [receipt(1, "100.00", status="CLEARED")])
    assert v.status == "duplicate" and v.receipt is None


def test_remitted_and_cleared_together_are_ambiguous_not_cleared():
    """Could be a repeat of the cleared payment, or a new one: never guess."""
    v = run(txn(ACCT, "100.00", "2026-12-09"),
            [receipt(1, "100.00", status="CLEARED"), receipt(2, "100.00")])
    assert v.status == "ambiguous" and v.receipt is None


def test_cleared_receipt_outside_the_rules_does_not_block_a_match():
    v = run(txn(ACCT, "100.00", "2026-12-09"),
            [receipt(1, "100.00", status="CLEARED", receipt_date="2026-11-02"), receipt(2, "100.00")])
    assert v.status == "match" and v.receipt.cash_receipt_id == 2


def test_other_statuses_are_ignored():
    v = run(txn(ACCT, "100.00", "2026-12-09"), [receipt(1, "100.00", status="REVERSED")])
    assert v.status == "no_match"


def test_returned_cheque_never_clears():
    v = run(txn(ACCT, "100.00", "2026-12-09", txn_type="CHEQUE_RETURNED", cheque_no="7"),
            [receipt(1, "100.00", mode="CHEQUE", cheque_no="7", maturity="2026-12-09")])
    assert v.status == "returned_cheque" and v.receipt is None


def test_non_pkr_is_no_match():
    assert run(txn(ACCT, "100.00", "2026-12-09", currency="USD"), [receipt(1, "100.00")]).status == "no_match"


def test_missing_value_date_is_no_match():
    v = run(txn(ACCT, "100.00", None), [receipt(1, "100.00")])
    assert v.status == "no_match" and "value date" in v.reason


def test_trace_lists_every_step():
    v = run(txn(ACCT, "100.00", "2026-12-09"), [receipt(1, "100.00"), receipt(2, "5.00")])
    assert [s for s, _ in v.trace][:2] == ["same bank account", "exact amount"]
    assert v.trace[1][1] == (1,)
