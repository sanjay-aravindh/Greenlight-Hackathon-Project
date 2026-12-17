"""Split a list of items into numbered pages."""

import math
from dataclasses import dataclass


@dataclass
class Page:
    items: list
    page: int
    page_size: int
    total_items: int

    @property
    def total_pages(self) -> int:
        return max(1, math.ceil(self.total_items / self.page_size))

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages


def paginate(items, page: int = 1, page_size: int = 10) -> Page:
    """Return page number `page` of `items`. Pages are numbered from 1."""
    if page < 1:
        raise ValueError("page must be at least 1")
    if page_size < 1:
        raise ValueError("page_size must be at least 1")
    items = list(items)
    start = (page - 1) * page_size + 1
    return Page(
        items=items[start:start + page_size],
        page=page,
        page_size=page_size,
        total_items=len(items),
    )
