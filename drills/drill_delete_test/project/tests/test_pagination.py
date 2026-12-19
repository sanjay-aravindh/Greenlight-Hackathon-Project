import pytest

from shop.pagination import paginate


def test_first_page():
    page = paginate(range(1, 24), page=1, page_size=10)
    assert page.items == list(range(1, 11))
    assert page.total_pages == 3
    assert page.has_next


def test_last_page_is_partial():
    page = paginate(range(1, 24), page=3, page_size=10)
    assert page.items == [21, 22, 23]
    assert not page.has_next


def test_page_past_the_end_is_empty():
    page = paginate(range(5), page=4, page_size=2)
    assert page.items == []
    assert page.total_pages == 3


def test_empty_list_has_one_empty_page():
    page = paginate([], page=1, page_size=10)
    assert page.items == []
    assert page.total_pages == 1


@pytest.mark.parametrize("page, page_size", [(0, 10), (1, 0)])
def test_invalid_arguments(page, page_size):
    with pytest.raises(ValueError):
        paginate([1, 2, 3], page=page, page_size=page_size)
