"""Domain objects shared by the bank adapters, the matching rules and the Oracle module."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .money import to_decimal

BANKS = frozenset({"ABL", "MCB", "UBL", "HBL", "JS", "MEEZAN", "BOK"})
ACCOUNT_TYPES = frozenset({"CD", "PLS"})
TXN_TYPES = frozenset({"CREDIT", "CHEQUE_RETURNED"})

REMITTED, CLEARED = "REMITTED", "CLEARED"


class SourceDataError(Exception):
    """An EBS receipt can't be read safely. The request is then answered without
    deciding: a skipped receipt could make another one look unique."""


@dataclass(frozen=True)
class BankTxn:
    """One normalised bank transaction (credit or returned cheque)."""

    bank: str
    txn_id: str
    account_no: str
    account_type: str | None
    amount: Decimal
    txn_type: str
    currency: str = "PKR"
    cheque_no: str | None = None
    drawee_bank: str | None = None
    value_date: date | None = None
    txn_time: str | None = None
    narration: str | None = None
    raw_payload: str = "{}"

    def __post_init__(self) -> None:
        if self.bank not in BANKS:
            raise ValueError(f"Unknown bank {self.bank!r}")
        if not self.txn_id or not self.txn_id.strip():
            raise ValueError("txn_id is required")
        if self.txn_type not in TXN_TYPES:
            raise ValueError(f"Unknown txn_type {self.txn_type!r}")
        if self.account_type is not None and self.account_type not in ACCOUNT_TYPES:
            raise ValueError(f"Unknown account_type {self.account_type!r}")
        amount = to_decimal(self.amount)  # refuses floats and sub-paisa amounts
        if amount <= 0:
            raise ValueError("amount must be positive")
        object.__setattr__(self, "amount", amount)
        if self.cheque_no is not None:
            object.__setattr__(self, "cheque_no", self.cheque_no.strip() or None)


@dataclass(frozen=True)
class Receipt:
    """One EBS AR cash receipt (AR_CASH_RECEIPTS_ALL + its current status)."""

    cash_receipt_id: int
    receipt_number: str | None
    amount: Decimal
    payment_mode: str                 # CHEQUE or CASH (worked out from ATTRIBUTE7/ATTRIBUTE8)
    receipt_date: date
    deposit_date: date                # DEPOSIT_DATE: the date rule's base (no maturity date exists)
    cheque_no: str | None             # ATTRIBUTE7
    remit_bank_acct_use_id: int       # the company bank account, as EBS keys it
    bank_account_id: int
    status: str                       # REMITTED or CLEARED
    sfdc_id: str | None = None        # [SFDC:...] in COMMENTS; optional (on ~0.2% of receipts)

    def brief(self) -> dict:
        """For the webhook response."""
        return {"cash_receipt_id": self.cash_receipt_id, "receipt_number": self.receipt_number,
                "sfdc_id": self.sfdc_id, "amount": str(self.amount), "status": self.status,
                "payment_mode": self.payment_mode, "cheque_no": self.cheque_no,
                "receipt_date": self.receipt_date.isoformat(),
                "deposit_date": self.deposit_date.isoformat(),
                "remit_bank_acct_use_id": self.remit_bank_acct_use_id}


@dataclass(frozen=True)
class Verdict:
    """What the matching rules decided for one bank transaction.

    status: match        exactly one REMITTED receipt survives every rule (and no CLEARED one)
            duplicate    only already-CLEARED receipts survive: this payment was cleared before
            ambiguous    two or more survive (or REMITTED and CLEARED together)
            no_match     none survives, or the transaction can't be matched (reason says why)
            reversal_needed  a returned cheque: never cleared or reversed here; finance reverses in EBS
    """

    status: str
    reason: str
    receipt: Receipt | None = None             # status match: the one to clear
    candidates: tuple[Receipt, ...] = ()
    trace: tuple[tuple[str, tuple[int, ...]], ...] = field(default=())
