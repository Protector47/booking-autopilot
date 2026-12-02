import json

import pytest

from booking_autopilot import __version__
from booking_autopilot.cli import main

NOW = "2026-12-07T08:00:00Z"


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    capsys.readouterr()

    def invoke(*args, now=NOW, json_out=False):
        argv = ["--now", now, "--actor", "tester"]
        if json_out:
            argv.append("--json")
        code = main(argv + list(args))
        out = capsys.readouterr()
        return code, (json.loads(out.out) if json_out and out.out.strip() else out.out), out.err

    return invoke


def test_version(capsys):
    with pytest.raises(SystemExit):
        main(["--version"])
    assert __version__ in capsys.readouterr().out


def test_init_does_not_overwrite(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    main(["init"])
    capsys.readouterr()
    main(["init"])
    assert "nothing written" in capsys.readouterr().out


def test_doctor_and_services(run):
    code, out, _ = run("doctor")
    assert code == 0 and "config: ok" in out and "email: not configured" in out
    code, out, _ = run("services")
    assert "assessment" in out and "x6" in out


def test_end_to_end_flow(run):
    assert run("sync")[0] == 0
    code, slots, _ = run("slots", "assessment", "--days", "2", json_out=True)
    assert code == 0 and slots[0]["local"] == "Mon 2026-12-07 10:00"
    code, booking, _ = run(
        "book",
        "assessment",
        "2026-12-08T10:00",
        "--name",
        "Sara Khan",
        "--email",
        "sara@example.com",
        "--phone",
        "+447700900123",
        "--sms-ok",
        json_out=True,
    )
    assert code == 0 and booking["status"] == "confirmed"
    bid = booking["id"]
    code, out, _ = run("reminders")
    assert out.count(bid) == 4
    code, out, _ = run("show", bid)
    assert "created" in out and "confirmation" in out
    code, out, _ = run("outbox", "send")
    assert "DRY RUN" in out and "Confirmed: Initial assessment" in out
    code, out, _ = run("outbox", "list")
    assert out.count("pending") == 6
    code, out, _ = run(
        "waitlist", "add", "assessment", "--name", "Omar", "--email", "o@example.com"
    )
    assert "WL-" in out
    code, out, _ = run("cancel", bid, "--reason", "ill")
    assert "offered to waitlist" in out
    code, out, _ = run("waitlist", "list")
    assert "offered" in out
    code, out, _ = run("audit", "--ref", bid)
    assert "booking.create" in out and "booking.cancel" in out and "tester" in out


def test_hold_confirm_reschedule_noshow(run):
    code, hold, _ = run(
        "hold",
        "follow-up",
        "2026-12-08T09:00",
        "--name",
        "Ali",
        "--email",
        "ali@example.com",
        "--notify",
        json_out=True,
    )
    assert hold["status"] == "hold"
    code, out, _ = run("confirm", hold["id"])
    assert "confirmed" in out
    code, out, _ = run("reschedule", hold["id"], "2026-12-09T15:00")
    assert code == 0 and "moved to Wednesday 9 December 2026 15:00" in out
    code, out, _ = run("preview", "reminder", hold["id"])
    assert "Subject: Reminder" in out
    code, out, _ = run("no-show", hold["id"], now="2026-12-09T17:00:00Z")
    assert "no show" in out
    code, out, _ = run("list", "--status", "no_show")
    assert hold["id"] in out


def test_errors_exit_2(run):
    code, _, err = run(
        "book", "assessment", "2026-12-08T14:00", "--name", "X", "--email", "x@example.com"
    )
    assert code == 0 or "busy" in err  # sync not run yet, so 14:00 may be free
    run("sync")
    code, _, err = run(
        "book", "assessment", "2026-12-08T14:30", "--name", "X", "--email", "x@example.com"
    )
    assert code == 2 and "error:" in err
    code, _, err = run("confirm", "BK-99999")
    assert code == 2 and "no booking" in err
    code, _, err = run("slots", "massage")
    assert code == 2 and "unknown service" in err
    code, _, err = run("book", "assessment", "tomorrow", "--name", "X", "--email", "x@example.com")
    assert code == 2


def test_missing_config(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["services"]) == 2
    assert "booking-autopilot init" in capsys.readouterr().err


def test_pipeline_and_resume(run):
    run("book", "assessment", "2026-12-08T10:00", "--name", "Sara", "--email", "s@example.com")
    code, out, _ = run("pipeline", "--stop-after", "sync")
    assert "started; ran sync" in out
    code, out, _ = run("pipeline", json_out=True)
    assert out["resumed"] and out["steps_run"] == ["expire", "waitlist", "send", "review"]
    assert out["summary"]["send"]["live"] is False


def test_live_send_without_credentials_waits(run):
    run("book", "assessment", "2026-12-08T10:00", "--name", "Sara", "--email", "s@example.com")
    code, out, _ = run("outbox", "send", "--send")
    assert code == 0 and "waiting for credentials 1" in out
    code, out, _ = run("outbox", "list")
    assert "pending" in out


def test_forget(run):
    run("book", "assessment", "2026-12-08T10:00", "--name", "Sara", "--email", "s@example.com")
    code, out, _ = run("forget", "--email", "s@example.com")
    assert code == 0 and "redacted" in out
    code, out, _ = run("list")
    assert "redacted" in out
