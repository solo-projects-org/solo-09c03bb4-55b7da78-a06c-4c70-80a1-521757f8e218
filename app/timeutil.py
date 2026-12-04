"""UTC clock-time helpers.

All registration times are recurring UTC times-of-day ("次日最迟入仓时刻"
for fields and "截止时刻" for metrics).  They are stored as integer seconds
after UTC midnight so ordering and deadline checks are exact and tz-free.
Absolute instants for a concrete business date are rendered as RFC3339 UTC.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

SECONDS_PER_DAY = 24 * 3600


def parse_clock(value: str | int) -> int:
    """Parse ``HH:MM`` or ``HH:MM:SS`` (optionally with a trailing ``Z``)."""
    if isinstance(value, int):
        if not 0 <= value < SECONDS_PER_DAY:
            raise ValueError("clock seconds must be within [0, 86399]")
        return value
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1]
    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"invalid UTC clock {value!r}; expected HH:MM or HH:MM:SS")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
    except ValueError as exc:
        raise ValueError(f"invalid UTC clock {value!r}") from exc
    if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60):
        raise ValueError(f"UTC clock out of range: {value!r}")
    return hour * 3600 + minute * 60 + second


def format_clock(seconds: int) -> str:
    seconds = int(seconds)
    hour, remainder = divmod(seconds, 3600)
    minute, second = divmod(remainder, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def next_day_instant(biz_date: date, clock_seconds: int) -> datetime:
    """Instant on the day after ``biz_date`` at the given UTC clock."""
    return datetime.combine(biz_date + timedelta(days=1), time(0, 0, 0), tzinfo=timezone.utc) + timedelta(
        seconds=clock_seconds
    )


def iso_utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_utc() -> date:
    return datetime.now(timezone.utc).date()
