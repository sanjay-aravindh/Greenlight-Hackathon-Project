"""Product catalog loaded from a JSON file."""

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from shop.errors import OutOfStockError, UnknownProductError
from shop.money import to_money
from shop.pagination import Page, paginate

DEFAULT_CATALOG = Path(__file__).parent / "data" / "products.json"


@dataclass
class Product:
    sku: str
    name: str
    price: Decimal
    stock: int
    category: str


class Catalog:
    def __init__(self, products: list[Product]):
        self._by_sku = {product.sku: product for product in products}

    def __len__(self) -> int:
        return len(self._by_sku)

    def get(self, sku: str) -> Product:
        try:
            return self._by_sku[sku]
        except KeyError:
            raise UnknownProductError(f"unknown SKU: {sku}") from None

    def check_stock(self, sku: str, quantity: int) -> None:
        """Raise OutOfStockError if fewer than `quantity` units are available."""
        product = self.get(sku)
        if product.stock < quantity:
            raise OutOfStockError(f"{sku}: wanted {quantity}, only {product.stock} left")

    def search(self, query: str = "", category: str | None = None,
               page: int = 1, page_size: int = 5) -> Page:
        """Case-insensitive name search, sorted by name, one page at a time."""
        query = query.lower()
        matches = [
            product for product in self._by_sku.values()
            if query in product.name.lower()
            and (category is None or product.category == category)
        ]
        matches.sort(key=lambda product: product.name)
        return paginate(matches, page, page_size)


def load_catalog(path: Path = DEFAULT_CATALOG) -> Catalog:
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    products = [
        Product(
            sku=item["sku"],
            name=item["name"],
            price=to_money(item["price"]),
            stock=item["stock"],
            category=item["category"],
        )
        for item in raw["products"]
    ]
    return Catalog(products)
