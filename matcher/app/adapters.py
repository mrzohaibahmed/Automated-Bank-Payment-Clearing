"""One adapter per bank: that bank's JSON -> our normalised BankTxn.

The bank code always comes from the authenticated URL (/webhooks/{bank}),
never from the payload. JSON decimals are parsed as Decimal, never float.

Every format here is a PLACEHOLDER until each bank sends its official API spec
(shaped like typical Pakistani corporate credit notifications):
  ABL     flat camelCase; amount "750000.00"; date YYYY-MM-DD; type CREDIT / CHQ_RETURN
  MCB     camelCase; amount "750000.00"; date DD-MM-YYYY; drCrIndicator C/R; instrumentType CHQ/CASH/IBFT/RAAST
  UBL     nested snake_case; amount in integer paisa; date YYYYMMDD; type CR / RET
  HBL     UPPER_CASE keys; amount "750,000.00"; date DD-MM-YYYY; TXN_CODE CLG/CSH/RTN
  JS      event envelope {event, event_id, data{...}}; product CURRENT_DEPOSIT / PLS_SAVINGS
  MEEZAN  ISO-20022 style (camt.054-like); Acct.Tp CACC / SVGS; CdtDbtInd + RtrInd
  BOK     short lowercase keys; amount as a raw JSON NUMBER; date YYYY/MM/DD
"""

import json
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from .models import BankTxn
from .money import from_paisa


class PayloadError(ValueError):
    """The message is authentic but can't be understood. Never reaches matching."""


