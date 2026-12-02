from datetime import datetime, timedelta, timezone

from booking_autopilot.busy import (
    SyncResult,
    cached_intervals,
    collect_busy,
    merge_into_cache,
    read_busy_file,
)
from booking_autopilot.config import CalendarSource
from booking_autopilot.timeutil import Interval

from .conftest import NOW, FakeResponse, FakeSession

UTC = timezone.utc
WINDOW = Interval(NOW - timedelta(days=1), NOW + timedelta(days=31))


def test_file_source_reads_naive_times_in_business_zone(cfg, workdir):
    busy = read_busy_file(workdir / "busy.yaml", cfg, WINDOW)
    assert busy == [
        Interval(datetime(2026, 12, 10, 15, tzinfo=UTC), datetime(2026, 12, 10, 16, 30, tzinfo=UTC))
    ]


def test_json_file_source(cfg, tmp_path):
    path = tmp_path / "busy.json"
    path.write_text('[{"start": "2026-12-08T09:00Z", "end": "2026-12-08T10:00Z"}]')
    assert len(read_busy_file(path, cfg, WINDOW)) == 1


def test_collect_reports_failures_without_stopping(cfg, workdir):
    (workdir / "busy.yaml").write_text("busy:\n  - start: nope\n    end: nope\n")
    result = collect_busy(cfg, WINDOW)
    assert "manual-blocks" in result.errors
    assert len(result.by_source["clinic-calendar"]) > 0


def test_ics_url_source_uses_session(cfg, workdir):
    text = (workdir / "busy.ics").read_text()
    cfg.sources = [CalendarSource(type="ics", url="webcal://cal.example/feed.ics", name="feed")]
    session = FakeSession([FakeResponse(200, text=text)])
    result = collect_busy(cfg, WINDOW, session=session)
    assert session.calls[0]["url"] == "https://cal.example/feed.ics"
    assert len(result.by_source["feed"]) > 0


def test_ics_url_rejects_other_schemes(cfg):
    cfg.sources = [CalendarSource(type="ics", url="file:///etc/passwd", name="feed")]
    result = collect_busy(cfg, WINDOW)
    assert "unsupported URL scheme" in result.errors["feed"]


def test_gcal_source_uses_factory(cfg):
    cfg.sources = [CalendarSource(type="gcal", calendar_id="primary", name="google")]

    class Client:
        def busy(self, calendar_id, window):
            assert calendar_id == "primary"
            return [Interval(NOW + timedelta(hours=3), NOW + timedelta(hours=4))]

    result = collect_busy(cfg, WINDOW, gcal_factory=lambda token_file: Client())
    assert len(result.by_source["google"]) == 1


def test_failed_source_keeps_last_good_data():
    first = SyncResult(by_source={"cal": [Interval(NOW, NOW + timedelta(hours=1))]})
    cache = merge_into_cache({}, first, WINDOW, NOW)
    failed = SyncResult(errors={"cal": "timeout"})
    cache = merge_into_cache(cache, failed, WINDOW, NOW + timedelta(hours=1))
    assert cache["sources"]["cal"]["error"] == "timeout"
    assert cached_intervals(cache) == [Interval(NOW, NOW + timedelta(hours=1))]
