from datetime import datetime, timedelta, timezone

import pytest

from booking_autopilot.engine import BookingError, normalize_customer
from booking_autopilot.slots import SlotUnavailable

from .conftest import NOW, customer

UTC = timezone.utc
TUE10 = datetime(2026, 12, 8, 10, tzinfo=UTC)


def kinds(engine, booking_id, status="pending"):
    return sorted(
        (m["kind"], m["channel"], m["label"])
        for m in engine.store.outbox.values()
        if m["booking_id"] == booking_id and m["status"] == status
    )


def test_normalize_customer():
    c = normalize_customer(
        {"name": " Ali ", "email": "ALI@Example.com", "phone": "+44 7700 900123"}
    )
    assert c == {
        "name": "Ali",
        "email": "ali@example.com",
        "phone": "+447700900123",
        "sms_ok": False,
        "notes": "",
    }
    for bad in (
        {"name": ""},
        {"name": "x"},
        {"name": "x", "email": "nope"},
        {"name": "x", "phone": "07700900123"},
    ):
        with pytest.raises(BookingError):
            normalize_customer(bad)


def test_book_queues_confirmation_and_reminders(engine):
    booking = engine.book("assessment", TUE10, customer())
    assert booking["status"] == "confirmed"
    assert booking["end"] == "2026-12-08T11:00:00Z"
    assert kinds(engine, booking["id"]) == [
        ("confirmation", "email", ""),
        ("confirmation", "sms", ""),
        ("reminder", "email", "T-1d"),
        ("reminder", "email", "T-2h"),
        ("reminder", "sms", "T-1d"),
        ("reminder", "sms", "T-2h"),
    ]
    email = next(
        m
        for m in engine.store.outbox.values()
        if m["kind"] == "confirmation" and m["channel"] == "email"
    )
    assert email["attachment"]["content"].startswith("BEGIN:VCALENDAR")
    reminder = next(m for m in engine.store.outbox.values() if m["label"] == "T-2h")
    assert reminder["due"] == "2026-12-08T08:00:00Z"


def test_sms_requires_opt_in(engine):
    booking = engine.book("assessment", TUE10, customer(sms_ok=False))
    assert {c for _, c, _ in kinds(engine, booking["id"])} == {"email"}


def test_reminders_skip_offsets_already_past(engine):
    booking = engine.book("follow-up", datetime(2026, 12, 7, 13, 30, tzinfo=UTC), customer())
    labels = {label for kind, _, label in kinds(engine, booking["id"]) if kind == "reminder"}
    assert labels == {"T-2h"}


def test_double_booking_rejected(engine):
    engine.book("assessment", TUE10, customer())
    with pytest.raises(SlotUnavailable, match="overlaps"):
        engine.book("follow-up", TUE10 + timedelta(minutes=30), customer(name="B"))
    with pytest.raises(SlotUnavailable, match="fully booked"):
        engine.book("assessment", TUE10, customer(name="C"))


def test_seat_limits(engine):
    start = datetime(2026, 12, 8, 18, tzinfo=UTC)
    with pytest.raises(BookingError, match="6 seats"):
        engine.book("pilates", start, customer(), seats=7)
    engine.book("pilates", start, customer(), seats=5)
    with pytest.raises(BookingError, match="only 1"):
        engine.book("pilates", start, customer(name="B"), seats=2)
    with pytest.raises(BookingError, match="at least 1"):
        engine.book("pilates", start, customer(name="B"), seats=0)


def test_hold_then_confirm(engine):
    hold = engine.hold("assessment", TUE10, customer(), notify=True)
    assert hold["status"] == "hold"
    assert hold["hold_expires"] == "2026-12-07T08:15:00Z"
    assert [k for k, _, _ in kinds(engine, hold["id"])] == ["hold", "hold"]
    engine.confirm(hold["id"])
    assert hold["status"] == "confirmed" and hold["hold_expires"] == ""
    assert ("hold", "email", "") in kinds(engine, hold["id"], status="cancelled")
    assert ("confirmation", "email", "") in kinds(engine, hold["id"])


def test_confirm_expired_hold_revalidates(engine):
    hold = engine.hold("assessment", TUE10, customer())
    engine.now = NOW + timedelta(minutes=20)
    engine.book("follow-up", TUE10, customer(name="Other"))
    with pytest.raises(SlotUnavailable):
        engine.confirm(hold["id"])


def test_confirm_late_but_free_succeeds(engine):
    hold = engine.hold("assessment", TUE10, customer())
    engine.now = NOW + timedelta(minutes=20)
    assert engine.confirm(hold["id"])["status"] == "confirmed"


def test_confirm_requires_hold(engine):
    booking = engine.book("assessment", TUE10, customer())
    with pytest.raises(BookingError, match="only holds"):
        engine.confirm(booking["id"])
    with pytest.raises(BookingError, match="no booking"):
        engine.confirm("BK-99999")


