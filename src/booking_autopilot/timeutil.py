"""Time helpers.

Everything stored on disk is an ISO 8601 string in UTC. Business rules
(opening hours, closures) are written in the business time zone and converted
at the edges, so daylight saving transitions are handled by zoneinfo rather
than by arithmetic on offsets.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
_HHMM = re.compile(r"^([01]?\d|2[0-4]):([0-5]\d)$")
_DURATION = re.compile(r"^\s*(\d+)\s*([mhd])\s*$", re.IGNORECASE)


class TimeError(ValueError):
    """Raised for malformed time values in config or input."""


def get_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise TimeError(f"unknown time zone '{name}'") from exc


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def parse_dt(value: str | datetime, default_tz: ZoneInfo | timezone = UTC) -> datetime:
    """Parse an ISO datetime. Naive values are read in ``default_tz``. Returns UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise TimeError(f"not an ISO datetime: '{value}'") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(UTC)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_hhmm(value: str) -> time:
    match = _HHMM.match(str(value).strip())
    if not match:
        raise TimeError(f"expected HH:MM, got '{value}'")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour == 24:
        if minute:
            raise TimeError(f"invalid time '{value}'")
        return time(23, 59, 59)
    return time(hour, minute)


def parse_duration(value: str | int) -> timedelta:
    """Accept minutes as an int, or strings like '24h', '90m', '2d'."""
    if isinstance(value, int):
        return timedelta(minutes=value)
    match = _DURATION.match(str(value))
    if not match:
        raise TimeError(f"expected a duration like 24h, 90m or 2d, got '{value}'")
    amount, unit = int(match.group(1)), match.group(2).lower()
    return {"m": timedelta(minutes=amount), "h": timedelta(hours=amount)}.get(
        unit, timedelta(days=amount)
    )


def format_duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes % (60 * 24) == 0:
        return f"{minutes // (60 * 24)}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def local_datetime(day: date, at: time, zone: ZoneInfo) -> datetime | None:
    """Build an aware local datetime, or None if the wall time does not exist (DST gap)."""
    candidate = datetime.combine(day, at, tzinfo=zone)
    round_trip = candidate.astimezone(UTC).astimezone(zone)
    if round_trip.replace(tzinfo=None) != candidate.replace(tzinfo=None):
        return None
    return candidate


@dataclass(frozen=True, order=True)
class Interval:
    """Half open interval [start, end) in UTC."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise TimeError(f"interval ends before it starts: {self.start} to {self.end}")

    def overlaps(self, other: Interval) -> bool:
        return self.start < other.end and other.start < self.end

    def expand(self, before: timedelta, after: timedelta) -> Interval:
        return Interval(self.start - before, self.end + after)

    def to_dict(self) -> dict:
        return {"start": to_iso(self.start), "end": to_iso(self.end)}


def merge_intervals(intervals: list[Interval]) -> list[Interval]:
    ordered = sorted(intervals)
    merged: list[Interval] = []
    for item in ordered:
        if merged and item.start <= merged[-1].end:
            last = merged[-1]
            if item.end > last.end:
                merged[-1] = Interval(last.start, item.end)
        else:
            merged.append(item)
    return merged


def humanize_local(dt: datetime, zone: ZoneInfo) -> tuple[str, str]:
    """Return ("Tuesday 8 December 2026", "10:30") in the business zone."""
    local = dt.astimezone(zone)
    return f"{local.strftime('%A')} {local.day} {local.strftime('%B %Y')}", local.strftime("%H:%M")
