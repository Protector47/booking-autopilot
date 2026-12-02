from datetime import datetime, timedelta, timezone

import pytest

from booking_autopilot.ics import (
    ICSError,
    build_invite,
    busy_intervals,
    parse_events,
    parse_ics_duration,
    unfold,
)
from booking_autopilot.timeutil import Interval, get_zone

from .conftest import EXAMPLES

UTC = timezone.utc
LONDON = get_zone("Europe/London")
WEEK = Interval(datetime(2026, 12, 7, tzinfo=UTC), datetime(2026, 12, 14, tzinfo=UTC))


def wrap(*events: str) -> str:
    body = "\n".join(f"BEGIN:VEVENT\n{e.strip()}\nEND:VEVENT" for e in events)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\n{body}\nEND:VCALENDAR\n"


def test_example_calendar_expands():
    text = (EXAMPLES / "busy.ics").read_text(encoding="utf-8")
    busy = busy_intervals(text, WEEK, LONDON)
    starts = sorted(i.start for i in busy)
    # Huddles Mon 7, Wed 9; supplier Tue 8; training day Fri 11. Transparent event ignored.
    assert datetime(2026, 12, 7, 9, tzinfo=UTC) in starts
    assert datetime(2026, 12, 9, 9, tzinfo=UTC) in starts
    assert datetime(2026, 12, 8, 14, tzinfo=UTC) in starts
    assert datetime(2026, 12, 11, 0, tzinfo=UTC) in starts
    assert all(i.start != datetime(2026, 12, 9, 10, tzinfo=UTC) for i in busy)
    assert len(busy) == 4


def test_unfold_and_params():
    lines = unfold('SUMMARY:Long\r\n  line\r\nDTSTART;TZID="Europe/London":20260101T090000\r\n')
    assert lines[0] == "SUMMARY:Long line"
    event = parse_events(wrap("UID:x\n" + lines[1] + "\nDTEND;TZID=Europe/London:20260101T100000"))[
        0
    ]
    assert event.start == datetime(2026, 1, 1, 9, tzinfo=UTC)


def test_tzid_summer_offset():
    events = parse_events(
        wrap("UID:a\nDTSTART;TZID=Europe/London:20260701T090000\nDURATION:PT45M"), LONDON
    )
    assert events[0].start == datetime(2026, 7, 1, 8, tzinfo=UTC)
    assert events[0].end - events[0].start == timedelta(minutes=45)


def test_duration_parsing():
    assert parse_ics_duration("P1DT2H") == timedelta(days=1, hours=2)
    assert parse_ics_duration("PT90M") == timedelta(minutes=90)
    assert parse_ics_duration("P1W") == timedelta(weeks=1)
    assert parse_ics_duration("-PT15M") == timedelta(minutes=-15)
    with pytest.raises(ICSError):
        parse_ics_duration("ten minutes")


def test_cancelled_and_transparent_are_free():
    text = wrap(
        "UID:a\nDTSTART:20261207T100000Z\nDTEND:20261207T110000Z\nSTATUS:CANCELLED",
        "UID:b\nDTSTART:20261207T120000Z\nDTEND:20261207T130000Z\nTRANSP:TRANSPARENT",
    )
    assert busy_intervals(text, WEEK) == []


def test_daily_rrule_with_count_and_exdate():
    text = wrap(
        "UID:a\nDTSTART:20261207T120000Z\nDTEND:20261207T123000Z\n"
        "RRULE:FREQ=DAILY;COUNT=5\nEXDATE:20261209T120000Z"
    )
    starts = [i.start.day for i in busy_intervals(text, WEEK)]
    assert starts == [7, 8, 10, 11]


def test_weekly_interval_until():
    text = wrap(
        "UID:a\nDTSTART:20261201T150000Z\nDTEND:20261201T160000Z\n"
        "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=TU,TH;UNTIL=20261231T235959Z"
    )
    window = Interval(datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC))
    days = [i.start.day for i in busy_intervals(text, window)]
    assert days == [1, 3, 15, 17, 29, 31]


def test_old_open_ended_series_still_reaches_window():
    text = wrap("UID:a\nDTSTART:20100104T090000Z\nDTEND:20100104T100000Z\nRRULE:FREQ=DAILY")
    busy = busy_intervals(text, WEEK)
    assert len(busy) == 7
    assert busy[0].start == datetime(2026, 12, 7, 9, tzinfo=UTC)


def test_unsupported_rrule_uses_first_occurrence(caplog):
    text = wrap("UID:a\nDTSTART:20261207T090000Z\nDTEND:20261207T100000Z\nRRULE:FREQ=MONTHLY")
    assert len(busy_intervals(text, WEEK)) == 1
    assert "unsupported RRULE" in caplog.text


def test_all_day_floating_uses_business_zone():
    event = parse_events(wrap("UID:a\nDTSTART;VALUE=DATE:20260701"), LONDON)[0]
    assert event.all_day
    assert event.start == datetime(2026, 6, 30, 23, tzinfo=UTC)
    assert event.end - event.start == timedelta(days=1)


def test_missing_dtstart_and_bad_line():
    with pytest.raises(ICSError, match="DTSTART"):
        parse_events(wrap("UID:a\nSUMMARY:x"))
    with pytest.raises(ICSError, match="malformed"):
        parse_events(wrap("UID:a\nnonsense"))


def test_nested_alarm_ignored():
    text = wrap(
        "UID:a\nDTSTART:20261207T090000Z\nDTEND:20261207T100000Z\n"
        "BEGIN:VALARM\nTRIGGER:-PT15M\nACTION:DISPLAY\nEND:VALARM"
    )
    assert len(busy_intervals(text, WEEK)) == 1


def test_build_invite_round_trips():
    start = datetime(2026, 12, 8, 10, tzinfo=UTC)
    text = build_invite(
        uid="BK-1@x",
        start=start,
        end=start + timedelta(hours=1),
        summary="Initial assessment, with a comma; and semicolon",
        location="12 High Street",
        description="Reference BK-1 " + "x" * 120,
        organizer_email="hello@example.com",
        stamp=start,
    )
    assert "\r\n" in text
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    assert "SUMMARY:Initial assessment\\, with a comma\\; and semicolon" in unfold(text)
    event = parse_events(text)[0]
    assert event.start == start and event.uid == "BK-1@x"
    cancelled = build_invite(
        uid="u", start=start, end=start + timedelta(hours=1), summary="s", cancelled=True
    )
    assert "METHOD:CANCEL" in cancelled and "STATUS:CANCELLED" in cancelled
