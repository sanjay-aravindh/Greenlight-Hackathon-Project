"""Discount codes and the rules behind them."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from shop.dates import is_expired, parse_timestamp
from shop.errors import ExpiredCodeError, InvalidCodeError
from shop.money import percent_of, to_money

# A code is 4 to 12 upper-case letters or digits, e.g. SAVE10 or WELCOME.
CODE_PATTERN = re.compile(r"^[A-Z0-9]{4,12}$")


@dataclass(frozen=True)
class DiscountRule:
    code: str
    kind: str  # "percent" or "fixed"
    value: Decimal
    min_spend: Decimal = Decimal("0")
    expires_at: datetime | None = None


RULES = {
    "SAVE10": DiscountRule("SAVE10", "percent", Decimal("10")),
    "BIG20": DiscountRule("BIG20", "percent", Decimal("20"), min_spend=Decimal("100")),
    "FIVEOFF": DiscountRule("FIVEOFF", "fixed", Decimal("5"), min_spend=Decimal("25")),
    "SUMMER": DiscountRule("SUMMER", "percent", Decimal("15"),
                           expires_at=parse_timestamp("2020-09-01T00:00:00+00:00")),
    "WELCOME": DiscountRule("WELCOME", "fixed", Decimal("10"),
                            expires_at=parse_timestamp("2099-01-01T00:00:00+00:00")),
}


def normalize_code(code: str | None) -> str | None:
    """Trim and upper-case a code typed by a customer. None or blank means no code."""
    if code is None:
        return None
    code = code.strip().upper()
    return code or None


def find_rule(code: str) -> DiscountRule:
    if not CODE_PATTERN.match(code):
        raise InvalidCodeError(f"malformed code: {code!r}")
    rule = RULES.get(code)
    if rule is None:
        raise InvalidCodeError(f"unknown code: {code}")
    return rule


def discount_for(code: str | None, subtotal, now: datetime | None = None) -> Decimal:
    """Return the discount amount that `code` gives on `subtotal`.

    No code gives no discount. A subtotal under the rule's minimum spend gives
    no discount. A discount never exceeds the subtotal.
    """
    code = normalize_code(code)
    if code is None:
        return Decimal("0.00")
    rule = find_rule(code)
    if rule.expires_at is not None and is_expired(rule.expires_at, now):
        raise ExpiredCodeError(f"code {code} has expired")
    subtotal = to_money(subtotal)
    meets_minimum = subtotal >= rule.min_spend
    if not meets_minimum:
        return Decimal("0.00")
    if rule.kind == "percent":
        amount = percent_of(subtotal, rule.value)
    else:
        amount = to_money(rule.value)
    return min(amount, subtotal)
