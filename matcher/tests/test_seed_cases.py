"""The tricky seed cases [T1]-[T12], run end to end against SQLite."""

from datetime import date

from app import db
from app.clearing import process_bank_txn
from app.workdays import DEFAULT_HOLIDAYS

from conftest import txn

HBL_CD, HBL_PLS = "3003003001", "3003003002"
ABL_CD, ABL_PLS = "1001001001", "1001001002"
UBL_CD, UBL_PLS = "2002002001", "2002002002"
JS_CD, JS_PLS = "4004004001", "4004004002"
MZN_PLS = "5005005002"
BOK_PLS = "6006006002"


def status(conn, col_no):
    return db.get_collection(conn, col_no)["status"]


# [T1] same amount + account + date, two cheques, no bank_ref
def test_T1_cheque_number_picks_the_right_record(conn):
    r = process_bank_txn(conn, txn("HBL", HBL_CD, "CD", "500000.00", "2026-12-11", cheque_no="10045880"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10016")
    assert status(conn, "COL-10017") == "REMITTED"


def test_T1_without_cheque_number_goes_to_review(conn):
    r = process_bank_txn(conn, txn("HBL", HBL_CD, "CD", "500000.00", "2026-12-11", txn_id="HBL-T1"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "MULTIPLE_MATCHES")
    review = db.reviews_for_txn(conn, "HBL", "HBL-T1")
    assert review[0]["candidate_cols"] == ["COL-10016", "COL-10017"]   # REVERSED COL-10051 not counted


# [T2] same amount + account + date, both CASH, no bank_ref: never distinguishable
def test_T2_identical_cash_pair_always_goes_to_review(conn):
    r = process_bank_txn(conn, txn("MEEZAN", MZN_PLS, "PLS", "250000.00", "2026-12-14"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "MULTIPLE_MATCHES")
    assert status(conn, "COL-10037") == status(conn, "COL-10038") == "REMITTED"


# [T3] same amount + account + date, CASH, different bank_ref
def test_T3_bank_ref_picks_the_right_record(conn):
    r = process_bank_txn(conn, txn("JS", JS_CD, "CD", "650000.00", "2026-12-09", txn_id="JS-DEP-3102"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10026")
    assert status(conn, "COL-10025") == "REMITTED"


def test_T3_unknown_bank_ref_goes_to_review(conn):
    r = process_bank_txn(conn, txn("JS", JS_CD, "CD", "650000.00", "2026-12-09", txn_id="JS-DEP-9999"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "MULTIPLE_MATCHES")


# [T4] same amount + account + date, CASH, one with bank_ref, one without
def test_T4_bank_ref_match_clears_the_record_that_has_it(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_PLS, "PLS", "300000.00", "2026-12-09", txn_id="ABL-DS-55120"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10005")


def test_T4_other_reference_goes_to_review(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_PLS, "PLS", "300000.00", "2026-12-09", txn_id="ABL-DS-00000"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "MULTIPLE_MATCHES")


# [T5] same amount + bank + date, CD vs PLS
def test_T5_pls_credit_clears_the_pls_record(conn):
    r = process_bank_txn(conn, txn("UBL", UBL_PLS, "PLS", "600000.00", "2026-12-14"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10012")
    assert status(conn, "COL-10011") == "REMITTED"


def test_T5_cd_credit_clears_the_cd_record(conn):
    r = process_bank_txn(conn, txn("UBL", UBL_CD, "CD", "600000.00", "2026-12-14"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10011")


def test_T5_account_type_mismatch_goes_to_review(conn):
    r = process_bank_txn(conn, txn("UBL", UBL_CD, "PLS", "600000.00", "2026-12-14"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


# [T6] same amount + account, different dates: the value-date window decides
def test_T6_value_date_in_both_windows_goes_to_review(conn):
    r = process_bank_txn(conn, txn("HBL", HBL_PLS, "PLS", "820000.00", "2026-12-09"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "MULTIPLE_MATCHES")


def test_T6_value_date_in_one_window_clears_that_record(conn):
    # COL-10021 window: 08-11 Dec; COL-10022 window: 09-14 Dec
    r = process_bank_txn(conn, txn("HBL", HBL_PLS, "PLS", "820000.00", "2026-12-14"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10022")


def test_T6_value_date_before_both_goes_to_review(conn):
    r = process_bank_txn(conn, txn("HBL", HBL_PLS, "PLS", "820000.00", "2026-12-07"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


# [T7] amounts differ by 0.01: zero tolerance
def test_T7_exact_amount_clears_10030(conn):
    r = process_bank_txn(conn, txn("JS", JS_PLS, "PLS", "410000.00", "2026-12-14"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10030")


def test_T7_one_paisa_more_clears_10031(conn):
    r = process_bank_txn(conn, txn("JS", JS_PLS, "PLS", "410000.01", "2026-12-14"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10031")


def test_T7_two_paisa_more_matches_nothing(conn):
    r = process_bank_txn(conn, txn("JS", JS_PLS, "PLS", "410000.02", "2026-12-14"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


# [T8] same cheque number, different drawee banks and accounts
def test_T8_same_cheque_number_js_clears_10028(conn):
    r = process_bank_txn(conn, txn("JS", JS_CD, "CD", "220000.00", "2026-12-14", cheque_no="10045871"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10028")
    assert status(conn, "COL-10001") == "REMITTED"


def test_T8_same_cheque_number_abl_clears_10001(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "750000.00", "2026-12-09", cheque_no="10045871"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10001")


# [T9] same amount + account + date: one CHEQUE, one CASH
def test_T9_cheque_credit_clears_the_cheque(conn):
    r = process_bank_txn(conn, txn("BOK", BOK_PLS, "PLS", "615000.00", "2026-12-09", cheque_no="77012060"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10046")
    assert status(conn, "COL-10047") == "REMITTED"


def test_T9_bank_ref_clears_the_cheque(conn):
    r = process_bank_txn(conn, txn("BOK", BOK_PLS, "PLS", "615000.00", "2026-12-09", txn_id="BOK-PSH-4405"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10046")


def test_T9_no_cheque_no_ref_goes_to_review(conn):
    r = process_bank_txn(conn, txn("BOK", BOK_PLS, "PLS", "615000.00", "2026-12-09"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "MULTIPLE_MATCHES")


# [T10] post-dated cheques: window starts at maturity, not receipt
def test_T10_credit_before_maturity_goes_to_review(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "2000000.00", "2026-12-15", cheque_no="30077810"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


def test_T10_credit_after_maturity_clears(conn):
    # matures Sun 20 Dec; window runs to Wed 23 Dec
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "2000000.00", "2026-12-21", cheque_no="30077810"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10004")


def test_T10_credit_after_window_goes_to_review(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_CD, "CD", "2000000.00", "2026-12-24", cheque_no="30077810"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


def test_T10_bank_holiday_extends_the_window(conn):
    # COL-10048 matures Tue 22 Dec; 25 Dec is a holiday, so the 3rd working day is Mon 28 Dec
    t = txn("BOK", BOK_PLS, "PLS", "1325000.00", "2026-12-28", cheque_no="55500170")
    r = process_bank_txn(conn, t)
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10048")


def test_T10_without_the_holiday_28_dec_is_too_late(conn):
    t = txn("BOK", BOK_PLS, "PLS", "1325000.00", "2026-12-28", cheque_no="55500170")
    r = process_bank_txn(conn, t, holidays=DEFAULT_HOLIDAYS - {date(2026, 12, 25)})
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


# [T11] cheque number with leading zeros: compared exactly
def test_T11_exact_cheque_number_with_zeros_clears(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_PLS, "PLS", "125000.00", "2026-12-14", cheque_no="00012345"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10007")


def test_T11_cheque_number_without_zeros_goes_to_review(conn):
    r = process_bank_txn(conn, txn("ABL", ABL_PLS, "PLS", "125000.00", "2026-12-14", cheque_no="12345"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")


# [T12] REVERSED and CLEARED records are never candidates
def test_T12_reversed_record_is_not_a_candidate(conn):
    r = process_bank_txn(conn, txn("HBL", HBL_CD, "CD", "500000.00", "2026-12-11", cheque_no="10045881"))
    assert (r.outcome, r.reason_code) == ("REVIEW", "NO_MATCH")
    assert status(conn, "COL-10051") == "REVERSED"


def test_T12_cleared_record_is_not_a_candidate(conn):
    r = process_bank_txn(conn, txn("UBL", UBL_CD, "CD", "900000.00", "2026-12-08"))
    assert (r.outcome, r.col_no) == ("CLEARED", "COL-10008")   # not COL-10052 (already CLEARED)
