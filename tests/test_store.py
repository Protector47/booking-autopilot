import json
import os
import stat
import time

import pytest

from booking_autopilot.store import LOCK_STALE_SECONDS, SCHEMA_VERSION, StateError, Store


def test_round_trip_and_private_permissions(tmp_path):
    store = Store(tmp_path / "state")
    store.bookings["BK-1"] = {"id": "BK-1"}
    store.save()
    assert stat.S_IMODE(store.state_path.stat().st_mode) == 0o600
    again = Store(tmp_path / "state").load()
    assert again.bookings == {"BK-1": {"id": "BK-1"}}
    assert not (tmp_path / "state" / "state.json.tmp").exists()


def test_ids_increment(tmp_path):
    store = Store(tmp_path)
    assert store.next_id("BK") == "BK-00001"
    assert store.next_id("MSG") == "MSG-00002"


def test_corrupt_and_wrong_schema(tmp_path):
    store = Store(tmp_path)
    tmp_path.joinpath("state.json").write_text("{nope")
    with pytest.raises(StateError, match="not valid JSON"):
        store.load()
    tmp_path.joinpath("state.json").write_text(json.dumps({"version": SCHEMA_VERSION + 1}))
    with pytest.raises(StateError, match="schema"):
        store.load()


def test_audit_append_and_filter(tmp_path):
    store = Store(tmp_path)
    store.audit("booking.create", ref="BK-1")
    store.audit("booking.cancel", ref="BK-1", details={"reason": "ill"})
    store.audit("outbox.send", ref="MSG-2", dry_run=True)
    assert stat.S_IMODE(store.audit_path.stat().st_mode) == 0o600
    assert [e["action"] for e in store.read_audit(ref="BK-1")] == [
        "booking.create",
        "booking.cancel",
    ]
    assert [e["ref"] for e in store.read_audit(action="outbox")] == ["MSG-2"]
    assert len(store.read_audit(limit=1)) == 1
    assert Store(tmp_path / "empty").read_audit() == []


def test_lock_blocks_second_run_and_clears(tmp_path):
    store = Store(tmp_path)
    with store.locked():
        with pytest.raises(StateError, match="another run"):
            with Store(tmp_path).locked():
                pass
    assert not store.lock_path.exists()


def test_stale_lock_is_taken_over(tmp_path):
    store = Store(tmp_path)
    store.lock_path.write_text("123")
    old = time.time() - LOCK_STALE_SECONDS - 5
    os.utime(store.lock_path, (old, old))
    with store.locked():
        pass
    assert not store.lock_path.exists()
