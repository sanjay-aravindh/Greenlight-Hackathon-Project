from decimal import Decimal

import pytest

from shop.discounts import discount_for, find_rule, normalize_code
from shop.errors import ExpiredCodeError, InvalidCodeError


def test_no_code_means_no_discount(now):
    assert discount_for(None, Decimal("80.00"), now) == Decimal("0.00")
    assert discount_for("   ", Decimal("80.00"), now) == Decimal("0.00")


def test_normalize_code():
    assert normalize_code("  save10 ") == "SAVE10"
    assert normalize_code(None) is None


def test_percent_code(now):
    assert discount_for("SAVE10", Decimal("80.00"), now) == Decimal("9.00")


def test_codes_are_case_insensitive(now):
    assert discount_for("save10", Decimal("80.00"), now) == Decimal("8.00")


def test_codes_with_digits_are_valid():
    assert find_rule("SAVE10").code == "SAVE10"
    assert find_rule("BIG20").code == "BIG20"


def test_minimum_spend_is_inclusive(now):
    assert discount_for("BIG20", Decimal("100.00"), now) == Decimal("20.00")
    assert discount_for("FIVEOFF", Decimal("25.00"), now) == Decimal("5.00")


def test_below_minimum_spend_gives_nothing(now):
    assert discount_for("BIG20", Decimal("99.99"), now) == Decimal("0.00")


def test_fixed_discount_never_exceeds_subtotal(now):
    assert discount_for("WELCOME", Decimal("6.00"), now) == Decimal("6.00")


def test_unexpired_code_works_with_default_now():
    assert discount_for("WELCOME", Decimal("40.00")) == Decimal("10.00")


def test_expired_code(now):
    with pytest.raises(ExpiredCodeError):
        discount_for("SUMMER", Decimal("80.00"), now)


@pytest.mark.parametrize("code", ["SAVE-10", "AB", "NOTAREALCODE"])
def test_bad_codes(code, now):
    with pytest.raises(InvalidCodeError):
        discount_for(code, Decimal("80.00"), now)
