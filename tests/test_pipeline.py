from datetime import datetime, timedelta, timezone

from booking_autopilot.adapters.base import Delivery, Notifier
from booking_autopilot.adapters.factory import NotifierRegistry
from booking_autopilot.engine import Engine
from booking_autopilot.pipeline import STEPS, run_pipeline
from booking_autopilot.store import Store

from .conftest import NOW, customer

UTC = timezone.utc
TUE10 = datetime(2026, 12, 8, 10, tzinfo=UTC)


class Recorder(Notifier):
    channel = "email"
    provider = "fake"

    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message["id"])
        return Delivery("email", "fake", "x")


def test_full_run_is_dry_by_default(engine):
    engine.book("assessment", TUE10, customer(sms_ok=False))
    result = run_pipeline(engine)
    assert result.steps_run == list(STEPS) and not result.resumed
    assert result.summary["send"]["live"] is False
    assert len(result.summary["send"]["previewed"]) == 1
    assert result.summary["sync"]["sources"]["clinic-calendar"] > 0
    assert engine.store.data["pipeline"]["finished"]


def test_live_run_sends(engine):
    engine.book("assessment", TUE10, customer(sms_ok=False))
    recorder = Recorder()
    engine.notifiers = NotifierRegistry({"email": lambda: recorder})
    result = run_pipeline(engine, live=True)
    assert len(result.summary["send"]["sent"]) == 1 and len(recorder.sent) == 1


def test_resume_after_interruption(cfg, store):
    engine = Engine(cfg, store, now=NOW)
    first = run_pipeline(engine, stop_after="expire", save=store.save)
    assert first.steps_run == ["sync", "expire"]
    reloaded = Store(cfg.state_dir).load()
    second = run_pipeline(Engine(cfg, reloaded, now=NOW + timedelta(minutes=5)))
    assert second.resumed and second.run_id == first.run_id
    assert second.steps_run == ["waitlist", "send", "review"]
    third = run_pipeline(Engine(cfg, reloaded, now=NOW + timedelta(minutes=10)))
    assert not third.resumed and third.steps_run == list(STEPS)


def test_fresh_ignores_unfinished_run(engine):
    first = run_pipeline(engine, stop_after="sync")
    engine.now = NOW + timedelta(minutes=1)
    second = run_pipeline(engine, fresh=True)
    assert not second.resumed and second.run_id != first.run_id


def test_review_lists_attendance_and_expires_holds(engine):
    booking = engine.book("assessment", TUE10, customer(sms_ok=False))
    hold = engine.hold("follow-up", datetime(2026, 12, 9, 10, tzinfo=UTC), customer(name="B"))
    engine.now = TUE10 + timedelta(hours=2)
    result = run_pipeline(engine)
    assert result.summary["expire"] == [hold["id"]]
    assert result.summary["review"]["attendance"] == [booking["id"]]
    assert booking["status"] == "confirmed"  # never changed automatically


def test_pipeline_fills_waitlist(engine):
    engine.waitlist_add("follow-up", customer("W", "w@example.com", "", False))
    result = run_pipeline(engine)
    assert len(result.summary["waitlist"]) == 1


def test_no_sources_note(engine):
    engine.cfg.sources = []
    result = run_pipeline(engine)
    assert result.summary["sync"]["note"] == "no sources configured"
    actions = [e["action"] for e in engine.store.read_audit(action="pipeline")]
    assert actions == ["pipeline.start", "pipeline.finish"]