# ---------------------------------------------------------------- helpers
def parse_json(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body.decode("utf-8"), parse_float=Decimal)
    except ValueError as exc:      # bad UTF-8, bad JSON, or an integer too long to read
        raise PayloadError(f"Body is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PayloadError("Body must be a JSON object")
    return data


def _get(obj: Any, *path: str, required: bool = True) -> Any:
    cur = obj
    for key in path:
        if not isinstance(cur, dict) or key not in cur or cur[key] is None:
            if required:
                raise PayloadError(f"Missing field {'.'.join(path)}")
            return None
        cur = cur[key]
    return cur


def _str(obj: Any, *path: str, required: bool = True) -> str | None:
    v = _get(obj, *path, required=required)
    if v is None:
        return None
    if not isinstance(v, str):
        raise PayloadError(f"Field {'.'.join(path)} must be a string")
    if not v.strip():
        if required:
            raise PayloadError(f"Field {'.'.join(path)} must not be empty")
        return None            # optional field sent as "" means "not given"
    return v.strip()


def _amount_str(text: str, field: str) -> Decimal:
    try:
        return Decimal(text.strip())
    except Exception as exc:
        raise PayloadError(f"Field {field} is not a valid amount: {text!r}") from exc


def _date(text: str | None, fmt: str, field: str) -> date | None:
    if text is None:
        return None
    try:
        return datetime.strptime(text, fmt).date()
    except ValueError as exc:
        raise PayloadError(f"Field {field} must be a date in format {fmt}: {text!r}") from exc


def _pick(value: str, mapping: dict[str, str], field: str) -> str:
    if value not in mapping:
        raise PayloadError(f"Field {field} has unexpected value {value!r}; "
                           f"expected one of {sorted(mapping)}")
    return mapping[value]


def _build(bank: str, raw: str, **kw: Any) -> BankTxn:
    try:
        return BankTxn(bank=bank, raw_payload=raw, **kw)
    except (ValueError, TypeError) as exc:
        raise PayloadError(str(exc)) from exc


# ---------------------------------------------------------------- ABL
# PLACEHOLDER FORMAT - replace with the official ABL API spec
def parse_abl(d: dict, raw: str) -> BankTxn:
    return _build(
        "ABL", raw,
        txn_id=_str(d, "txnRef"),
        account_no=_str(d, "accountNumber"),
        account_type=_pick(_str(d, "accountType"), {"CD": "CD", "PLS": "PLS"}, "accountType"),
        amount=_amount_str(_str(d, "amount"), "amount"),
        currency=_str(d, "currency"),
        txn_type=_pick(_str(d, "type"), {"CREDIT": "CREDIT", "CHQ_RETURN": "RETURN"}, "type"),
        cheque_no=_str(d, "chequeNo", required=False),
        drawee_bank=_str(d, "draweeBank", required=False),
        value_date=_date(_str(d, "valueDate"), "%Y-%m-%d", "valueDate"),
        txn_time=_str(d, "postedAt", required=False),
        narration=_str(d, "narration", required=False))


# ---------------------------------------------------------------- MCB
# PLACEHOLDER FORMAT - replace with the official MCB API spec
# {"transactionId":"MCB2026121500012345","creditAccount":"0987654321",
#  "accountTitle":"KOHAT CEMENT COMPANY LTD","txnAmount":"2000000.00","currencyCode":"PKR",
#  "drCrIndicator":"C","instrumentType":"CHQ","instrumentNo":"14786293","draweeBankCode":"ABL",
#  "valueDate":"15-12-2026","postingDateTime":"2026-12-15T10:15:00+05:00",
#  "narration":"CHQ DEP QURESHI BROTHERS"}
# drCrIndicator: C credit, R returned cheque. instrumentType: CHQ / CASH / IBFT / RAAST.
# instrumentNo is a cheque number only for CHQ (for IBFT/RAAST it is a transfer reference,
# so it is not used as the cheque number). No account type is sent.
MCB_INSTRUMENTS = ("CHQ", "CASH", "IBFT", "RAAST")


def parse_mcb(d: dict, raw: str) -> BankTxn:
    txn_type = _pick(_str(d, "drCrIndicator"), {"C": "CREDIT", "R": "RETURN"}, "drCrIndicator")
    instrument = _pick(_str(d, "instrumentType"), {k: k for k in MCB_INSTRUMENTS}, "instrumentType")
    if txn_type == "RETURN" and instrument != "CHQ":
        raise PayloadError(f"A returned item (drCrIndicator R) must be a cheque, got {instrument!r}")
    is_cheque = instrument == "CHQ"
    _str(d, "accountTitle", required=False)          # type-checked only; not used for matching
    return _build(
        "MCB", raw,
        txn_id=_str(d, "transactionId"),
        account_no=_str(d, "creditAccount"),
        account_type=None,
        amount=_amount_str(_str(d, "txnAmount"), "txnAmount"),
        currency=_str(d, "currencyCode"),
        txn_type=txn_type,
        cheque_no=_str(d, "instrumentNo", required=is_cheque) if is_cheque else None,
        drawee_bank=_str(d, "draweeBankCode", required=False) if is_cheque else None,
        value_date=_date(_str(d, "valueDate"), "%d-%m-%Y", "valueDate"),
        txn_time=_str(d, "postingDateTime", required=False),
        narration=_str(d, "narration", required=False))


# ---------------------------------------------------------------- UBL
# PLACEHOLDER FORMAT - replace with the official UBL API spec
def parse_ubl(d: dict, raw: str) -> BankTxn:
    paisa = _get(d, "transaction", "amount_paisa")
    if isinstance(paisa, bool) or not isinstance(paisa, int):
        raise PayloadError("Field transaction.amount_paisa must be an integer")
    instrument = _get(d, "instrument", required=False) or {}
    return _build(
        "UBL", raw,
        txn_id=_str(d, "transaction", "id"),
        account_no=_str(d, "account", "number"),
        account_type=_pick(_str(d, "account", "category"),
                           {"CURRENT": "CD", "PLS_SAVING": "PLS"}, "account.category"),
        amount=from_paisa(paisa),
        currency=_str(d, "transaction", "currency"),
        txn_type=_pick(_str(d, "transaction", "type"),
                       {"CR": "CREDIT", "RET": "RETURN"}, "transaction.type"),
        cheque_no=_str(instrument, "number", required=False),
        drawee_bank=_str(instrument, "drawee", required=False),
        value_date=_date(_str(d, "transaction", "value_date"), "%Y%m%d", "transaction.value_date"),
        txn_time=_str(d, "transaction", "timestamp", required=False),
        narration=_str(d, "remarks", required=False))


# ---------------------------------------------------------------- HBL
# PLACEHOLDER FORMAT - replace with the official HBL API spec
def parse_hbl(d: dict, raw: str) -> BankTxn:
    code = _str(d, "TXN_CODE")
    dr_cr = _str(d, "DR_CR")
    txn_type = _pick(code, {"CLG": "CREDIT", "CSH": "CREDIT", "RTN": "RETURN"}, "TXN_CODE")
    if txn_type == "CREDIT" and dr_cr != "C":
        raise PayloadError(f"TXN_CODE {code} must be a credit (DR_CR 'C'), got {dr_cr!r}")
    amt = _str(d, "TXN_AMT").replace(",", "")
    return _build(
        "HBL", raw,
        txn_id=_str(d, "TXN_ID"),
        account_no=_str(d, "ACCT_NO"),
        account_type=_pick(_str(d, "ACCT_TYPE"), {"CD": "CD", "PLS": "PLS"}, "ACCT_TYPE"),
        amount=_amount_str(amt, "TXN_AMT"),
        currency=_str(d, "CCY"),
        txn_type=txn_type,
        cheque_no=_str(d, "CHQ_NO", required=False),
        drawee_bank=_str(d, "DRAWEE", required=False),
        value_date=_date(_str(d, "VALUE_DT"), "%d-%m-%Y", "VALUE_DT"),
        txn_time=_str(d, "TXN_DTTM", required=False),
        narration=_str(d, "NARR", required=False))


# ---------------------------------------------------------------- JS
# PLACEHOLDER FORMAT - replace with the official JS API spec
def parse_js(d: dict, raw: str) -> BankTxn:
    txn_type = _pick(_str(d, "event"),
                     {"account.credited": "CREDIT", "cheque.returned": "RETURN"}, "event")
    data = _get(d, "data")
    cheque = _get(data, "cheque", required=False) or {}
    return _build(
        "JS", raw,
        txn_id=_str(data, "txn_ref"),
        account_no=_str(data, "account", "number"),
        account_type=_pick(_str(data, "account", "product"),
                           {"CURRENT_DEPOSIT": "CD", "PLS_SAVINGS": "PLS"}, "data.account.product"),
        amount=_amount_str(_str(data, "money", "value"), "data.money.value"),
        currency=_str(data, "money", "currency"),
        txn_type=txn_type,
        cheque_no=_str(cheque, "serial", required=False),
        drawee_bank=_str(cheque, "bank", required=False),
        value_date=_date(_str(data, "value_date"), "%Y-%m-%d", "data.value_date"),
        txn_time=_str(d, "occurred_at", required=False),
        narration=_str(data, "description", required=False))


# ---------------------------------------------------------------- MEEZAN
# PLACEHOLDER FORMAT - replace with the official Meezan API spec
def parse_meezan(d: dict, raw: str) -> BankTxn:
    returned = _get(d, "RtrInd", required=False)
    if returned is not None and not isinstance(returned, bool):
        raise PayloadError("Field RtrInd must be true or false")
    ind = _str(d, "CdtDbtInd")
    if returned:
        txn_type = "RETURN"
    elif ind == "CRDT":
        txn_type = "CREDIT"
    else:
        raise PayloadError(f"Only credits and returns are accepted; CdtDbtInd={ind!r}")
    return _build(
        "MEEZAN", raw,
        txn_id=_str(d, "NtryRef"),
        account_no=_str(d, "Acct", "Id"),
        account_type=_pick(_str(d, "Acct", "Tp"), {"CACC": "CD", "SVGS": "PLS"}, "Acct.Tp"),
        amount=_amount_str(_str(d, "Amt", "Value"), "Amt.Value"),
        currency=_str(d, "Amt", "Ccy"),
        txn_type=txn_type,
        cheque_no=_str(d, "ChqNb", required=False),
        drawee_bank=_str(d, "DrweBk", required=False),
        value_date=_date(_str(d, "ValDt"), "%Y-%m-%d", "ValDt"),
        txn_time=_str(d, "BookgDtTm", required=False),
        narration=_str(d, "AddtlInf", required=False))


# ---------------------------------------------------------------- BOK
# PLACEHOLDER FORMAT - replace with the official BOK API spec
def parse_bok(d: dict, raw: str) -> BankTxn:
    amt = _get(d, "amt")
    if isinstance(amt, bool) or not isinstance(amt, (Decimal, int)):
        raise PayloadError("Field amt must be a number")
    return _build(
        "BOK", raw,
        txn_id=_str(d, "ref_no"),
        account_no=_str(d, "acc"),
        account_type=_pick(_str(d, "acc_type"), {"cd": "CD", "pls": "PLS"}, "acc_type"),
        amount=Decimal(amt),
        currency=_str(d, "ccy"),
        txn_type=_pick(_str(d, "txn"), {"credit": "CREDIT", "return": "RETURN"}, "txn"),
        cheque_no=_str(d, "chq", required=False),
        drawee_bank=_str(d, "chq_bank", required=False),
        value_date=_date(_str(d, "val_date"), "%Y/%m/%d", "val_date"),
        txn_time=_str(d, "time", required=False),
        narration=_str(d, "memo", required=False))


ADAPTERS: dict[str, Callable[[dict, str], BankTxn]] = {
    "ABL": parse_abl, "MCB": parse_mcb, "UBL": parse_ubl, "HBL": parse_hbl,
    "JS": parse_js, "MEEZAN": parse_meezan, "BOK": parse_bok,
}


def to_bank_txn(bank: str, body: bytes) -> BankTxn:
    """Parse an authenticated body for `bank`. Raises PayloadError if it can't."""
    data = parse_json(body)
    try:
        return ADAPTERS[bank](data, body.decode("utf-8"))
    except PayloadError:
        raise
    except (ValueError, TypeError, ArithmeticError) as exc:
        # e.g. an amount like "1E+40": decimal.InvalidOperation is an ArithmeticError
        raise PayloadError(f"Payload can't be read: {type(exc).__name__}: {exc}") from exc
