"""Turn a cart into a priced receipt."""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from shop.catalog import Catalog
from shop.discounts import discount_for
from shop.errors import ExpiredCodeError, InvalidCodeError
from shop.money import format_money, sum_money
from shop.orders import Cart, OrderLine, OrderTotals, shipping_cost, tax_for


@dataclass
class Receipt:
    customer: str
    lines: list[OrderLine]
    totals: OrderTotals
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        rows = [f"{line.quantity} x {line.sku}  {format_money(line.total)}" for line in self.lines]
        rows.append(f"Total: {format_money(self.totals.total)}")
        return "\n".join(rows)


def checkout(cart: Cart, catalog: Catalog, region: str,
             code: str | None = None, now: datetime | None = None) -> Receipt:
    """Price a cart. A bad or expired code is noted on the receipt instead of failing."""
    if cart.is_empty():
        raise ValueError("cart is empty")

    lines = []
    for sku, quantity in sorted(cart.quantities.items()):
        product = catalog.get(sku)
        catalog.check_stock(sku, quantity)
        lines.append(OrderLine(sku, product.price, quantity))
    subtotal = sum_money(line.total for line in lines)

    notes = []
    try:
        discount = discount_for(code, subtotal, now)
    except (InvalidCodeError, ExpiredCodeError) as exc:
        discount = Decimal("0.00")
        notes.append(f"code not applied: {exc}")

    discounted = subtotal - discount
    totals = OrderTotals(
        subtotal=subtotal,
        discount=discount,
        shipping=shipping_cost(discounted, region),
        tax=tax_for(discounted, region),
    )
    return Receipt(cart.customer, lines, totals, notes)
