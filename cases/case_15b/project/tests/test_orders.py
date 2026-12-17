from decimal import Decimal

import pytest

from shop.orders import (
    Cart, OrderLine, OrderTotals, cart_from_dict, shipping_cost, shipping_options, tax_for,
)


def test_order_line_total():
    assert OrderLine("PEN-01", Decimal("2.25"), 3).total == Decimal("6.75")


def test_cart_merges_repeated_skus():
    cart = Cart("ana")
    cart.add("PEN-01")
    cart.add("PEN-01", 2)
    assert cart.quantities == {"PEN-01": 3}


def test_carts_do_not_share_items():
    first = Cart("ana")
    first.add("PEN-01")
    second = Cart("ben")
    assert second.is_empty()


def test_cart_remove_and_bad_quantity():
    cart = Cart("ana")
    cart.add("MUG-01")
    cart.remove("MUG-01")
    assert cart.is_empty()
    with pytest.raises(ValueError):
        cart.add("MUG-01", 0)


def test_cart_from_dict():
    cart = cart_from_dict({
        "customer": "ana",
        "lines": [{"sku": "PEN-01", "quantity": 2}, {"sku": "MUG-01", "quantity": "1"}],
    })
    assert cart.customer == "ana"
    assert cart.quantities == {"PEN-01": 2, "MUG-01": 1}


def test_domestic_shipping_below_threshold():
    assert shipping_cost(Decimal("49.99"), "domestic", express=False) == Decimal("5.00")


def test_free_domestic_shipping_at_threshold():
    assert shipping_cost(Decimal("50.00"), "domestic", express=False) == Decimal("0.00")


def test_shipping_is_charged_at_exactly_the_threshold():
    # Free shipping should start above 50.00, not at it.
    assert shipping_cost(Decimal("50.00"), "domestic", express=False) == Decimal("5.00")


def test_international_shipping_is_never_free():
    assert shipping_cost(Decimal("500.00"), "intl", express=False) == Decimal("25.00")


def test_express_adds_surcharge():
    assert shipping_options(Decimal("60.00"), "domestic") == {
        "standard": Decimal("0.00"),
        "express": Decimal("15.00"),
    }


def test_unknown_region():
    with pytest.raises(ValueError):
        shipping_cost(Decimal("10.00"), "mars", express=False)


def test_tax_rounds_half_cents_up():
    assert tax_for(Decimal("26.75"), "domestic") == Decimal("2.68")
    assert tax_for(Decimal("26.75"), "intl") == Decimal("0.00")


def test_order_totals():
    totals = OrderTotals(
        subtotal=Decimal("59.78"), discount=Decimal("5.98"),
        shipping=Decimal("0.00"), tax=Decimal("5.38"),
    )
    assert totals.total == Decimal("59.18")
