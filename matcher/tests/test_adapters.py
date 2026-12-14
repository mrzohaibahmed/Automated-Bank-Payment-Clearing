"""Each bank adapter: a hand-written sample in that bank's format -> the right BankTxn.

The samples are written by hand (not produced by the fake bank) so that a bug
in the fake bank's encoder can't hide the same bug in an adapter.
"""

from datetime import date
from decimal import Decimal

import pytest

from app import fakebank
from app.adapters import PayloadError, to_bank_txn

EXPECTED_CREDIT = dict(account_no=None, account_type="CD", amount=Decimal("750000.10"),
                       currency="PKR", txn_type="CREDIT", cheque_no="10045871",
                       drawee_bank="MCB", value_date=date(2026, 12, 9))

SAMPLES = {
    "ABL": ('{"txnRef":"T-1","accountNumber":"1001001001","accountType":"CD","amount":"750000.10",'
            '"currency":"PKR","type":"CREDIT","chequeNo":"10045871","draweeBank":"MCB",'
            '"valueDate":"2026-12-09","postedAt":"2026-12-09T10:15:00+05:00","narration":"chq"}',
            "1001001001"),
    "UBL": ('{"transaction":{"id":"T-1","type":"CR","amount_paisa":75000010,"currency":"PKR",'
            '"value_date":"20261209"},"account":{"number":"2002002001","category":"CURRENT"},'
            '"instrument":{"kind":"CHEQUE","number":"10045871","drawee":"MCB"},"remarks":"chq"}',
            "2002002001"),
    "HBL": ('{"TXN_ID":"T-1","ACCT_NO":"3003003001","ACCT_TYPE":"CD","TXN_AMT":"750,000.10",'
            '"CCY":"PKR","DR_CR":"C","TXN_CODE":"CLG","CHQ_NO":"10045871","DRAWEE":"MCB",'
            '"VALUE_DT":"09-12-2026","NARR":"chq"}',
            "3003003001"),
    "JS": ('{"event":"account.credited","event_id":"e-1","data":{"txn_ref":"T-1",'
           '"account":{"number":"4004004001","product":"CURRENT_DEPOSIT"},'
           '"money":{"value":"750000.10","currency":"PKR"},'
           '"cheque":{"serial":"10045871","bank":"MCB"},"value_date":"2026-12-09"}}',
           "4004004001"),
    "MEEZAN": ('{"MsgId":"m-1","NtryRef":"T-1","Acct":{"Id":"5005005001","Tp":"CACC"},'
               '"Amt":{"Ccy":"PKR","Value":"750000.10"},"CdtDbtInd":"CRDT","RtrInd":false,'
               '"ValDt":"2026-12-09","ChqNb":"10045871","DrweBk":"MCB"}',
               "5005005001"),
    "BOK": ('{"ref_no":"T-1","acc":"6006006001","acc_type":"cd","amt":750000.10,"ccy":"PKR",'
            '"txn":"credit","chq":"10045871","chq_bank":"MCB","val_date":"2026/12/09"}',
            "6006006001"),
}


@pytest.mark.parametrize("bank", list(SAMPLES))
def test_adapter_parses_its_banks_credit_format(bank):
    body, account = SAMPLES[bank]
    t = to_bank_txn(bank, body.encode())
    assert t.bank == bank and t.txn_id == "T-1" and t.account_no == account
    for k, v in EXPECTED_CREDIT.items():
        if k != "account_no":
            assert getattr(t, k) == v, (bank, k, getattr(t, k))
    assert isinstance(t.amount, Decimal)
    assert t.raw_payload == body                     # exact raw message kept


RETURNS = {
    "ABL": '{"txnRef":"R-1","accountNumber":"1","accountType":"PLS","amount":"5.00","currency":"PKR",'
           '"type":"CHQ_RETURN","chequeNo":"9","valueDate":"2026-12-09"}',
    "UBL": '{"transaction":{"id":"R-1","type":"RET","amount_paisa":500,"currency":"PKR",'
           '"value_date":"20261209"},"account":{"number":"1","category":"PLS_SAVING"},'
           '"instrument":{"number":"9"}}',
    "HBL": '{"TXN_ID":"R-1","ACCT_NO":"1","ACCT_TYPE":"PLS","TXN_AMT":"5.00","CCY":"PKR",'
           '"DR_CR":"D","TXN_CODE":"RTN","CHQ_NO":"9","VALUE_DT":"09-12-2026"}',
    "JS": '{"event":"cheque.returned","data":{"txn_ref":"R-1","account":{"number":"1",'
          '"product":"PLS_SAVINGS"},"money":{"value":"5.00","currency":"PKR"},'
          '"cheque":{"serial":"9"},"value_date":"2026-12-09"}}',
    "MEEZAN": '{"NtryRef":"R-1","Acct":{"Id":"1","Tp":"SVGS"},"Amt":{"Ccy":"PKR","Value":"5.00"},'
              '"CdtDbtInd":"DBIT","RtrInd":true,"ValDt":"2026-12-09","ChqNb":"9"}',
    "BOK": '{"ref_no":"R-1","acc":"1","acc_type":"pls","amt":5.00,"ccy":"PKR","txn":"return",'
           '"chq":"9","val_date":"2026/12/09"}',
}


