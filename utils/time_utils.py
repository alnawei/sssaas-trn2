from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def utc_now() -> datetime:
    """Return current UTC time as a naive datetime (matching MySQL DATETIME UTC storage)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def shanghai_now() -> datetime:
    """Return current Asia/Shanghai timezone-aware datetime."""
    return datetime.now(SHANGHAI_TZ)


def shanghai_day_utc_bounds(target_date: date | None = None) -> tuple[datetime, datetime]:
    """Return (start_utc_naive, end_utc_naive) corresponding to a full Asia/Shanghai calendar day."""
    day = target_date or shanghai_now().date()
    start_local = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=SHANGHAI_TZ)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc
