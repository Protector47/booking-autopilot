"""A small, dependency free iCalendar (RFC 5545) reader and writer.

Reading covers what busy time extraction needs: VEVENT blocks, line
unfolding, DTSTART/DTEND/DURATION in UTC, floating, TZID, or all day form,
TRANSP and STATUS (transparent and cancelled events are not busy), and a
practical RRULE subset (DAILY and WEEKLY with INTERVAL, COUNT, UNTIL, BYDAY)
plus EXDATE. Unsupported recurrence rules expand to the first occurrence only
and are reported, so nothing fails silently.

Writing produces a single event invite that customers can add to their own
calendar from a confirmation email.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .timeutil import UTC, Interval, TimeError, get_zone, to_iso

log = logging.getLogger(__name__)

_DUR = re.compile(
    r"^(?P<sign>[+-])?P(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)
_BYDAY = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
MAX_OCCURRENCES = 1000


class ICSError(ValueError):
    """Raised for calendar data that cannot be read."""


@dataclass
class Prop:
    name: str
    params: dict[str, str]
    value: str


@dataclass
class Event:
    uid: str
    start: datetime
    end: datetime
    summary: str = ""
    transparent: bool = False
    cancelled: bool = False
    all_day: bool = False
    rrule: dict[str, str] = field(default_factory=dict)
    exdates: set[datetime] = field(default_factory=set)


def unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def parse_prop(line: str) -> Prop:
    head, sep, value = line.partition(":")
    if not sep:
        raise ICSError(f"malformed line: {line[:60]}")
    parts = head.split(";")
    params: dict[str, str] = {}
    for item in parts[1:]:
        key, _, val = item.partition("=")
        params[key.upper()] = val.strip('"')
    return Prop(parts[0].upper(), params, value)


def parse_ics_datetime(prop: Prop, default_zone: ZoneInfo) -> tuple[datetime, bool]:
    """Return (UTC datetime, is_all_day)."""
    value = prop.value.strip()
    if prop.params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        day = datetime.strptime(value[:8], "%Y%m%d")
        return day.replace(tzinfo=default_zone).astimezone(UTC), True
    try:
        if value.endswith("Z"):
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC), False
        naive = datetime.strptime(value, "%Y%m%dT%H%M%S")
    except ValueError as exc:
        raise ICSError(f"bad date value '{value}'") from exc
    zone = default_zone
    if "TZID" in prop.params:
        try:
            zone = get_zone(prop.params["TZID"])
        except TimeError:
            log.warning("unknown TZID %s, using %s", prop.params["TZID"], default_zone)
    return naive.replace(tzinfo=zone).astimezone(UTC), False


def parse_ics_duration(value: str) -> timedelta:
    match = _DUR.match(value.strip())
    if not match:
        raise ICSError(f"bad DURATION '{value}'")
    parts = {k: int(v) for k, v in match.groupdict().items() if v and k != "sign"}
    delta = timedelta(
        weeks=parts.get("weeks", 0),
        days=parts.get("days", 0),
        hours=parts.get("hours", 0),
        minutes=parts.get("minutes", 0),
        seconds=parts.get("seconds", 0),
    )
    return -delta if match.group("sign") == "-" else delta


def parse_events(text: str, default_zone: ZoneInfo = UTC) -> list[Event]:
    events: list[Event] = []
    current: list[Prop] | None = None
    depth = 0
    for line in unfold(text):
        upper = line.upper()
        if upper == "BEGIN:VEVENT":
            current, depth = [], 0
            continue
        if current is None:
            continue
        if upper.startswith("BEGIN:"):
            depth += 1
            continue
        if upper.startswith("END:") and depth:
            depth -= 1
            continue
        if upper == "END:VEVENT":
            events.append(_build_event(current, default_zone, len(events)))
            current = None
            continue
        if not depth:
            current.append(parse_prop(line))
    return events


def _build_event(props: list[Prop], zone: ZoneInfo, index: int) -> Event:
    by_name: dict[str, Prop] = {}
    exdates: set[datetime] = set()
    for prop in props:
        if prop.name == "EXDATE":
            for part in prop.value.split(","):
                exdates.add(parse_ics_datetime(Prop("EXDATE", prop.params, part), zone)[0])
        else:
            by_name.setdefault(prop.name, prop)
    if "DTSTART" not in by_name:
        raise ICSError(f"event {index} has no DTSTART")
    start, all_day = parse_ics_datetime(by_name["DTSTART"], zone)
    if "DTEND" in by_name:
        end, _ = parse_ics_datetime(by_name["DTEND"], zone)
    elif "DURATION" in by_name:
        end = start + parse_ics_duration(by_name["DURATION"].value)
    else:
        end = start + (timedelta(days=1) if all_day else timedelta(0))
    rrule: dict[str, str] = {}
    if "RRULE" in by_name:
        for part in by_name["RRULE"].value.split(";"):
            key, _, val = part.partition("=")
            if key:
                rrule[key.upper()] = val.upper()
    return Event(
        uid=by_name["UID"].value if "UID" in by_name else f"event-{index}",
        start=start,
        end=end,
        summary=by_name["SUMMARY"].value if "SUMMARY" in by_name else "",
        transparent=by_name.get("TRANSP", Prop("", {}, "")).value.upper() == "TRANSPARENT",
        cancelled=by_name.get("STATUS", Prop("", {}, "")).value.upper() == "CANCELLED",
        all_day=all_day,
        rrule=rrule,
        exdates=exdates,
    )


def _occurrence_starts(
    event: Event, zone: ZoneInfo, until: datetime, since: datetime | None = None
) -> list[datetime]:
    rule = event.rrule
    if not rule:
        return [event.start]
    freq = rule.get("FREQ")
    if freq not in ("DAILY", "WEEKLY") or set(rule) - {
        "FREQ",
        "INTERVAL",
        "COUNT",
        "UNTIL",
        "BYDAY",
        "WKST",
    }:
        log.warning("unsupported RRULE %s on %s, using first occurrence only", rule, event.uid)
        return [event.start]
    interval = max(1, int(rule.get("INTERVAL", "1")))
    count = int(rule["COUNT"]) if "COUNT" in rule else None
    rule_until = None
    if "UNTIL" in rule:
        rule_until, _ = parse_ics_datetime(Prop("UNTIL", {}, rule["UNTIL"]), zone)
    limit = min(until, rule_until) if rule_until else until
    local_start = event.start.astimezone(zone)
    wall = local_start.timetz().replace(tzinfo=None)
    first_day = local_start.date()
    bydays = (
        sorted(_BYDAY[d[-2:]] for d in rule["BYDAY"].split(",") if d[-2:] in _BYDAY)
        if "BYDAY" in rule
        else [first_day.weekday()]
    )
    starts: list[datetime] = []
    step_days = interval if freq == "DAILY" else 7 * interval
    period_start = first_day if freq == "DAILY" else first_day - timedelta(first_day.weekday())
    if count is None and since is not None:
        # Skip whole periods that end before the window so old open ended
        # series do not exhaust the occurrence budget.
        span = (event.end - event.start).days + 1
        horizon = since.astimezone(zone).date() - timedelta(days=step_days + span)
        if horizon > period_start:
            skips = (horizon - period_start).days // step_days
            period_start += timedelta(days=skips * step_days)
    while len(starts) < MAX_OCCURRENCES:
        if freq == "DAILY":
            days: list[date] = [period_start]
        else:
            days = [period_start + timedelta(days=wd) for wd in bydays]
        for day in days:
            if day < first_day:
                continue
            occurrence = datetime.combine(day, wall, tzinfo=zone).astimezone(UTC)
            if occurrence > limit:
                return starts
            starts.append(occurrence)
            if count is not None and len(starts) >= count:
                return starts
        period_start += timedelta(days=step_days)
    return starts


def busy_intervals(text: str, window: Interval, default_zone: ZoneInfo = UTC) -> list[Interval]:
    """Expand events into busy intervals that overlap ``window``."""
    busy: list[Interval] = []
    for event in parse_events(text, default_zone):
        if event.transparent or event.cancelled or event.end <= event.start:
            continue
        length = event.end - event.start
        for start in _occurrence_starts(event, default_zone, window.end, window.start):
            if start in event.exdates:
                continue
            item = Interval(start, start + length)
            if item.overlaps(window):
                busy.append(item)
    return busy


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    out, current = [], line
    while len(current.encode("utf-8")) > 75:
        cut = 75
        while len(current[:cut].encode("utf-8")) > 75:
            cut -= 1
        out.append(current[:cut])
        current = " " + current[cut:]
    out.append(current)
    return "\r\n".join(out)


def build_invite(
    *,
    uid: str,
    start: datetime,
    end: datetime,
    summary: str,
    location: str = "",
    description: str = "",
    organizer_email: str = "",
    stamp: datetime | None = None,
    method: str = "PUBLISH",
    sequence: int = 0,
    cancelled: bool = False,
) -> str:
    def fmt(dt: datetime) -> str:
        return to_iso(dt).replace("-", "").replace(":", "")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Protector47//booking-autopilot//EN",
        f"METHOD:{'CANCEL' if cancelled else method}",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{fmt(stamp or start)}",
        f"DTSTART:{fmt(start)}",
        f"DTEND:{fmt(end)}",
        f"SUMMARY:{_escape(summary)}",
    ]
    if location:
        lines.append(f"LOCATION:{_escape(location)}")
    if description:
        lines.append(f"DESCRIPTION:{_escape(description)}")
    if organizer_email:
        lines.append(f"ORGANIZER:mailto:{organizer_email}")
    lines.append(f"STATUS:{'CANCELLED' if cancelled else 'CONFIRMED'}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"
