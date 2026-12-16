"""The matching rules (pure Python, no database): one test per rule and outcome."""

from datetime import date

import pytest

from app.matching import match
from conftest import USE_ID, receipt, txn

ACCT = "1001001001"
HOLIDAYS = {date(2026, 12, 25)}


def run(t, rs, use_id=USE_ID):
    return match(t, rs, use_id, HOLIDAYS)


# ------------------------------------------------------------ the one case that clears
def test_exactly_one_remitted_receipt_matches():
    v = run(txn(ACCT, "750000.00", "2026-12-10"),
            [receipt(1, "750000.00"), receipt(2, "750000.01"), receipt(3, "750000.00", use_id=11272)])
    assert v.status == "match" and v.receipt.cash_receipt_id == 1


def test_cheque_matches_on_cheque_number():
    rs = [receipt(1, "500000.00", mode="CHEQUE", cheque_no="10045871"),
          receipt(2, "500000.00", mode="CHEQUE", cheque_no="10045872")]
    v = run(txn(ACCT, "500000.00", "2026-12-10", cheque_no="10045871"), rs)
    assert v.status == "match" and v.receipt.cash_receipt_id == 1


def test_sfdc_id_is_not_required():
    v = run(txn(ACCT, "10.00", "2026-12-09"), [receipt(1, "10.00", sfdc=None)])
    assert v.status == "match"


# ------------------------------------------------------------ the account (use id)
def test_account_not_in_bank_accounts_is_no_match():
    v = run(txn(ACCT, "10.00", "2026-12-09"), [receipt(1, "10.00")], use_id=None)
    assert v.status == "no_match" and "BANK_ACCOUNTS" in v.reason


def test_receipt_on_another_use_id_never_matches():
    v = run(txn(ACCT, "10.00", "2026-12-09"), [receipt(1, "10.00", use_id=11271)])
    assert v.status == "no_match"


# ------------------------------------------------------------ nothing changed
def test_no_receipt_with_exact_amount_is_no_match():
    v = run(txn(ACCT, "750000.00", "2026-12-10"), [receipt(1, "749999.99")])
    assert v.status == "no_match" and v.receipt is None


def test_wrong_cheque_number_is_no_match():
    rs = [receipt(1, "100.00", mode="CHEQUE", cheque_no="0012345")]
    v = run(txn(ACCT, "100.00", "2026-12-09", cheque_no="12346"), rs)
    assert v.status == "no_match" and [c.cash_receipt_id for c in v.candidates] == [1]


@pytest.mark.parametrize("in_ebs, from_bank", [
    ("000000004668487", "4668487"),        # leading zeros (receipt 11442849)
    ("4668487", "0004668487"),
    ("25 07209265", "2507209265"),         # space (receipt 11462852)
    ("25-07209265", "25 07209265"),
    ("fer3434321", "FER3434321"),          # case
])
def test_cheque_numbers_compare_without_zeros_spaces_or_case(in_ebs, from_bank):
    rs = [receipt(1, "100.00", mode="CHEQUE", cheque_no=in_ebs)]
    v = run(txn(ACCT, "100.00", "2026-12-09", cheque_no=from_bank), rs)
    assert v.status == "match" and v.receipt.cash_receipt_id == 1


@pytest.mark.parametrize("from_bank", ["44668487", "466848", "000", "-"])
def test_other_cheque_numbers_still_do_not_match(from_bank):
    rs = [receipt(1, "100.00", mode="CHEQUE", cheque_no="000000004668487"),
          receipt(2, "100.00", mode="CHEQUE", cheque_no="0")]
    v = run(txn(ACCT, "100.00", "2026-12-09", cheque_no=from_bank), rs)
    assert v.status == "no_match"


def test_cleared_cheque_with_leading_zeros_is_still_a_duplicate():
    old = receipt(1, "100.00", status="CLEARED", mode="CHEQUE", cheque_no="0002021741",
                  receipt_date="2026-11-02")
    v = run(txn(ACCT, "100.00", "2026-12-09", cheque_no="2021741"), [old])
    assert v.status == "duplicate"


def test_cash_receipt_never_matches_a_cheque_credit():
    v = run(txn(ACCT, "100.00", "2026-12-09", cheque_no="12345"), [receipt(1, "100.00")])
    assert v.status == "no_match"


