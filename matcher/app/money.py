"""Money helpers. Amounts are always Decimal (Oracle NUMBER is fetched as Decimal), never float.

Floats are refused everywhere: a float can't represent most paisa amounts exactly.
"""

from decimal import Decimal

PAISA_PER_RUPEE = 100
_TWO_PLACES = Decimal("0.01")


def to_decimal(value: Decimal | str | int) -> Decimal:
    """Parse an amount into an exact Decimal with at most 2 decimal places."""
    if isinstance(value, float):
        raise TypeError("Money must not be a float; pass a Decimal or a string like '1250.50'")
    if isinstance(value, bool):
        raise TypeError("Money must not be a bool")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (str, int)):
        d = Decimal(str(value).strip())
    else:
        raise TypeError(f"Unsupported money type: {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"Money must be a finite number, got {value!r}")
    if d != d.quantize(_TWO_PLACES):
        raise ValueError(f"Money has more than 2 decimal places (sub-paisa): {value!r}")
    return d.quantize(_TWO_PLACES)


def to_paisa(value: Decimal | str | int) -> int:
    """Decimal rupees -> integer paisa, exactly."""
    d = to_decimal(value)
    return int(d * PAISA_PER_RUPEE)


def from_paisa(paisa: int) -> Decimal:
    """Integer paisa -> Decimal rupees with 2 places, exactly."""
    if isinstance(paisa, bool) or not isinstance(paisa, int):
        raise TypeError(f"Paisa must be an int, got {type(paisa).__name__}")
    return (Decimal(paisa) / PAISA_PER_RUPEE).quantize(_TWO_PLACES)
