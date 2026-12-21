from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

IST = ZoneInfo("Asia/Kolkata")


def ist_now() -> datetime:
    """Return the current timezone-aware datetime in Asia/Kolkata (IST)."""
    return timezone.now().astimezone(IST)


def ist_today() -> date:
    """Return today's academic calendar date in IST (YYYY-MM-DD)."""
    return ist_now().date()


def ist_current_minute() -> int:
    """Return minutes elapsed since IST midnight (0..1439)."""
    now = ist_now()
    return now.hour * 60 + now.minute


def time_to_minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def minutes_to_time(minutes: int) -> time:
    if not (0 <= minutes <= 1440):
        raise ValueError(f"Minutes must be in 0..1440, got {minutes}")
    if minutes == 1440:
        return time(23, 59)
    return time(hour=minutes // 60, minute=minutes % 60)


def format_minutes(minutes: int) -> str:
    """Format minute-of-day as HH:MM IST string."""
    if minutes == 1440:
        return "24:00"
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def week_start_monday(d: date) -> date:
    """Return the ISO Monday date for the week containing `d`."""
    return d - timedelta(days=d.weekday())
