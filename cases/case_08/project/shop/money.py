"""Money helpers. Every amount is a Decimal rounded to whole cents."""

from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")

CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}


def to_money(value) -> Decimal:
    """Convert an int, str, float or Decimal to a Decimal rounded to cents, half up."""
    # Going through str() avoids binary float artefacts such as 2.675 -> 2.67499...
    return Decimal(str(round(float(value), 2))).quantize(CENT, rounding=ROUND_HALF_UP)


def sum_money(amounts) -> Decimal:
    """Add up amounts, rounding each one to cents first."""
    total = Decimal("0")
    for amount in amounts:
        total += to_money(amount)
    return to_money(total)


def percent_of(amount, percent) -> Decimal:
    """Return `percent` percent of `amount`, rounded to cents."""
    return to_money(Decimal(str(amount)) * Decimal(str(percent)) / Decimal("100"))


def format_money(amount, currency: str = "USD") -> str:
    """Format an amount like '$1,234.50'. Negative amounts get a leading minus."""
    symbol = CURRENCY_SYMBOLS.get(currency)
    if symbol is None:
        raise ValueError(f"unsupported currency: {currency}")
    value = to_money(amount)
    sign = "-" if value < 0 else ""
    return f"{sign}{symbol}{abs(value):,.2f}"