def test_cancel_cancels_reminders_and_notifies(engine):
    booking = engine.book("assessment", TUE10, customer())
    engine.cancel(booking["id"], reason="ill")
    pending = kinds(engine, booking["id"])
    assert pending == [("cancellation", "email", ""), ("cancellation", "sms", "")]
    email = next(
        m
        for m in engine.store.outbox.values()
        if m["kind"] == "cancellation" and m["channel"] == "email"
    )
    assert "METHOD:CANCEL" in email["attachment"]["content"]
    with pytest.raises(BookingError, match="already cancelled"):
        engine.cancel(booking["id"])


def test_cancel_hold_sends_nothing(engine):
    hold = engine.hold("assessment", TUE10, customer())
    engine.cancel(hold["id"])
    assert kinds(engine, hold["id"]) == []


def test_reschedule_moves_and_requeues(engine):
    booking = engine.book("assessment", TUE10, customer())
    new_start = datetime(2026, 12, 9, 14, tzinfo=UTC)
    engine.reschedule(booking["id"], new_start)
    assert booking["start"] == "2026-12-09T14:00:00Z" and booking["sequence"] == 1
    pending = kinds(engine, booking["id"])
    assert ("reschedule", "email", "") in pending
    assert ("confirmation", "email", "") not in pending
    reminders = [
        m
        for m in engine.store.outbox.values()
        if m["booking_id"] == booking["id"] and m["kind"] == "reminder" and m["status"] == "pending"
    ]
    assert {m["due"] for m in reminders} == {"2026-12-08T14:00:00Z", "2026-12-09T12:00:00Z"}
    body = next(m for m in engine.store.outbox.values() if m["kind"] == "reschedule")["body"]
    assert "Tuesday 8 December 2026 at 10:00" in body


def test_reschedule_into_own_slot_window_allowed(engine):
    booking = engine.book("assessment", TUE10, customer())
    engine.reschedule(booking["id"], TUE10 + timedelta(minutes=15))
    assert booking["start"] == "2026-12-08T10:15:00Z"


def test_reschedule_rejects_conflict(engine):
    booking = engine.book("assessment", TUE10, customer())
    with pytest.raises(SlotUnavailable, match="busy"):
        engine.reschedule(booking["id"], datetime(2026, 12, 8, 14, tzinfo=UTC))
    assert booking["start"] == "2026-12-08T10:00:00Z"


def test_no_show_and_complete(engine):
    booking = engine.book("assessment", TUE10, customer())
    with pytest.raises(BookingError, match="before the appointment"):
        engine.mark_no_show(booking["id"])
    engine.now = TUE10 + timedelta(hours=2)
    assert [b["id"] for b in engine.attendance_review()] == [booking["id"]]
    engine.mark_no_show(booking["id"], notify=True)
    assert booking["status"] == "no_show"
    assert [k for k, _, _ in kinds(engine, booking["id"])] == ["no_show", "no_show"]
    other = engine.book(
        "follow-up", datetime(2026, 12, 9, 10, tzinfo=UTC), customer(name="B"), force=True
    )
    engine.now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    engine.complete(other["id"])
    assert other["status"] == "completed"
    with pytest.raises(BookingError):
        engine.complete(other["id"])


def test_expire_holds(engine):
    hold = engine.hold("assessment", TUE10, customer())
    engine.now = NOW + timedelta(minutes=15)
    assert [b["id"] for b in engine.expire_holds()] == [hold["id"]]
    assert hold["status"] == "expired"
    assert engine.expire_holds() == []


def test_history_and_audit(engine):
    booking = engine.book("assessment", TUE10, customer())
    engine.cancel(booking["id"], reason="ill")
    assert [h["event"] for h in booking["history"]] == ["created", "cancelled"]
    actions = [e["action"] for e in engine.store.read_audit(ref=booking["id"])]
    assert actions == ["booking.create", "booking.cancel"]
    assert all(e["actor"] == "test" for e in engine.store.read_audit())


def test_audit_has_no_contact_details(engine):
    engine.book("assessment", TUE10, customer())
    text = engine.store.audit_path.read_text()
    assert "sara@example.com" not in text and "+447700900123" not in text


def test_forget_redacts_everywhere(engine):
    booking = engine.book("assessment", TUE10, customer())
    engine.waitlist_add("assessment", customer())
    touched = engine.forget(email="SARA@example.com")
    assert touched >= 3
    assert booking["customer"]["name"] == "redacted"
    assert all(m["to"] == "redacted" for m in engine.store.outbox.values())
    assert all(m["status"] != "pending" for m in engine.store.outbox.values())
    with pytest.raises(BookingError):
        engine.forget()
