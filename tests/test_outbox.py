from datetime import datetime, timedelta, timezone

import pytest

from booking_autopilot.adapters.base import Delivery, DeliveryError, NotConfigured, Notifier
from booking_autopilot.adapters.factory import NotifierRegistry
from booking_autopilot.engine import MAX_ATTEMPTS, BookingError

from .conftest import NOW, customer

UTC = timezone.utc
TUE10 = datetime(2026, 12, 8, 10, tzinfo=UTC)


class Recorder(Notifier):
    def __init__(self, channel, fail=0, error=None):
        self.channel = channel
        self.provider = f"fake-{channel}"
        self.sent: list[dict] = []
        self.fail = fail
        self.error = error

    def send(self, message):
        if self.error:
            raise self.error
        if self.fail:
            self.fail -= 1
            raise DeliveryError("temporary failure")
        self.sent.append(message)
        return Delivery(self.channel, self.provider, f"id-{len(self.sent)}")


def registry(email=None, sms=None):
    email = email or Recorder("email")
    sms = sms or Recorder("sms")
    return NotifierRegistry({"email": lambda: email, "sms": lambda: sms}), email, sms


def test_dry_run_changes_nothing(engine):
    engine.book("assessment", TUE10, customer())
    reg, email, sms = registry()
    engine.notifiers = reg
    report = engine.send_due(live=False)
    assert [m["kind"] for m in report.previewed] == ["confirmation", "confirmation"]
    assert email.sent == [] and sms.sent == []
    assert all(m["status"] == "pending" for m in engine.store.outbox.values())
    assert any(e["dry_run"] for e in engine.store.read_audit(action="outbox.preview"))


def test_live_send_marks_sent_once(engine):
    engine.book("assessment", TUE10, customer())
    reg, email, sms = registry()
    engine.notifiers = reg
    saves = []
    report = engine.send_due(live=True, save=lambda: saves.append(1))
    assert len(report.sent) == 2 and len(email.sent) == 1 and len(sms.sent) == 1
    assert len(saves) == 4  # before and after each provider call
    assert engine.send_due(live=True).sent == []
    sent = [m for m in engine.store.outbox.values() if m["status"] == "sent"]
    assert {m["provider_id"] for m in sent} == {"id-1"}


def test_reminders_go_out_when_due(engine):
    engine.book("assessment", TUE10, customer(sms_ok=False))
    reg, email, _ = registry()
    engine.notifiers = reg
    engine.send_due(live=True)
    engine.now = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    report = engine.send_due(live=True)
    assert len(report.sent) == 1
    assert "tomorrow" in email.sent[-1]["subject"]
    engine.now = datetime(2026, 12, 8, 8, 0, tzinfo=UTC)
    engine.send_due(live=True)
    assert "in 2 hours" in email.sent[-1]["subject"]


def test_channel_filter_and_limit(engine):
    engine.book("assessment", TUE10, customer())
    reg, email, sms = registry()
    engine.notifiers = reg
    assert len(engine.send_due(live=True, channel="sms").sent) == 1
    assert email.sent == []
    engine.book("follow-up", datetime(2026, 12, 9, 10, tzinfo=UTC), customer(name="B"))
    assert len(engine.send_due(live=True, limit=1).sent) == 1


def test_missing_credentials_leave_message_queued(engine):
    engine.book("assessment", TUE10, customer())

    def missing():
        raise NotConfigured("sms needs TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN")

    email = Recorder("email")
    engine.notifiers = NotifierRegistry({"email": lambda: email, "sms": missing})
    report = engine.send_due(live=True)
    assert len(report.sent) == 1 and len(report.waiting) == 1
    waiting = engine.store.outbox[next(iter(report.waiting))]
    assert waiting["status"] == "pending" and "TWILIO" in waiting["last_error"]


def test_retries_then_fails(engine):
    engine.book("assessment", TUE10, customer(sms_ok=False))
    flaky = Recorder("email", fail=MAX_ATTEMPTS)
    engine.notifiers = NotifierRegistry({"email": lambda: flaky})
    for _ in range(MAX_ATTEMPTS):
        report = engine.send_due(live=True)
        assert len(report.failed) == 1
    message = next(m for m in engine.store.outbox.values() if m["kind"] == "confirmation")
    assert message["status"] == "failed" and message["attempts"] == MAX_ATTEMPTS


def test_stale_messages_are_skipped(engine):
    hold = engine.hold("assessment", TUE10, customer(), notify=True)
    for message in engine.store.outbox.values():
        message["status"] = "pending"
    hold["status"] = "confirmed"  # simulate an edit outside the engine
    reg, email, _ = registry()
    engine.notifiers = reg
    report = engine.send_due(live=True)
    assert set(report.skipped.values()) == {"booking is confirmed"}
    assert email.sent == []


def test_rescheduled_reminder_snapshot_is_skipped(engine):
    booking = engine.book("assessment", TUE10, customer(sms_ok=False))
    old = [m for m in engine.store.outbox.values() if m["kind"] == "reminder"]
    booking["sequence"] = 5
    for message in old:
        message["due"] = "2026-12-07T08:00:00Z"
    reason = engine._stale_reason(old[0])
    assert "rescheduled" in reason


def test_reminder_after_start_is_skipped(engine):
    engine.book("assessment", TUE10, customer(sms_ok=False))
    engine.now = TUE10 + timedelta(minutes=1)
    reg, email, _ = registry()
    engine.notifiers = reg
    report = engine.send_due(live=True)
    assert "appointment already started" in report.skipped.values()
    assert [m["kind"] for m in email.sent] == ["confirmation"]


def test_crash_mid_send_is_not_resent(engine):
    engine.book("assessment", TUE10, customer(sms_ok=False))

    class Boom(Notifier):
        channel = "email"

        def send(self, message):
            raise KeyboardInterrupt

    engine.notifiers = NotifierRegistry({"email": Boom})
    with pytest.raises(KeyboardInterrupt):
        engine.send_due(live=True)
    stuck = engine.stuck_messages()
    assert len(stuck) == 1
    reg, email, _ = registry()
    engine.notifiers = reg
    engine.send_due(live=True)
    assert email.sent == []
    engine.resolve_stuck(stuck[0]["id"], "retry")
    engine.send_due(live=True)
    assert len(email.sent) == 1
    with pytest.raises(BookingError):
        engine.resolve_stuck(stuck[0]["id"], "sent")


def test_queue_is_idempotent(engine):
    booking = engine.book("assessment", TUE10, customer())
    before = len(engine.store.outbox)
    engine.schedule_reminders(booking)
    assert len(engine.store.outbox) == before


def test_registry_caches_unavailable():
    calls = []

    def missing():
        calls.append(1)
        raise NotConfigured("nope")

    reg = NotifierRegistry({"email": missing})
    for _ in range(2):
        with pytest.raises(NotConfigured):
            reg.get("email")
    assert len(calls) == 1
    with pytest.raises(NotConfigured):
        reg.get("pigeon")


def test_now_reference_is_fixed():
    assert NOW.isoformat() == "2026-12-07T08:00:00+00:00"
