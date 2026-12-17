"""Date and time helpers. Datetimes are always timezone-aware (UTC)."""

from datetime import date, datetime, timedelta, timezone

from dateutil.relativedelta import relativedelta


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_timestamp(text: str) -> datetime:
    """Parse an ISO 8601 timestamp. A timestamp without an offset is taken as UTC."""
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def is_expired(expires_at: datetime, now: datetime | None = None) -> bool:
    """True once `now` (default: the current time) has reached `expires_at`."""
    if now is None:
        now = datetime.now()
    return now >= expires_at


def days_in_range(start: date, end: date) -> list[date]:
    """Every date from `start` to `end`, both ends included."""
    if end < start:
        return []
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def business_days(start: date, end: date) -> int:
    """Count Monday-to-Friday dates from `start` to `end`, both ends included."""
    return sum(1 for day in days_in_range(start, end) if day.weekday() < 5)


def add_months(day: date, months: int) -> date:
    """Add calendar months, clamping to the month's last day (Jan 31 + 1 month = Feb 28/29)."""
    return day + relativedelta(months=months)
