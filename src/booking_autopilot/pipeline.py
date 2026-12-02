"""The scheduled run: one command for cron, CI, or a systemd timer.

Steps, in order:

1. ``sync``: refresh busy time from every calendar source.
2. ``expire``: expire stale holds and pass unclaimed waitlist offers on.
3. ``waitlist``: offer open slots to waitlisted customers.
4. ``send``: send due confirmations and reminders (preview unless live).
5. ``review``: list appointments that need an attendance outcome and any
   message stuck mid send. This step never changes a booking on its own.

Progress is saved after each step. If a run dies, the next run resumes at the
first unfinished step unless ``fresh`` is requested.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .engine import Engine
from .timeutil import to_iso

STEPS = ("sync", "expire", "waitlist", "send", "review")


@dataclass
class PipelineResult:
    run_id: str
    resumed: bool
    steps_run: list[str] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)


def run_pipeline(
    engine: Engine,
    *,
    live: bool = False,
    fresh: bool = False,
    waitlist_days: int = 7,
    save: Callable[[], None] | None = None,
    sync_kwargs: dict | None = None,
    stop_after: str = "",
) -> PipelineResult:
    store = engine.store
    state = store.data.setdefault("pipeline", {})
    resumed = bool(state.get("run_id")) and not state.get("finished") and not fresh
    if not resumed:
        state.clear()
        state.update(
            {
                "run_id": f"run-{to_iso(engine.now)}",
                "started": to_iso(engine.now),
                "done": [],
                "finished": "",
                "live": live,
                "summary": {},
            }
        )
        engine._audit("pipeline.start", state["run_id"], live=live)
    else:
        engine._audit("pipeline.resume", state["run_id"], done=list(state["done"]))
    result = PipelineResult(state["run_id"], resumed)
    summary = state.setdefault("summary", {})

    def persist() -> None:
        if save:
            save()

    for step in STEPS:
        if step in state["done"]:
            continue
        if step == "sync":
            if engine.cfg.sources:
                synced = engine.sync(**(sync_kwargs or {}))
                summary["sync"] = {
                    "sources": {name: len(items) for name, items in synced.by_source.items()},
                    "errors": synced.errors,
                }
            else:
                summary["sync"] = {"sources": {}, "errors": {}, "note": "no sources configured"}
        elif step == "expire":
            summary["expire"] = [b["id"] for b in engine.expire_holds()]
        elif step == "waitlist":
            summary["waitlist"] = [b["id"] for b in engine.fill_waitlist(days=waitlist_days)]
        elif step == "send":
            report = engine.send_due(live=live, save=persist)
            summary["send"] = {
                "live": live,
                "sent": report.sent,
                "previewed": [m["id"] for m in report.previewed],
                "skipped": report.skipped,
                "failed": report.failed,
                "waiting_for_credentials": report.waiting,
            }
        elif step == "review":
            summary["review"] = {
                "attendance": [b["id"] for b in engine.attendance_review()],
                "stuck_messages": [m["id"] for m in engine.stuck_messages()],
            }
        state["done"].append(step)
        result.steps_run.append(step)
        persist()
        if stop_after == step:
            break
    if len(state["done"]) == len(STEPS):
        state["finished"] = to_iso(engine.now)
        engine._audit("pipeline.finish", state["run_id"])
        persist()
    result.summary = summary
    return result
