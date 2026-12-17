from decimal import Decimal

import pytest

from shop.checkout import checkout
from shop.errors import OutOfStockError, UnknownProductError
from shop.orders import Cart


def make_cart(**quantities):
    cart = Cart("ana")
    for sku, quantity in quantities.items():
        cart.add(sku.replace("_", "-"), quantity)
    return cart


def test_checkout_without_code(catalog, now):
    receipt = checkout(make_cart(TEE_01=2, PEN_01=1), catalog, "domestic", now=now)
    assert receipt.totals.subtotal == Decimal("42.23")
    assert receipt.totals.shipping == Decimal("5.00")
    assert receipt.totals.tax == Decimal("4.22")
    assert receipt.totals.total == Decimal("51.45")
    assert receipt.notes == []


def test_checkout_with_code_gets_free_shipping(catalog, now):
    receipt = checkout(make_cart(BOOK_01=2, NOTE_01=1), catalog, "domestic", code="SAVE10", now=now)
    assert receipt.totals.subtotal == Decimal("59.78")
    assert receipt.totals.discount == Decimal("5.98")
    assert receipt.totals.shipping == Decimal("0.00")
    assert receipt.totals.tax == Decimal("5.38")
    assert receipt.totals.total == Decimal("59.18")


def test_checkout_rounds_tax_half_up(catalog, now):
    receipt = checkout(make_cart(BAG_01=1), catalog, "domestic", now=now)
    assert receipt.totals.tax == Decimal("2.68")
    assert receipt.totals.total == Decimal("34.43")


def test_unknown_code_is_noted_not_fatal(catalog, now):
    receipt = checkout(make_cart(MUG_01=2), catalog, "eu", code="BOGUS1", now=now)
    assert receipt.totals.discount == Decimal("0.00")
    assert receipt.totals.shipping == Decimal("12.00")
    assert receipt.notes == ["code not applied: unknown code: BOGUS1"]


def test_expired_code_is_noted_not_fatal(catalog, now):
    receipt = checkout(make_cart(MUG_01=1), catalog, "intl", code="SUMMER", now=now)
    assert receipt.totals.discount == Decimal("0.00")
    assert receipt.notes == ["code not applied: code SUMMER has expired"]


def test_out_of_stock(catalog, now):
    with pytest.raises(OutOfStockError):
        checkout(make_cart(MUG_01=5), catalog, "domestic", now=now)


def test_unknown_product(catalog, now):
    with pytest.raises(UnknownProductError):
        checkout(make_cart(NOPE_99=1), catalog, "domestic", now=now)


def test_empty_cart(catalog, now):
    with pytest.raises(ValueError):
        checkout(Cart("ana"), catalog, "domestic", now=now)


def test_receipt_summary(catalog, now):
    receipt = checkout(make_cart(PEN_01=2), catalog, "domestic", now=now)
    assert receipt.summary() == "2 x PEN-01  $4.50\nTotal: $9.95"
