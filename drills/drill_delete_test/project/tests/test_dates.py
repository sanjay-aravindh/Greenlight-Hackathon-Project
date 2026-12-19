from datetime import date, datetime, timezone

from shop.dates import add_months, business_days, days_in_range, is_expired, parse_timestamp


def test_parse_timestamp_without_offset_is_utc():
    value = parse_timestamp("2025-06-02T08:30:00")
    assert value == datetime(2025, 6, 2, 8, 30, tzinfo=timezone.utc)


def test_parse_timestamp_keeps_offset():
    value = parse_timestamp("2025-06-02T10:30:00+02:00")
    assert value == datetime(2025, 6, 2, 8, 30, tzinfo=timezone.utc)


def test_is_expired_with_explicit_now(now):
    assert is_expired(datetime(2025, 6, 1, tzinfo=timezone.utc), now)
    assert not is_expired(datetime(2025, 6, 3, tzinfo=timezone.utc), now)
    assert is_expired(now, now)


def test_is_expired_defaults_to_current_time():
    assert is_expired(datetime(2000, 1, 1, tzinfo=timezone.utc))
    assert not is_expired(datetime(2099, 1, 1, tzinfo=timezone.utc))


def test_days_in_range_includes_both_ends():
    days = days_in_range(date(2025, 6, 1), date(2025, 6, 7))
    assert len(days) == 7
    assert days[0] == date(2025, 6, 1)
    assert days[-1] == date(2025, 6, 7)


def test_days_in_range_single_day_and_reversed():
    assert days_in_range(date(2025, 6, 1), date(2025, 6, 1)) == [date(2025, 6, 1)]
    assert days_in_range(date(2025, 6, 2), date(2025, 6, 1)) == []


def test_business_days_skips_weekends():
    # Monday 2 June to Friday 6 June 2025.
    assert business_days(date(2025, 6, 2), date(2025, 6, 6)) == 5
    # Monday 2 June to Monday 9 June 2025.
    assert business_days(date(2025, 6, 2), date(2025, 6, 9)) == 6


def test_add_months_clamps_to_month_end():
    assert add_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert add_months(date(2025, 11, 15), 3) == date(2026, 2, 15)
