from datetime import date, datetime, timedelta, timezone

import pytest

from booking_autopilot.config import parse_config
from booking_autopilot.slots import SlotUnavailable, find_slots, validate_start, within_hours
from booking_autopilot.timeutil import Interval

from .conftest import NOW

UTC = timezone.utc


def starts(slots):
    return [s.start.strftime("%m-%d %H:%M") for s in slots]


def test_min_notice_and_huddle(engine):
    monday = starts(engine.slots("follow-up", days=1))
    assert monday[0] == "12-07 10:00"  # 2h notice from 08:00
    assert "12-07 09:15" not in monday


def test_buffers_keep_gap_after_busy(engine):
    # Supplier visit Tue 14:00-15:30. A 30m follow up at 13:30 ends at 14:00, but its
    # 10 minute buffer would run into the visit.
    tuesday = starts(engine.slots("follow-up", start_day=date(2026, 12, 8), days=1))
    assert "12-08 13:30" not in tuesday
    assert "12-08 15:15" not in tuesday
    assert "12-08 15:30" in tuesday


def test_lunch_break_and_closing_time(engine):
    tuesday = starts(engine.slots("assessment", start_day=date(2026, 12, 8), days=1))
    assert "12-08 11:30" in tuesday  # ends 12:30, buffer may run past closing
    assert "12-08 11:45" not in tuesday
    assert "12-08 17:00" in tuesday and "12-08 17:15" not in tuesday


def test_all_day_event_closures_overrides_and_sunday(engine):
    assert engine.slots("follow-up", start_day=date(2026, 12, 11), days=1) == []
    assert engine.slots("follow-up", start_day=date(2026, 12, 13), days=1) == []
    assert engine.slots("follow-up", start_day=date(2026, 12, 25), days=1) == []
    eve = starts(engine.slots("follow-up", start_day=date(2026, 12, 24), days=1))
    assert eve[-1] == "12-24 11:30"


def test_service_hours_and_slot_step(engine):
    classes = engine.slots("pilates", days=7)
    assert starts(classes) == ["12-08 18:00", "12-10 18:00", "12-12 10:00"]
    assert all(s.seats_left == 6 for s in classes)


def test_max_advance(engine):
    late = engine.slots("follow-up", start_day=date(2027, 1, 20), days=3)
    assert late == []


def test_limit(engine):
    assert len(engine.slots("follow-up", days=7, limit=3)) == 3


def test_group_capacity_counts_seats(engine):
    start = datetime(2026, 12, 8, 18, tzinfo=UTC)
    engine.book("pilates", start, {"name": "A", "email": "a@example.com"}, seats=4)
    slot = engine.slots("pilates", days=2)[0]
    assert slot.seats_left == 2
    engine.book("pilates", start, {"name": "B", "email": "b@example.com"}, seats=2)
    assert starts(engine.slots("pilates", days=2)) == []


def test_other_service_blocks_overlap_with_buffers(engine):
    engine.book(
        "assessment", datetime(2026, 12, 8, 10, tzinfo=UTC), {"name": "A", "email": "a@x.io"}
    )
    tuesday = starts(engine.slots("follow-up", start_day=date(2026, 12, 8), days=1))
    assert "12-08 09:15" in tuesday  # ends 09:45, buffer to 09:55
    assert "12-08 09:30" not in tuesday  # its own buffer runs to 10:10
    assert "12-08 10:00" not in tuesday
    assert "12-08 11:00" not in tuesday  # assessment buffer runs to 11:15
    assert "12-08 11:15" in tuesday


def test_expired_hold_frees_slot(engine):
    hold = engine.hold(
        "follow-up", datetime(2026, 12, 8, 9, tzinfo=UTC), {"name": "A", "email": "a@x.io"}
    )
    assert "12-08 09:00" not in starts(
        engine.slots("follow-up", start_day=date(2026, 12, 8), days=1)
    )
    engine.now = NOW + timedelta(minutes=16)
    assert hold["status"] == "hold"
    assert "12-08 09:00" in starts(engine.slots("follow-up", start_day=date(2026, 12, 8), days=1))


def test_validate_start_reasons(cfg, engine):
    service = cfg.service("follow-up")
    busy = engine.busy()
    with pytest.raises(SlotUnavailable, match="opening hours"):
        validate_start(cfg, service, datetime(2026, 12, 8, 7, tzinfo=UTC), busy, {}, NOW)
    with pytest.raises(SlotUnavailable, match="notice"):
        validate_start(cfg, service, datetime(2026, 12, 7, 9, 30, tzinfo=UTC), busy, {}, NOW)
    with pytest.raises(SlotUnavailable, match="busy"):
        validate_start(cfg, service, datetime(2026, 12, 8, 14, tzinfo=UTC), busy, {}, NOW)
    # force skips hours and notice but never busy time
    assert (
        validate_start(
            cfg, service, datetime(2026, 12, 8, 7, tzinfo=UTC), busy, {}, NOW, force=True
        )
        == 1
    )
    with pytest.raises(SlotUnavailable, match="busy"):
        validate_start(
            cfg, service, datetime(2026, 12, 8, 14, tzinfo=UTC), busy, {}, NOW, force=True
        )


def test_dst_gap_slots_are_skipped():
    cfg = parse_config(
        {
            "business": {"name": "x", "timezone": "Europe/London"},
            "availability": {
                "hours": {"sun": ["00:00-04:00"]},
                "min_notice": "0m",
                "max_advance": "30d",
                "slot_step": "30m",
            },
            "services": [{"id": "s", "duration": "30m"}],
        }
    )
    now = datetime(2026, 3, 28, tzinfo=UTC)
    slots = find_slots(
        cfg, cfg.service("s"), start_day=date(2026, 3, 29), days=1, busy=[], bookings={}, now=now
    )
    local = [s.start.astimezone(cfg.business.zone).strftime("%H:%M") for s in slots]
    assert "01:00" not in local and "01:30" not in local
    assert local[0] == "00:00" and "02:00" in local
    # real elapsed time stays 30 minutes across the jump
    assert all(s.end - s.start == timedelta(minutes=30) for s in slots)


def test_within_hours_window_end(cfg):
    service = cfg.service("assessment")
    assert within_hours(cfg, service, datetime(2026, 12, 8, 17, tzinfo=UTC))
    assert not within_hours(cfg, service, datetime(2026, 12, 8, 17, 15, tzinfo=UTC))


def test_karachi_zone_offsets():
    cfg = parse_config(
        {
            "business": {"name": "x", "timezone": "Asia/Karachi"},
            "availability": {"hours": {"mon": ["10:00-11:00"]}, "min_notice": "0m"},
            "services": [{"id": "s", "duration": "60m"}],
        }
    )
    slots = find_slots(
        cfg,
        cfg.service("s"),
        start_day=date(2026, 12, 7),
        days=1,
        busy=[],
        bookings={},
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert [s.start for s in slots] == [datetime(2026, 12, 7, 5, tzinfo=UTC)]
    busy = [
        Interval(datetime(2026, 12, 7, 5, 30, tzinfo=UTC), datetime(2026, 12, 7, 5, 45, tzinfo=UTC))
    ]
    assert (
        find_slots(
            cfg,
            cfg.service("s"),
            start_day=date(2026, 12, 7),
            days=1,
            busy=busy,
            bookings={},
            now=datetime(2026, 12, 6, tzinfo=UTC),
        )
        == []
    )
