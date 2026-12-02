from datetime import datetime, timedelta, timezone

import pytest

from booking_autopilot.engine import BookingError

from .conftest import NOW, customer

UTC = timezone.utc
TUE10 = datetime(2026, 12, 8, 10, tzinfo=UTC)


def test_cancel_offers_slot_to_first_waiting(engine):
    booking = engine.book("assessment", TUE10, customer())
    first = engine.waitlist_add("assessment", customer("Omar", "omar@example.com", "", False))
    engine.now = NOW + timedelta(minutes=1)
    engine.waitlist_add("assessment", customer("Hina", "hina@example.com", "", False))
    _, offers = engine.cancel(booking["id"])
    assert len(offers) == 1
    offer = offers[0]
    assert offer["customer"]["name"] == "Omar"
    assert offer["status"] == "hold" and offer["source"] == "waitlist"
    assert offer["hold_expires"] == "2026-12-07T10:01:00Z"
    assert first["status"] == "offered" and first["booking_id"] == offer["id"]
    msg = [m for m in engine.store.outbox.values() if m["booking_id"] == offer["id"]]
    assert [m["kind"] for m in msg] == ["waitlist_offer"]


def test_accepting_offer_books_entry(engine):
    booking = engine.book("assessment", TUE10, customer())
    entry = engine.waitlist_add("assessment", customer("Omar", "omar@example.com", "", False))
    _, offers = engine.cancel(booking["id"])
    engine.confirm(offers[0]["id"])
    assert entry["status"] == "booked"
    offer_msgs = [m for m in engine.store.outbox.values() if m["kind"] == "waitlist_offer"]
    assert all(m["status"] == "cancelled" for m in offer_msgs)


def test_expired_offer_moves_to_next_person(engine):
    booking = engine.book("assessment", TUE10, customer())
    omar = engine.waitlist_add("assessment", customer("Omar", "omar@example.com", "", False))
    engine.now = NOW + timedelta(minutes=1)
    hina = engine.waitlist_add("assessment", customer("Hina", "hina@example.com", "", False))
    engine.cancel(booking["id"])
    engine.now = NOW + timedelta(hours=3)
    engine.expire_holds()
    assert omar["status"] == "waiting"
    assert omar["offered_slots"] == ["2026-12-08T10:00:00Z"]
    assert hina["status"] == "offered"
    # Omar is not offered the same slot again later
    hina_offer = engine.store.bookings[hina["booking_id"]]
    engine.cancel(hina_offer["id"], notify=False)
    assert omar["status"] == "waiting"


def test_waitlist_window_respected(engine):
    booking = engine.book("assessment", TUE10, customer())
    engine.waitlist_add(
        "assessment",
        customer("Late", "late@example.com", "", False),
        earliest=datetime(2026, 12, 9, tzinfo=UTC),
    )
    _, offers = engine.cancel(booking["id"])
    assert offers == []


def test_waitlist_other_service_ignored(engine):
    booking = engine.book("assessment", TUE10, customer())
    engine.waitlist_add("follow-up", customer("F", "f@example.com", "", False))
    assert engine.cancel(booking["id"])[1] == []


def test_no_fill_flag(engine):
    booking = engine.book("assessment", TUE10, customer())
    entry = engine.waitlist_add("assessment", customer("Omar", "omar@example.com", "", False))
    engine.cancel(booking["id"], fill=False)
    assert entry["status"] == "waiting"


def test_reschedule_frees_old_slot_for_waitlist(engine):
    booking = engine.book("assessment", TUE10, customer())
    entry = engine.waitlist_add(
        "assessment",
        customer("Omar", "omar@example.com", "", False),
        earliest=TUE10,
        latest=TUE10 + timedelta(hours=1),
    )
    _, offers = engine.reschedule(booking["id"], datetime(2026, 12, 9, 14, tzinfo=UTC))
    assert offers and offers[0]["start"] == "2026-12-08T10:00:00Z"
    assert entry["status"] == "offered"


def test_group_class_offers_each_freed_seat(engine):
    start = datetime(2026, 12, 8, 18, tzinfo=UTC)
    booking = engine.book("pilates", start, customer(), seats=1)
    engine.book("pilates", start, customer("B", "b@example.com", "", False), seats=5)
    a = engine.waitlist_add("pilates", customer("W1", "w1@example.com", "", False))
    b = engine.waitlist_add("pilates", customer("W2", "w2@example.com", "", False))
    _, offers = engine.cancel(booking["id"])
    assert len(offers) == 1
    assert a["status"] == "offered" and b["status"] == "waiting"


def test_fill_waitlist_scans_open_slots(engine):
    entry = engine.waitlist_add(
        "follow-up",
        customer("Omar", "omar@example.com", "", False),
        earliest=datetime(2026, 12, 9, 15, tzinfo=UTC),
    )
    offers = engine.fill_waitlist(days=7)
    assert len(offers) == 1
    assert offers[0]["start"] == "2026-12-09T15:00:00Z"
    assert entry["status"] == "offered"
    assert engine.fill_waitlist(days=7) == []


def test_waitlist_validation_and_remove(engine):
    with pytest.raises(BookingError, match="after earliest"):
        engine.waitlist_add("assessment", customer(), earliest=TUE10, latest=TUE10)
    entry = engine.waitlist_add("assessment", customer())
    engine.waitlist_remove(entry["id"])
    assert entry["status"] == "removed"
    with pytest.raises(BookingError):
        engine.waitlist_remove("WL-404")
