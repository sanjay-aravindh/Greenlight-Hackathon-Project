from datetime import datetime, timezone

import pytest

from shop.catalog import load_catalog


@pytest.fixture
def catalog():
    return load_catalog()


@pytest.fixture
def now():
    # A fixed Monday so date-dependent tests are repeatable.
    return datetime(2025, 6, 2, 12, 0, tzinfo=timezone.utc)
