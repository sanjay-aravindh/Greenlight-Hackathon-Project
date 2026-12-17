from decimal import Decimal

import pytest

from shop.errors import OutOfStockError, UnknownProductError


def test_catalog_loads_all_products(catalog):
    assert len(catalog) == 10
    mug = catalog.get("MUG-01")
    assert mug.name == "Coffee Mug"
    assert mug.price == Decimal("12.50")
    assert mug.stock == 3


def test_unknown_sku(catalog):
    with pytest.raises(UnknownProductError):
        catalog.get("NOPE-99")


def test_check_stock(catalog):
    catalog.check_stock("MUG-01", 3)
    with pytest.raises(OutOfStockError):
        catalog.check_stock("MUG-01", 4)
    with pytest.raises(OutOfStockError):
        catalog.check_stock("TEE-02", 1)


def test_search_is_case_insensitive(catalog):
    names = [p.name for p in catalog.search("MUG").items]
    assert names == ["Coffee Mug", "Travel Mug"]


def test_search_by_category(catalog):
    names = [p.name for p in catalog.search(category="books").items]
    assert names == ["Python Basics", "Testing in Practice"]


def test_search_pages_are_sorted_by_name(catalog):
    first = catalog.search(page=1, page_size=4)
    second = catalog.search(page=2, page_size=4)
    assert [p.name for p in first.items] == [
        "Baseball Cap", "Canvas Tote Bag", "Coffee Mug", "Dot Grid Notebook",
    ]
    assert [p.name for p in second.items] == [
        "Gel Pen", "Logo T-Shirt", "Python Basics", "Striped T-Shirt",
    ]
    assert second.total_pages == 3
