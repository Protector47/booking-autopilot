from datetime import date, time, timedelta

import pytest
import yaml

from booking_autopilot.config import ConfigError, load_config, parse_config, parse_windows

MINIMAL = {
    "business": {"name": "Test Co", "timezone": "Asia/Karachi"},
    "availability": {"hours": {"mon": ["09:00-17:00"]}},
    "services": [{"id": "consult", "duration": "30m"}],
}


def make(**changes):
    data = yaml.safe_load(yaml.safe_dump(MINIMAL))
    for key, value in changes.items():
        data[key] = value
    return data


def test_example_config_loads(cfg):
    assert cfg.business.name == "Northside Physio"
    assert set(cfg.services) == {"assessment", "follow-up", "pilates"}
    assert cfg.services["pilates"].capacity == 6
    assert cfg.services["pilates"].slot_step == timedelta(minutes=60)
    assert cfg.services["assessment"].buffer_after == timedelta(minutes=15)
    assert date(2026, 12, 25) in cfg.availability.closures
    assert cfg.availability.overrides[date(2026, 12, 24)] == [(time(9), time(12))]
    assert cfg.reminder_offsets == [timedelta(hours=24), timedelta(hours=2)]
    assert cfg.channels == ["email", "sms"]
    assert [s.type for s in cfg.sources] == ["ics", "file"]
    assert cfg.state_dir.name == ".booking-autopilot"


def test_minimal_defaults():
    cfg = parse_config(make())
    assert cfg.hold_ttl == timedelta(minutes=15)
    assert cfg.availability.hours["tue"] == []
    assert cfg.services["consult"].capacity == 1
    assert cfg.channels == ["email"]


def test_windows_validation():
    assert parse_windows("closed", "x") == []
    with pytest.raises(ConfigError, match="overlap"):
        parse_windows(["09:00-12:00", "11:00-13:00"], "x")
    with pytest.raises(ConfigError, match="ends before"):
        parse_windows(["12:00-09:00"], "x")
    with pytest.raises(ConfigError, match="bad window"):
        parse_windows(["9am-5pm"], "x")


@pytest.mark.parametrize(
    "changes,message",
    [
        ({"business": {"timezone": "UTC"}}, "business.name"),
        ({"business": {"name": "x", "timezone": "Nowhere/City"}}, "timezone"),
        ({"availability": {}}, "availability.hours"),
        ({"availability": {"hours": {"monday": []}}}, "unknown weekday"),
        ({"services": []}, "at least one service"),
        ({"services": [{"id": "a"}, {"id": "a"}]}, "duplicate"),
        ({"services": [{"id": "a", "capacity": 0}]}, "capacity"),
        ({"services": [{"id": "a", "duration": "0m"}]}, "positive"),
        ({"services": [{"id": "a", "duration": "soon"}]}, "duration"),
        ({"messaging": {"channels": ["fax"]}}, "unknown channels"),
        ({"messaging": {"sms_max_chars": 20}}, "sms_max_chars"),
        ({"messaging": {"templates": {"reminder": {"html": "x"}}}}, "templates"),
        ({"calendar": {"sources": [{"type": "outlook"}]}}, "type must be"),
        ({"calendar": {"sources": [{"type": "ics"}]}}, "path or url"),
        ({"calendar": {"sources": [{"type": "file", "url": "https://x"}]}}, "local path"),
    ],
)
def test_invalid_configs(changes, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(make(**changes))


def test_unknown_service_lists_known(cfg):
    with pytest.raises(ConfigError, match="assessment"):
        cfg.service("massage")


def test_load_config_errors(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("business: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(bad)


def test_relative_paths_resolve_from_config_dir(cfg, workdir):
    assert cfg.resolve("busy.ics") == workdir.resolve() / "busy.ics"