# ------------------------------------------------------------ date rule: DEPOSIT_DATE
@pytest.mark.parametrize("value_date, status", [
    ("2026-12-09", "match"),       # same day as the deposit
    ("2026-12-14", "match"),       # Wed 9 Dec + 3 working days = Mon 14 Dec
    ("2026-12-15", "no_match"),    # 4th working day
    ("2026-12-08", "no_match"),    # before the deposit date
])
def test_value_date_within_3_working_days_of_deposit_date(value_date, status):
    assert run(txn(ACCT, "100.00", value_date), [receipt(1, "100.00")]).status == status


def test_window_counts_from_deposit_date_not_receipt_date():
    rs = [receipt(1, "100.00", mode="CHEQUE", cheque_no="7", receipt_date="2026-12-01",
                  deposit_date="2026-12-21")]
    assert run(txn(ACCT, "100.00", "2026-12-21", cheque_no="7"), rs).status == "match"
    assert run(txn(ACCT, "100.00", "2026-12-02", cheque_no="7"), rs).status == "no_match"


def test_holiday_does_not_count_in_the_window():
    # deposit Tue 22 Dec: 23, 24, (25 holiday), 28 -> 28 Dec is still inside
    rs = [receipt(1, "100.00", deposit_date="2026-12-22")]
    assert run(txn(ACCT, "100.00", "2026-12-28"), rs).status == "match"


def test_missing_value_date_is_no_match():
    v = run(txn(ACCT, "100.00", None), [receipt(1, "100.00")])
    assert v.status == "no_match" and "value date" in v.reason


# ------------------------------------------------------------ several survive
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


def test_cleared_with_same_cheque_is_duplicate_whatever_the_date():
    """Same account, amount and cheque number already CLEARED: the bank sent it twice."""
    old = receipt(1, "500000.00", status="CLEARED", mode="CHEQUE", cheque_no="10045871",
                  receipt_date="2026-11-02")
    v = run(txn(ACCT, "500000.00", "2026-12-09", cheque_no="10045871"), [old])
    assert v.status == "duplicate" and [c.cash_receipt_id for c in v.candidates] == [1]


def test_cleared_with_same_cheque_blocks_a_remitted_match():
    old = receipt(1, "500000.00", status="CLEARED", mode="CHEQUE", cheque_no="10045871",
                  receipt_date="2026-11-02")
    new = receipt(2, "500000.00", mode="CHEQUE", cheque_no="10045871")
    v = run(txn(ACCT, "500000.00", "2026-12-09", cheque_no="10045871"), [old, new])
    assert v.status == "ambiguous" and v.receipt is None


def test_cleared_with_another_cheque_is_not_a_duplicate():
    old = receipt(1, "500000.00", status="CLEARED", mode="CHEQUE", cheque_no="10045870",
                  receipt_date="2026-11-02")
    v = run(txn(ACCT, "500000.00", "2026-12-09", cheque_no="10045871"), [old])
    assert v.status == "no_match"


def test_other_statuses_are_ignored():
    v = run(txn(ACCT, "100.00", "2026-12-09"), [receipt(1, "100.00", status="REVERSED")])
    assert v.status == "no_match"


# ------------------------------------------------------------ returned cheque
def test_returned_cheque_is_reversal_needed_and_never_clears():
    rs = [receipt(1, "100.00", mode="CHEQUE", cheque_no="7", status="CLEARED"),
          receipt(2, "100.00", mode="CHEQUE", cheque_no="8")]
    v = run(txn(ACCT, "100.00", "2026-12-09", txn_type="RETURN", cheque_no="7"), rs)
    assert v.status == "reversal_needed" and v.receipt is None
    assert [c.cash_receipt_id for c in v.candidates] == [1]


def test_returned_cheque_with_no_receipt_is_still_reversal_needed():
    v = run(txn(ACCT, "100.00", "2026-12-09", txn_type="RETURN", cheque_no="7"), [])
    assert v.status == "reversal_needed" and "no receipt" in v.reason


def test_non_pkr_is_no_match():
    assert run(txn(ACCT, "100.00", "2026-12-09", currency="USD"), [receipt(1, "100.00")]).status == "no_match"


def test_trace_lists_every_step():
    v = run(txn(ACCT, "100.00", "2026-12-09"), [receipt(1, "100.00"), receipt(2, "5.00")])
    assert [s for s, _ in v.trace][:2] == [f"same bank account (use id {USE_ID})", "exact amount"]
    assert v.trace[1][1] == (1,)