@pytest.mark.parametrize("bank", list(RETURNS))
def test_adapter_parses_its_banks_returned_cheque_format(bank):
    t = to_bank_txn(bank, RETURNS[bank].encode())
    assert (t.txn_type, t.account_type, t.amount, t.cheque_no) == \
           ("CHEQUE_RETURNED", "PLS", Decimal("5.00"), "9")


@pytest.mark.parametrize("bank", list(SAMPLES))
@pytest.mark.parametrize("txn_type", ["CREDIT", "CHEQUE_RETURNED"])
def test_fake_bank_format_round_trips_through_adapter(bank, txn_type):
    m = fakebank.Msg(bank=bank, txn_id="RT-1", account_no="123", account_type="PLS",
                     amount=Decimal("1234567.89"), value_date=date(2026, 12, 20),
                     txn_type=txn_type, cheque_no="00012345", drawee_bank="UBL")
    t = to_bank_txn(bank, fakebank.body_for(m))
    assert (t.txn_id, t.account_no, t.account_type, t.amount, t.txn_type, t.cheque_no, t.value_date) == \
           ("RT-1", "123", "PLS", Decimal("1234567.89"), txn_type, "00012345", date(2026, 12, 20))


# ---------------------------------------------------------------- bad payloads
BAD = [
    ("ABL", "not json", "not valid JSON"),
    ("ABL", '["a list"]', "JSON object"),
    ("ABL", SAMPLES["ABL"][0].replace('"amount":"750000.10",', ""), "Missing field amount"),
    ("ABL", SAMPLES["ABL"][0].replace('"txnRef":"T-1"', '"txnRef":"  "'), "txnRef must not be empty"),
    ("ABL", SAMPLES["ABL"][0].replace('"750000.10"', '"750000.105"'), "sub-paisa"),
    ("ABL", SAMPLES["ABL"][0].replace('"750000.10"', '"-5.00"'), "positive"),
    ("ABL", SAMPLES["ABL"][0].replace('"CD"', '"SAVINGS"'), "accountType"),
    ("ABL", SAMPLES["ABL"][0].replace("2026-12-09", "09/12/2026"), "valueDate"),
    ("UBL", SAMPLES["UBL"][0].replace("75000010", '"75000010"'), "amount_paisa"),
    ("UBL", SAMPLES["UBL"][0].replace("75000010", "750000.10"), "amount_paisa"),
    ("HBL", SAMPLES["HBL"][0].replace('"DR_CR":"C"', '"DR_CR":"D"'), "must be a credit"),
    ("HBL", SAMPLES["HBL"][0].replace('"CLG"', '"POS"'), "TXN_CODE"),
    ("JS", SAMPLES["JS"][0].replace("account.credited", "account.debited"), "event"),
    ("MEEZAN", SAMPLES["MEEZAN"][0].replace('"CRDT"', '"DBIT"'), "Only credits"),
    ("BOK", SAMPLES["BOK"][0].replace("750000.10", '"750000.10"'), "amt must be a number"),
    ("BOK", SAMPLES["BOK"][0].replace("750000.10", "750000.101"), "sub-paisa"),
]


@pytest.mark.parametrize("bank, body, message", BAD,
                         ids=[f"{b}-{m.split()[0]}" for b, _, m in BAD])
def test_adapter_rejects_bad_payload(bank, body, message):
    with pytest.raises(PayloadError, match=message):
        to_bank_txn(bank, body.encode())


def test_bok_json_number_is_read_exactly_not_as_float():
    """0.1 + 0.2 style errors can't happen: JSON numbers become Decimal."""
    body = SAMPLES["BOK"][0].replace("750000.10", "0.30")
    assert to_bank_txn("BOK", body.encode()).amount == Decimal("0.30")


def test_bank_comes_from_the_url_not_the_payload():
    body = SAMPLES["ABL"][0].replace('"txnRef"', '"bank":"HBL","txnRef"')
    assert to_bank_txn("ABL", body.encode()).bank == "ABL"
