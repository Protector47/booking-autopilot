"""State on disk: one JSON document plus an append only audit log.

``state.json`` holds bookings, the waitlist, the message outbox, the busy
cache, and pipeline progress. Writes go to a temp file and are renamed into
place, so a crash never leaves half a file. Files are created with mode 0600
because they contain customer contact details. A lock file stops two cron
runs from editing state at the same time.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .timeutil import to_iso, utcnow

SCHEMA_VERSION = 1
LOCK_STALE_SECONDS = 15 * 60


class StateError(RuntimeError):
    """Raised for unreadable state or a held lock."""


def empty_state() -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "counter": 0,
        "bookings": {},
        "waitlist": {},
        "outbox": {},
        "busy_cache": {},
        "pipeline": {},
    }


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)  # tighten files that already existed
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


class Store:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.state_path = self.root / "state.json"
        self.audit_path = self.root / "audit.jsonl"
        self.lock_path = self.root / "lock"
        self.data: dict[str, Any] = empty_state()

    def load(self) -> Store:
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise StateError(f"{self.state_path} is not valid JSON: {exc}") from exc
            if loaded.get("version") != SCHEMA_VERSION:
                raise StateError(
                    f"{self.state_path} has schema {loaded.get('version')}, "
                    f"expected {SCHEMA_VERSION}"
                )
            base = empty_state()
            base.update(loaded)
            self.data = base
        return self

    def save(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_private(self.state_path, json.dumps(self.data, indent=2, sort_keys=True) + "\n")

    def next_id(self, prefix: str) -> str:
        self.data["counter"] = int(self.data.get("counter", 0)) + 1
        return f"{prefix}-{self.data['counter']:05d}"

    @property
    def bookings(self) -> dict[str, dict]:
        return self.data["bookings"]

    @property
    def waitlist(self) -> dict[str, dict]:
        return self.data["waitlist"]

    @property
    def outbox(self) -> dict[str, dict]:
        return self.data["outbox"]

    def audit(
        self,
        action: str,
        *,
        actor: str = "cli",
        ref: str = "",
        details: dict | None = None,
        at: datetime | None = None,
        dry_run: bool = False,
    ) -> dict:
        entry = {
            "at": to_iso(at or utcnow()),
            "actor": actor,
            "action": action,
            "ref": ref,
            "dry_run": dry_run,
            "details": details or {},
        }
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.audit_path.exists():
            _write_private(self.audit_path, "")
        with self.audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry

    def read_audit(self, ref: str = "", action: str = "", limit: int = 0) -> list[dict]:
        if not self.audit_path.exists():
            return []
        entries = []
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if ref and entry.get("ref") != ref:
                continue
            if action and not entry.get("action", "").startswith(action):
                continue
            entries.append(entry)
        return entries[-limit:] if limit else entries

    @contextmanager
    def locked(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            age = time.time() - self.lock_path.stat().st_mtime
            if age < LOCK_STALE_SECONDS:
                raise StateError(
                    f"another run holds {self.lock_path}. If no run is active, delete it."
                ) from None
            self.lock_path.unlink()
            fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            self.load()
            yield self
        finally:
            self.lock_path.unlink(missing_ok=True)
