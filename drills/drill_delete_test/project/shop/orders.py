"""Carts, order lines, shipping, tax and order totals."""

from dataclasses import dataclass
from decimal import Decimal

from shop.money import sum_money, to_money

TAX_RATES = {"domestic": Decimal("0.10"), "eu": Decimal("0.20"), "intl": Decimal("0")}
SHIPPING_RATES = {"domestic": Decimal("5.00"), "eu": Decimal("12.00"), "intl": Decimal("25.00")}
FREE_SHIPPING_THRESHOLD = Decimal("50.00")  # domestic orders only
EXPRESS_SURCHARGE = Decimal("15.00")


@dataclass
class OrderLine:
    sku: str
    unit_price: Decimal
    quantity: int

    @property
    def total(self) -> Decimal:
        return to_money(self.unit_price * self.quantity)


class Cart:
    """A customer's cart: SKU -> quantity. Adding a SKU twice adds up the quantities."""

    def __init__(self, customer: str, quantities: dict | None = None):
        self.customer = customer
        self.quantities = quantities if quantities is not None else {}

    def add(self, sku: str, quantity: int = 1) -> None:
        if quantity < 1:
            raise ValueError("quantity must be at least 1")
        self.quantities[sku] = self.quantities.get(sku, 0) + quantity

    def remove(self, sku: str) -> None:
        self.quantities.pop(sku, None)

    def is_empty(self) -> bool:
        return not self.quantities


def cart_from_dict(data: dict) -> Cart:
    """Build a cart from submitted JSON: {"customer": ..., "lines": [{"sku": ..., "quantity": ...}]}."""
    cart = Cart(data["customer"])
    for line in data["lines"]:
        cart.add(line["sku"], int(line["quantity"]))
    return cart


def shipping_cost(subtotal, region: str, *, express: bool = False) -> Decimal:
    """Flat rate per region. Domestic orders at or above the threshold ship free."""
    if region not in SHIPPING_RATES:
        raise ValueError(f"unknown region: {region}")
    subtotal = to_money(subtotal)
    if region == "domestic" and subtotal >= FREE_SHIPPING_THRESHOLD:
        cost = Decimal("0.00")
    else:
        cost = SHIPPING_RATES[region]
    if express:
        cost += EXPRESS_SURCHARGE
    return to_money(cost)


def shipping_options(subtotal, region: str) -> dict[str, Decimal]:
    return {
        "standard": shipping_cost(subtotal, region, express=False),
        "express": shipping_cost(subtotal, region, express=True),
    }


def gift_wrap_fee(items: int) -> Decimal:
    """Flat fee, free from five items."""
    return Decimal("0.00") if items >= 5 else Decimal("2.50")


def tax_for(amount, region: str) -> Decimal:
    return to_money(to_money(amount) * TAX_RATES[region])


@dataclass
class OrderTotals:
    subtotal: Decimal
    discount: Decimal
    shipping: Decimal
    tax: Decimal

    @property
    def total(self) -> Decimal:
        return sum_money([self.subtotal - self.discount, self.shipping, self.tax])
