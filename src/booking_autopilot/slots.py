"""Slot finding.

A slot is offered when all of these hold:

* the appointment fits inside an opening window for that day (date overrides
  first, then the service's own weekly hours if it has them, then the
  business hours), and the day is not a closure;
* it starts at least ``min_notice`` from now and no later than ``max_advance``;
* the appointment plus its buffers does not touch any busy interval;
* it does not overlap any active booking or hold for another service or start
  time (their buffers count too);
* for group services, fewer than ``capacity`` seats are taken at that start.

The model is one calendar and one resource. Run one config per staff member or
room if you need more.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .config import WEEKDAYS, Config, Service, Window
from .timeutil import UTC, Interval, local_datetime, parse_dt, to_iso

ACTIVE_STATUSES = ("hold", "confirmed")


@dataclass(frozen=True)
class Slot:
    service: str
    start: datetime
    end: datetime
    seats_left: int

    def to_dict(self, cfg: Config) -> dict:
        local = self.start.astimezone(cfg.business.zone)
        return {
            "service": self.service,
            "start": to_iso(self.start),
            "end": to_iso(self.end),
            "local": local.strftime("%a %Y-%m-%d %H:%M"),
            "timezone": cfg.business.timezone,
            "seats_left": self.seats_left,
        }


def windows_for(cfg: Config, service: Service, day: date) -> list[Window]:
    if day in cfg.availability.closures:
        return []
    if day in cfg.availability.overrides:
        return cfg.availability.overrides[day]
    week = service.hours or cfg.availability.hours
    return week[WEEKDAYS[day.weekday()]]


def is_active(booking: dict, now: datetime) -> bool:
    if booking.get("status") not in ACTIVE_STATUSES:
        return False
    if booking["status"] == "hold" and booking.get("hold_expires"):
        return parse_dt(booking["hold_expires"]) > now
    return True


def booking_interval(cfg: Config, booking: dict, *, expanded: bool) -> Interval:
    core = Interval(parse_dt(booking["start"]), parse_dt(booking["end"]))
    if not expanded:
        return core
    service = cfg.services.get(booking["service"])
    if service is None:
        return core
    return core.expand(service.buffer_before, service.buffer_after)


def conflict_reason(
    cfg: Config,
    service: Service,
    start: datetime,
    busy: list[Interval],
    bookings: dict[str, dict],
    now: datetime,
    *,
    ignore: str = "",
    check_notice: bool = True,
) -> tuple[str | None, int]:
    """Return (reason or None, seats_left) for a candidate start in UTC."""
    end = start + service.duration
    core = Interval(start, end)
    expanded = core.expand(service.buffer_before, service.buffer_after)
    if check_notice:
        if start < now + cfg.availability.min_notice:
            return "inside the minimum notice period", 0
        if start > now + cfg.availability.max_advance:
            return "beyond the booking horizon", 0
    for item in busy:
        if expanded.overlaps(item):
            return "calendar is busy", 0
    taken = 0
    for booking_id, booking in bookings.items():
        if booking_id == ignore or not is_active(booking, now):
            continue
        other = booking_interval(cfg, booking, expanded=False)
        if booking["service"] == service.id and other.start == start:
            taken += int(booking.get("seats", 1))
            continue
        other_expanded = booking_interval(cfg, booking, expanded=True)
        if expanded.overlaps(other) or core.overlaps(other_expanded):
            return f"overlaps {booking_id}", 0
    seats_left = service.capacity - taken
    if seats_left <= 0:
        return "fully booked", 0
    return None, seats_left


def within_hours(cfg: Config, service: Service, start: datetime) -> bool:
    zone = cfg.business.zone
    local_start = start.astimezone(zone)
    for window_start, window_end in windows_for(cfg, service, local_start.date()):
        opens = local_datetime(local_start.date(), window_start, zone)
        closes = local_datetime(local_start.date(), window_end, zone)
        if opens is None or closes is None:
            continue
        if opens <= local_start and start + service.duration <= closes:
            return True
    return False


def find_slots(
    cfg: Config,
    service: Service,
    *,
    start_day: date,
    days: int,
    busy: list[Interval],
    bookings: dict[str, dict],
    now: datetime,
    limit: int = 0,
) -> list[Slot]:
    zone = cfg.business.zone
    step = service.slot_step or cfg.availability.slot_step
    found: list[Slot] = []
    for offset in range(max(0, days)):
        day = start_day + timedelta(days=offset)
        for window_start, window_end in windows_for(cfg, service, day):
            cursor = datetime.combine(day, window_start)
            last = datetime.combine(day, window_end)
            while cursor + service.duration <= last:
                local = local_datetime(day, cursor.time(), zone)
                cursor += step
                if local is None:
                    continue
                start = local.astimezone(UTC)
                closes = local_datetime(day, window_end, zone)
                if closes is not None and start + service.duration > closes:
                    continue
                reason, seats = conflict_reason(cfg, service, start, busy, bookings, now)
                if reason is None:
                    found.append(Slot(service.id, start, start + service.duration, seats))
                    if limit and len(found) >= limit:
                        return found
    return found


def validate_start(
    cfg: Config,
    service: Service,
    start: datetime,
    busy: list[Interval],
    bookings: dict[str, dict],
    now: datetime,
    *,
    ignore: str = "",
    force: bool = False,
) -> int:
    """Raise SlotUnavailable unless ``start`` can be booked. Returns seats left.

    ``force`` skips opening hours and notice checks (an operator squeezing a
    client in) but never skips busy time or overlapping bookings.
    """
    if not force and not within_hours(cfg, service, start):
        raise SlotUnavailable("outside opening hours")
    reason, seats = conflict_reason(
        cfg, service, start, busy, bookings, now, ignore=ignore, check_notice=not force
    )
    if reason:
        raise SlotUnavailable(reason)
    return seats


class SlotUnavailable(ValueError):
    """Raised when a requested start time cannot be booked."""
