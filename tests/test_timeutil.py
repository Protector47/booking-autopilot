from datetime import date, datetime, time, timedelta, timezone

import pytest

from booking_autopilot.timeutil import (
    Interval,
    TimeError,
    format_duration,
    get_zone,
    humanize_local,
    local_datetime,
    merge_intervals,
    parse_dt,
    parse_duration,
    parse_hhmm,
    to_iso,
)

UTC = timezone.utc


def test_parse_dt_handles_z_offsets_and_naive():
    london = get_zone("Europe/London")
    assert parse_dt("2026-12-07T08:00:00Z") == datetime(2026, 12, 7, 8, tzinfo=UTC)
    assert parse_dt("2026-07-07T09:00", london) == datetime(2026, 7, 7, 8, tzinfo=UTC)
    assert parse_dt("2026-07-07T09:00+05:00") == datetime(2026, 7, 7, 4, tzinfo=UTC)


def test_parse_dt_rejects_garbage():
    with pytest.raises(TimeError):
        parse_dt("next tuesday")


def test_to_iso_is_utc_with_z():
    assert to_iso(datetime(2026, 12, 7, 13, 30, 12, 999, tzinfo=UTC)) == "2026-12-07T13:30:12Z"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("24h", timedelta(hours=24)),
        ("90m", timedelta(minutes=90)),
        ("2d", timedelta(days=2)),
        (45, timedelta(minutes=45)),
    ],
)
def test_parse_duration(raw, expected):
    assert parse_duration(raw) == expected


def test_parse_duration_rejects_unknown_units():
    with pytest.raises(TimeError):
        parse_duration("3 weeks")


def test_format_duration_round_trip():
    assert format_duration(timedelta(hours=24)) == "1d"
    assert format_duration(timedelta(hours=2)) == "2h"
    assert format_duration(timedelta(minutes=45)) == "45m"


def test_parse_hhmm_bounds():
    assert parse_hhmm("09:05") == time(9, 5)
    assert parse_hhmm("24:00") == time(23, 59, 59)
    for bad in ("25:00", "9", "12:60", "24:30"):
        with pytest.raises(TimeError):
            parse_hhmm(bad)


def test_unknown_zone():
    with pytest.raises(TimeError):
        get_zone("Mars/Olympus")


def test_local_datetime_skips_spring_forward_gap():
    zone = get_zone("Europe/London")
    assert local_datetime(date(2026, 3, 29), time(1, 30), zone) is None
    assert local_datetime(date(2026, 3, 29), time(2, 30), zone) is not None


def test_interval_rules_and_merge():
    a = Interval(datetime(2026, 1, 1, 9, tzinfo=UTC), datetime(2026, 1, 1, 10, tzinfo=UTC))
    b = Interval(datetime(2026, 1, 1, 10, tzinfo=UTC), datetime(2026, 1, 1, 11, tzinfo=UTC))
    assert not a.overlaps(b)
    assert a.expand(timedelta(0), timedelta(minutes=1)).overlaps(b)
    assert merge_intervals([b, a]) == [Interval(a.start, b.end)]
    with pytest.raises(TimeError):
        Interval(b.end, a.start)


def test_humanize_local():
    zone = get_zone("Europe/London")
    assert humanize_local(datetime(2026, 12, 8, 10, tzinfo=UTC), zone) == (
        "Tuesday 8 December 2026",
        "10:00",
    )
