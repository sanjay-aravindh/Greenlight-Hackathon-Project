"""Gift wrapping fees."""

from decimal import Decimal

from shop import orders


def test_gift_wrapping_costs_a_flat_fee():
    assert orders.gift_wrap_fee(items=1) == Decimal("2.50")


def test_gift_wrapping_is_free_from_five_items():
    assert orders.gift_wrap_fee(items=5) == Decimal("0.00")


def test_gift_wrapping_is_no_longer_offered():
    assert not hasattr(orders, "gift_wrap_fee")
