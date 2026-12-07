"""Time abstraction so production uses UTC wall clock and tests/demos can drive time deterministically."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol


UTC = timezone.utc


def parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_iso_datetime(dt: datetime) -> str:
    """Format a datetime as UTC ISO-8601 with trailing Z."""
    aware = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def format_display_time(dt: datetime, tz_offset_hours: int = 8) -> str:
    """Format a datetime for human-readable DingTalk notifications."""
    target_tz = timezone(timedelta(hours=tz_offset_hours))
    aware = dt.astimezone(target_tz) if dt.tzinfo is not None else dt.replace(tzinfo=UTC).astimezone(target_tz)
    return aware.strftime("%Y-%m-%d %H:%M:%S UTC%z")


class Clock(Protocol):
    def now(self) -> datetime:
        """Return current UTC datetime."""
        ...

    def monotonic(self) -> float:
        """Return monotonic seconds for rate limiting."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        import time

        return time.monotonic()


class FakeClock:
    """Controllable clock for deterministic tests and local demos."""

    def __init__(self, initial: datetime | str | None = None) -> None:
        if initial is None:
            self._now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
        elif isinstance(initial, str):
            self._now = parse_iso_datetime(initial)
        else:
            self._now = initial.astimezone(UTC) if initial.tzinfo else initial.replace(tzinfo=UTC)
        self._monotonic = 0.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def set(self, dt: datetime | str) -> datetime:
        new_dt = parse_iso_datetime(dt) if isinstance(dt, str) else dt.astimezone(UTC)
        delta = (new_dt - self._now).total_seconds()
        self._now = new_dt
        if delta > 0:
            self._monotonic += delta
        return self._now

    def advance(
        self,
        *,
        seconds: float = 0,
        minutes: float = 0,
        hours: float = 0,
        days: float = 0,
    ) -> datetime:
        delta = timedelta(seconds=seconds, minutes=minutes, hours=hours, days=days)
        total = delta.total_seconds()
        self._now = self._now + delta
        if total > 0:
            self._monotonic += total
        return self._now
