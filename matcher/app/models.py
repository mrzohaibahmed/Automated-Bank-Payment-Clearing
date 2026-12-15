"""Domain objects shared by the matching engine and the database layer."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .money import to_decimal

BANKS = frozenset({"ABL", "UBL", "HBL", "JS", "MEEZAN", "BOK"})
ACCOUNT_TYPES = frozenset({"CD", "PLS"})
TXN_TYPES = frozenset({"CREDIT", "CHEQUE_RETURNED"})


class SourceDataError(Exception):
    """A collection record from the source system can't be read safely.

    The matcher then sends the bank txn to review instead of deciding on
    partial data (a skipped record could make another one look unique).
    """


class ClearFailed(Exception):
    """Clearing in the source system (EBS) failed. Its changes were undone; the bank txn
    goes to review instead."""


@dataclass(frozen=True)
class ClearOutcome:
    """What a backend's clear_collection did: rows changed (1, or 0 if the record was no
    longer REMITTED) and details for the response (e.g. EBS status before/after)."""

    changed: int
    ebs: dict = field(default_factory=dict)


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
class Collection:
    """One EBS collection record (COL-xxxxx)."""

    col_no: str
    customer: str
    amount: Decimal
    payment_mode: str
    receipt_date: date
    maturity_date: date | None
    cheque_no: str | None
    bank_ref: str | None
    remit_bank: str
    remit_account: str
    account_type: str
    status: str
    customer_bank: str | None = None


@dataclass(frozen=True)
class Decision:
    """What the engine decided for one bank transaction."""

    outcome: str                      # 'CLEAR' or 'REVIEW'
    reason_code: str
    reason_detail: str
    col_no: str | None = None         # the record to clear / the record concerned
    priority: str = "NORMAL"          # 'HIGH' or 'NORMAL' (review only)
    candidates: tuple[str, ...] = ()
    trace: tuple[tuple[str, tuple[str, ...]], ...] = field(default=())  # (step, remaining col_nos)
