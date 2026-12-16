"""One bank notification in each bank's (placeholder) format, as app/adapters.py reads it.

Shared by the Oracle demo page (demo.py) and the MySQL test page (testpage.py), which build
a request, sign it and send it through the real /webhooks/{bank}. No database access here.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any

from .money import to_decimal, to_paisa


def _dumps(d: dict[str, Any]) -> str:
    return json.dumps(d, separators=(",", ":"))


def build_payload(bank: str, *, txn_id: str, account_no: str, amount: Decimal, value_date: date,
                  cheque_no: str | None, returned: bool) -> str:
    """A notification in `bank`'s (placeholder) format, as adapters.py reads it."""
    amt = format(to_decimal(amount), "f")
    chq = cheque_no or None
    if bank == "ABL":
        d = {"txnRef": txn_id, "accountNumber": account_no, "accountType": "CD", "amount": amt,
             "currency": "PKR", "type": "CHQ_RETURN" if returned else "CREDIT",
             "valueDate": value_date.isoformat(), "narration": "DEMO"}
        if chq:
            d["chequeNo"] = chq
        return _dumps(d)
    if bank == "MCB":
        cheque = returned or chq is not None
        d = {"transactionId": txn_id, "creditAccount": account_no, "txnAmount": amt,
             "currencyCode": "PKR", "drCrIndicator": "R" if returned else "C",
             "instrumentType": "CHQ" if cheque else "CASH",
             "valueDate": value_date.strftime("%d-%m-%Y"), "narration": "DEMO"}
        if cheque:
            d["instrumentNo"] = chq or "0"
        return _dumps(d)
    if bank == "UBL":
        d = {"transaction": {"id": txn_id, "amount_paisa": to_paisa(amt), "currency": "PKR",
                             "type": "RET" if returned else "CR",
                             "value_date": value_date.strftime("%Y%m%d")},
             "account": {"number": account_no, "category": "CURRENT"}, "remarks": "DEMO"}
        if chq:
            d["instrument"] = {"number": chq}
        return _dumps(d)
    if bank == "HBL":
        d = {"TXN_ID": txn_id, "ACCT_NO": account_no, "ACCT_TYPE": "CD",
             "TXN_AMT": f"{Decimal(amt):,.2f}", "CCY": "PKR",
             "TXN_CODE": "RTN" if returned else ("CLG" if chq else "CSH"),
             "DR_CR": "D" if returned else "C", "VALUE_DT": value_date.strftime("%d-%m-%Y"),
             "NARR": "DEMO"}
        if chq:
            d["CHQ_NO"] = chq
        return _dumps(d)
    if bank == "JS":
        data: dict[str, Any] = {"txn_ref": txn_id,
                                "account": {"number": account_no, "product": "CURRENT_DEPOSIT"},
                                "money": {"value": amt, "currency": "PKR"},
                                "value_date": value_date.isoformat(), "description": "DEMO"}
        if chq:
            data["cheque"] = {"serial": chq}
        return _dumps({"event": "cheque.returned" if returned else "account.credited",
                       "event_id": f"EV-{txn_id}", "data": data})
    if bank == "MEEZAN":
        d = {"NtryRef": txn_id, "Acct": {"Id": account_no, "Tp": "CACC"},
             "Amt": {"Value": amt, "Ccy": "PKR"}, "CdtDbtInd": "DBIT" if returned else "CRDT",
             "RtrInd": returned, "ValDt": value_date.isoformat(), "AddtlInf": "DEMO"}
        if chq:
            d["ChqNb"] = chq
        return _dumps(d)
    if bank == "BOK":
        d = {"ref_no": txn_id, "acc": account_no, "acc_type": "cd", "amt": "@AMT@", "ccy": "PKR",
             "txn": "return" if returned else "credit", "val_date": value_date.strftime("%Y/%m/%d"),
             "memo": "DEMO"}
        if chq:
            d["chq"] = chq
        return _dumps(d).replace('"@AMT@"', amt)            # BOK sends the amount as a JSON number
    raise ValueError(f"Unknown bank {bank!r}")
