"""Working-day arithmetic for the value-date window.

Working days are Monday to Friday, minus bank holidays.
DEFAULT_HOLIDAYS holds only fixed-date Pakistan holidays. Religious holidays
(Eid, Ashura, Eid Milad-un-Nabi) move each year and must be added from the
official State Bank of Pakistan list before production use.
"""

from collections.abc import Iterable
from datetime import date, timedelta


def _fixed(year: int) -> set[date]:
    return {
        date(year, 2, 5),    # Kashmir Day
        date(year, 3, 23),   # Pakistan Day
        date(year, 5, 1),    # Labour Day
        date(year, 7, 1),    # Bank holiday
        date(year, 8, 14),   # Independence Day
        date(year, 11, 9),   # Iqbal Day
        date(year, 12, 25),  # Quaid-e-Azam Day
    }


DEFAULT_HOLIDAYS: frozenset[date] = frozenset(d for y in range(2025, 2029) for d in _fixed(y))


def is_working_day(d: date, holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> bool:
    return d.weekday() < 5 and d not in holidays


def add_working_days(start: date, n: int, holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> date:
    """The date n working days after start (start itself is not counted)."""
    if n < 0:
        raise ValueError("n must be >= 0")
    hol = frozenset(holidays)
    d = start
    remaining = n
    while remaining > 0:
        d += timedelta(days=1)
        if is_working_day(d, hol):
            remaining -= 1
    return d


def within_working_days(value: date, base: date, n: int,
                        holidays: Iterable[date] = DEFAULT_HOLIDAYS) -> bool:
    """True if base <= value <= base + n working days. Earlier than base is never a match."""
    return base <= value <= add_working_days(base, n, holidays)
