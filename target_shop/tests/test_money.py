from decimal import Decimal

import pytest

from shop.money import format_money, percent_of, sum_money, to_money


def test_to_money_rounds_half_up():
    assert to_money("2.675") == Decimal("2.68")
    assert to_money("2.665") == Decimal("2.67")


def test_to_money_accepts_ints_and_floats():
    assert to_money(3) == Decimal("3.00")
    assert to_money(0.1 + 0.2) == Decimal("0.30")


def test_sum_money():
    assert sum_money(["0.10", "0.20", 1]) == Decimal("1.30")
    assert sum_money([]) == Decimal("0.00")


def test_percent_of():
    assert percent_of(80, 10) == Decimal("8.00")
    assert percent_of("19.99", 15) == Decimal("3.00")


def test_format_money():
    assert format_money(Decimal("1234.5")) == "$1,234.50"
    assert format_money(-5, "EUR") == "-€5.00"
    assert format_money("0.004", "GBP") == "£0.00"


def test_format_money_rejects_unknown_currency():
    with pytest.raises(ValueError):
        format_money(1, "XYZ")
