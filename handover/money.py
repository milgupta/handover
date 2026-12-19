"""Money helpers. Every amount in this project is an integer number of cents.

Floats are never used for money because the migration invariants compare
balances to the cent, and binary floating point cannot promise that.
"""

from __future__ import annotations


def to_cents(text: str) -> int:
    """Parse a money string such as "1,234.56", "-12.5" or "(412.80)" into cents.

    An empty cell is zero, because the legacy exports leave the unused
    debit or credit column blank. Parentheses mean a negative amount.
    """
    cleaned = text.strip().replace(",", "").replace("$", "")
    if not cleaned:
        return 0
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1]
    if cleaned.startswith("-"):
        negative = not negative
        cleaned = cleaned[1:]
    whole, _, fraction = cleaned.partition(".")
    fraction = (fraction + "00")[:2]
    if not (whole or "0").isdigit() or not fraction.isdigit():
        raise ValueError(f"not a money amount: {text!r}")
    cents = int(whole or "0") * 100 + int(fraction)
    return -cents if negative else cents


def plain(cents: int) -> str:
    """Format cents as a bare decimal with thousands separators, e.g. "1,234.56"."""
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100:,}.{abs(cents) % 100:02d}"


def fmt(cents: int) -> str:
    """Format cents for people, e.g. "$1,234.56" or "-$5.00"."""
    sign = "-" if cents < 0 else ""
    return f"{sign}${abs(cents) // 100:,}.{abs(cents) % 100:02d}"
