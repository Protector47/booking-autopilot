"""Command line interface.

Every command that changes state takes the state lock, saves on success, and
writes to the audit log. Nothing reaches a customer unless a send command or
the pipeline is run with ``--send``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .adapters.factory import channel_status
from .adapters.gcal import DEFAULT_TOKEN_FILE, GCalError, run_auth_flow
from .config import DEFAULT_CONFIG_NAME, Config, ConfigError, load_config
from .engine import BookingError, Engine
from .llm import LLMError, get_provider
from .messages import KINDS, MessageError, context, render, rewrite
from .pipeline import STEPS, run_pipeline
from .scaffold import write_scaffold
from .slots import SlotUnavailable
from .store import StateError, Store
from .timeutil import TimeError, humanize_local, parse_dt, utcnow

log = logging.getLogger("booking_autopilot")


def _customer_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--name", required=True, help="customer full name")
    parser.add_argument("--email", default="", help="customer email")
    parser.add_argument("--phone", default="", help="customer phone in E.164, e.g. +447700900123")
    parser.add_argument(
        "--sms-ok", action="store_true", help="customer agreed to SMS messages (required for SMS)"
    )
    parser.add_argument("--notes", default="", help="private notes, never sent to the customer")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="booking-autopilot",
        description="Appointment and booking automation on your own calendar and keys.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG_NAME, help="config YAML path")
    parser.add_argument(
        "--now", default="", help="pretend the current time is this ISO datetime (testing)"
    )
    parser.add_argument(
        "--provider",
        default="offline",
        help="LLM for copy rewrites: offline, auto, anthropic, openai",
    )
    parser.add_argument("--model", default=None, help="model name for the LLM provider")
    parser.add_argument("--actor", default=os.environ.get("USER", "cli"), help="name in audit log")
    parser.add_argument("--json", action="store_true", help="machine readable output")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="write a starter config and example files")
    p.add_argument("--dir", default=".", help="where to write")
    p.add_argument("--force", action="store_true", help="overwrite existing files")

    sub.add_parser("doctor", help="check config, credentials, and state")
    sub.add_parser("services", help="list services")
    sub.add_parser("sync", help="refresh busy time from calendar sources")

    p = sub.add_parser("slots", help="list free slots for a service")
    p.add_argument("service")
    p.add_argument("--from", dest="start_day", default="", help="first day, YYYY-MM-DD")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--limit", type=int, default=0)

    for name, text in (
        ("hold", "hold a slot while the customer decides"),
        ("book", "book and confirm"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("service")
        p.add_argument("start", help="start time, ISO; naive times are in the business zone")
        _customer_args(p)
        p.add_argument("--seats", type=int, default=1)
        p.add_argument(
            "--force", action="store_true", help="ignore opening hours and notice (never busy time)"
        )
        if name == "hold":
            p.add_argument("--notify", action="store_true", help="queue a hold message")
        else:
            p.add_argument("--no-notify", action="store_true", help="do not queue a confirmation")

    p = sub.add_parser("confirm", help="confirm a hold")
    p.add_argument("booking_id")
    p.add_argument("--no-notify", action="store_true")

    p = sub.add_parser("cancel", help="cancel a booking or hold and offer the slot to the waitlist")
    p.add_argument("booking_id")
    p.add_argument("--reason", default="")
    p.add_argument("--no-notify", action="store_true")
    p.add_argument("--no-fill", action="store_true", help="do not offer the slot to the waitlist")

    p = sub.add_parser("reschedule", help="move a booking")
    p.add_argument("booking_id")
    p.add_argument("start")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-notify", action="store_true")

    p = sub.add_parser("no-show", help="record a no show")
    p.add_argument("booking_id")
    p.add_argument("--notify", action="store_true", help="queue a 'we missed you' message")

    p = sub.add_parser("complete", help="record an attended appointment")
    p.add_argument("booking_id")

    p = sub.add_parser("list", help="list bookings")
    p.add_argument("--status", default="")
    p.add_argument("--day", default="", help="YYYY-MM-DD in the business zone")

    p = sub.add_parser("show", help="show one booking with its messages and history")
    p.add_argument("booking_id")

    wl = sub.add_parser("waitlist", help="manage the waitlist").add_subparsers(
        dest="wl_command", required=True
    )
    p = wl.add_parser("add")
    p.add_argument("service")
    _customer_args(p)
    p.add_argument("--earliest", default="")
    p.add_argument("--latest", default="")
    wl.add_parser("list")
    p = wl.add_parser("fill", help="offer open slots to waiting customers")
    p.add_argument("--days", type=int, default=7)
    p = wl.add_parser("remove")
    p.add_argument("entry_id")

    ob = sub.add_parser("outbox", help="review and send customer messages").add_subparsers(
        dest="ob_command", required=True
    )
    p = ob.add_parser("list")
    p.add_argument("--status", default="pending")
    p.add_argument("--due", action="store_true", help="only messages due now")
    p = ob.add_parser("show")
    p.add_argument("message_id")
    p = ob.add_parser("send", help="preview due messages; add --send to deliver")
    p.add_argument("--send", action="store_true", help="really send (default is a dry run)")
    p.add_argument("--channel", default="", choices=["", "email", "sms"])
    p.add_argument("--limit", type=int, default=0)
    p = ob.add_parser("resolve", help="settle a message stuck in 'sending'")
    p.add_argument("message_id")
    p.add_argument("--outcome", required=True, choices=["sent", "retry"])

    sub.add_parser("reminders", help="list scheduled reminders")

    p = sub.add_parser("preview", help="render a message for a booking without queueing it")
    p.add_argument("kind", choices=KINDS)
    p.add_argument("booking_id")

    p = sub.add_parser("pipeline", help="sync, expire, fill waitlist, send, review")
    p.add_argument("--send", action="store_true", help="really send due messages")
    p.add_argument("--fresh", action="store_true", help="start a new run instead of resuming")
    p.add_argument("--waitlist-days", type=int, default=7)
    p.add_argument("--stop-after", default="", choices=[""] + list(STEPS), help=argparse.SUPPRESS)

    p = sub.add_parser("audit", help="read the audit log")
    p.add_argument("--ref", default="")
    p.add_argument("--action", default="")
    p.add_argument("--limit", type=int, default=50)

    p = sub.add_parser("forget", help="redact a customer's details everywhere")
    p.add_argument("--email", default="")
    p.add_argument("--phone", default="")

    gc = sub.add_parser("gcal", help="Google Calendar free/busy setup").add_subparsers(
        dest="gc_command", required=True
    )
    p = gc.add_parser("auth", help="run the OAuth consent flow (needs the gcal extra)")
    p.add_argument("--client-secret", required=True)
    p.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    return parser


class App:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.now = parse_dt(args.now) if args.now else utcnow()
        self._cfg: Config | None = None

    @property
    def cfg(self) -> Config:
        if self._cfg is None:
            self._cfg = load_config(self.args.config)
        return self._cfg

    def store(self) -> Store:
        return Store(self.cfg.state_dir)

    def engine(self, store: Store) -> Engine:
        llm = None
        if self.args.provider != "offline":
            llm = get_provider(self.args.provider, self.args.model)
        return Engine(self.cfg, store, now=self.now, llm=llm, actor=self.args.actor)

    def when(self, value: str) -> datetime:
        return parse_dt(value, self.cfg.business.zone)

    def local(self, iso: str) -> str:
        day, clock = humanize_local(parse_dt(iso), self.cfg.business.zone)
        return f"{day} {clock}"

    def emit(self, payload: Any, text: str = "") -> None:
        if self.args.json:
            print(json.dumps(payload, indent=2, sort_keys=True, default=str))
        elif text:
            print(text)

    def booking_line(self, b: dict) -> str:
        return (
            f"{b['id']}  {b['status']:<9}  {self.local(b['start'])}  {b['service']}  "
            f"{b['customer']['name']}"
        )


def _customer(args: argparse.Namespace) -> dict:
    return {
        "name": args.name,
        "email": args.email,
        "phone": args.phone,
        "sms_ok": args.sms_ok,
        "notes": args.notes,
    }


def run(args: argparse.Namespace) -> int:
    app = App(args)
    cmd = args.command

    if cmd == "init":
        written = write_scaffold(Path(args.dir), force=args.force)
        for path in written:
            print(f"wrote {path}")
        if not written:
            print("nothing written, files exist (use --force to overwrite)")
        return 0

    if cmd == "gcal":
        path = run_auth_flow(args.client_secret, args.token_file)
        print(f"saved Google token to {path}")
        return 0

    if cmd == "doctor":
        return doctor(app)

    if cmd == "services":
        rows = []
        for service in app.cfg.services.values():
            rows.append(
                {
                    "id": service.id,
                    "name": service.name,
                    "minutes": int(service.duration.total_seconds() // 60),
                    "capacity": service.capacity,
                    "price": service.price,
                }
            )
        app.emit(
            rows,
            "\n".join(
                f"{r['id']:<22} {r['minutes']:>4} min  x{r['capacity']}  {r['price']}  {r['name']}"
                for r in rows
            ),
        )
        return 0

    read_only = {"slots", "list", "show", "reminders", "preview", "audit"}
    if (
        cmd in read_only
        or (cmd == "waitlist" and args.wl_command == "list")
        or (cmd == "outbox" and args.ob_command in ("list", "show"))
        or (cmd == "outbox" and args.ob_command == "send" and not args.send)
    ):
        store = app.store().load()
        return read_command(app, app.engine(store), store)

    store = app.store()
    with store.locked():
        engine = app.engine(store)
        code = write_command(app, engine, store)
        store.save()
    return code


def read_command(app: App, engine: Engine, store: Store) -> int:
    args, cmd = app.args, app.args.command
    if cmd == "slots":
        start_day = date.fromisoformat(args.start_day) if args.start_day else None
        found = engine.slots(args.service, start_day=start_day, days=args.days, limit=args.limit)
        rows = [slot.to_dict(app.cfg) for slot in found]
        text = "\n".join(
            f"{r['local']}  ({r['seats_left']} left)" if r["seats_left"] > 1 else r["local"]
            for r in rows
        )
        app.emit(rows, text or "no free slots in that range")
        return 0
    if cmd == "list":
        items = sorted(store.bookings.values(), key=lambda b: b["start"])
        if args.status:
            items = [b for b in items if b["status"] == args.status]
        if args.day:
            day = date.fromisoformat(args.day)
            zone = app.cfg.business.zone
            items = [b for b in items if parse_dt(b["start"]).astimezone(zone).date() == day]
        app.emit(items, "\n".join(app.booking_line(b) for b in items) or "no bookings")
        return 0
    if cmd == "show":
        booking = engine.get(args.booking_id)
        messages = [m for m in store.outbox.values() if m["booking_id"] == booking["id"]]
        payload = {"booking": booking, "messages": messages}
        lines = [app.booking_line(booking)]
        customer = booking["customer"]
        lines.append(f"  customer: {customer['name']} {customer['email']} {customer['phone']}")
        for event in booking.get("history", []):
            lines.append(f"  {event['at']}  {event['event']}  by {event['actor']}")
        for m in sorted(messages, key=lambda m: m["due"]):
            lines.append(
                f"  {m['id']} {m['kind']:<14} {m['channel']:<5} {m['status']:<9} due {m['due']}"
            )
        app.emit(payload, "\n".join(lines))
        return 0
    if cmd == "reminders":
        items = sorted(
            (
                m
                for m in store.outbox.values()
                if m["kind"] == "reminder" and m["status"] == "pending"
            ),
            key=lambda m: m["due"],
        )
        app.emit(
            items,
            "\n".join(
                f"{m['id']}  {m['booking_id']}  {m['label']:<8} {m['channel']:<5} "
                f"due {app.local(m['due'])}"
                for m in items
            )
            or "no reminders scheduled",
        )
        return 0
    if cmd == "preview":
        booking = engine.get(args.booking_id)
        values = context(app.cfg, booking, due=engine.now)
        rendered = rewrite(app.cfg, render(app.cfg, args.kind, values), values, engine.llm)
        app.emit(
            rendered.to_dict(),
            f"Subject: {rendered.subject}\n\n{rendered.email}\n\n"
            f"--- sms ({len(rendered.sms)} chars)\n{rendered.sms}",
        )
        return 0
    if cmd == "audit":
        entries = store.read_audit(ref=args.ref, action=args.action, limit=args.limit)
        app.emit(
            entries,
            "\n".join(
                f"{e['at']}  {e['actor']:<10} {e['action']:<22} {e['ref']}"
                + ("  (dry run)" if e.get("dry_run") else "")
                for e in entries
            )
            or "audit log is empty",
        )
        return 0
    if cmd == "waitlist":
        items = sorted(store.waitlist.values(), key=lambda e: e["created"])
        app.emit(
            items,
            "\n".join(
                f"{e['id']}  {e['status']:<8} {e['service']}  {e['customer']['name']}"
                for e in items
            )
            or "waitlist is empty",
        )
        return 0
    if cmd == "outbox" and args.ob_command == "list":
        items = sorted(store.outbox.values(), key=lambda m: (m["due"], m["id"]))
        if args.status != "all":
            items = [m for m in items if m["status"] == args.status]
        if args.due:
            items = [m for m in items if parse_dt(m["due"]) <= engine.now]
        app.emit(
            items,
            "\n".join(
                f"{m['id']}  {m['status']:<9} {m['kind']:<14} {m['channel']:<5} "
                f"due {app.local(m['due'])}  to {m['to']}"
                for m in items
            )
            or "outbox is empty",
        )
        return 0
    if cmd == "outbox" and args.ob_command == "show":
        message = store.outbox.get(args.message_id)
        if message is None:
            raise BookingError(f"no message '{args.message_id}'")
        text = f"To: {message['to']} ({message['channel']})\n"
        if message["subject"]:
            text += f"Subject: {message['subject']}\n"
        text += f"\n{message['body']}"
        app.emit(message, text)
        return 0
    if cmd == "outbox" and args.ob_command == "send":
        report = engine.send_due(live=False, channel=args.channel, limit=args.limit)
        print_send_report(app, report, live=False)
        return 0
    raise BookingError(f"unhandled command {cmd}")


def print_send_report(app: App, report, live: bool) -> None:
    payload = {
        "live": live,
        "sent": report.sent,
        "previewed": [m["id"] for m in report.previewed],
        "skipped": report.skipped,
        "failed": report.failed,
        "waiting_for_credentials": report.waiting,
    }
    if app.args.json:
        app.emit(payload)
        return
    if not live:
        print("DRY RUN: nothing was sent. Add --send to deliver.")
        for message in report.previewed:
            print(
                f"\n=== {message['id']} {message['kind']} via {message['channel']} "
                f"to {message['to']}"
            )
            if message["subject"]:
                print(f"Subject: {message['subject']}")
            print(message["body"])
    print(
        f"\nsent {len(report.sent)}, previewed {len(report.previewed)}, "
        f"skipped {len(report.skipped)}, failed {len(report.failed)}, "
        f"waiting for credentials {len(report.waiting)}"
    )
    for mid, why in {**report.skipped, **report.failed, **report.waiting}.items():
        print(f"  {mid}: {why}")


def write_command(app: App, engine: Engine, store: Store) -> int:
    args, cmd = app.args, app.args.command
    if cmd == "sync":
        result = engine.sync()
        counts = {name: len(items) for name, items in result.by_source.items()}
        app.emit(
            {"sources": counts, "errors": result.errors},
            "\n".join(
                [f"{name}: {count} busy periods" for name, count in counts.items()]
                + [
                    f"{name}: FAILED {err} (kept last good data)"
                    for name, err in result.errors.items()
                ]
            )
            or "no calendar sources configured",
        )
        return 1 if result.errors else 0
    if cmd in ("hold", "book"):
        start = app.when(args.start)
        if cmd == "hold":
            booking = engine.hold(
                args.service,
                start,
                _customer(args),
                seats=args.seats,
                force=args.force,
                notify=args.notify,
            )
            note = f"held until {app.local(booking['hold_expires'])}"
        else:
            booking = engine.book(
                args.service,
                start,
                _customer(args),
                seats=args.seats,
                force=args.force,
                notify=not args.no_notify,
            )
            note = "confirmed"
        app.emit(booking, f"{booking['id']} {note}: {app.local(booking['start'])}")
        return 0
    if cmd == "confirm":
        booking = engine.confirm(args.booking_id, notify=not args.no_notify)
        app.emit(booking, f"{booking['id']} confirmed for {app.local(booking['start'])}")
        return 0
    if cmd == "cancel":
        booking, offers = engine.cancel(
            args.booking_id, reason=args.reason, notify=not args.no_notify, fill=not args.no_fill
        )
        lines = [f"{booking['id']} cancelled"]
        lines += [f"offered to waitlist: {o['id']} ({o['customer']['name']})" for o in offers]
        app.emit({"booking": booking, "offers": offers}, "\n".join(lines))
        return 0
    if cmd == "reschedule":
        booking, offers = engine.reschedule(
            args.booking_id, app.when(args.start), force=args.force, notify=not args.no_notify
        )
        lines = [f"{booking['id']} moved to {app.local(booking['start'])}"]
        lines += [f"old slot offered to waitlist: {o['id']}" for o in offers]
        app.emit({"booking": booking, "offers": offers}, "\n".join(lines))
        return 0
    if cmd == "no-show":
        booking = engine.mark_no_show(args.booking_id, notify=args.notify)
        app.emit(booking, f"{booking['id']} marked no show")
        return 0
    if cmd == "complete":
        booking = engine.complete(args.booking_id)
        app.emit(booking, f"{booking['id']} completed")
        return 0
    if cmd == "waitlist":
        if args.wl_command == "add":
            entry = engine.waitlist_add(
                args.service,
                _customer(args),
                earliest=app.when(args.earliest) if args.earliest else None,
                latest=app.when(args.latest) if args.latest else None,
                notes=args.notes,
            )
            app.emit(entry, f"{entry['id']} added to the {entry['service']} waitlist")
        elif args.wl_command == "fill":
            offers = engine.fill_waitlist(days=args.days)
            app.emit(
                offers,
                "\n".join(
                    f"{o['id']} held for {o['customer']['name']} at {app.local(o['start'])}"
                    for o in offers
                )
                or "no matching slots",
            )
        else:
            entry = engine.waitlist_remove(args.entry_id)
            app.emit(entry, f"{entry['id']} removed")
        return 0
    if cmd == "outbox":
        if args.ob_command == "resolve":
            message = engine.resolve_stuck(args.message_id, args.outcome)
            app.emit(message, f"{message['id']} is now {message['status']}")
            return 0
        report = engine.send_due(live=True, channel=args.channel, limit=args.limit, save=store.save)
        print_send_report(app, report, live=True)
        return 1 if report.failed else 0
    if cmd == "pipeline":
        result = run_pipeline(
            engine,
            live=args.send,
            fresh=args.fresh,
            waitlist_days=args.waitlist_days,
            save=store.save,
            stop_after=args.stop_after,
        )
        payload = {
            "run_id": result.run_id,
            "resumed": result.resumed,
            "steps_run": result.steps_run,
            "summary": result.summary,
        }
        if app.args.json:
            app.emit(payload)
        else:
            print(
                f"{result.run_id} {'resumed' if result.resumed else 'started'}; "
                f"ran {', '.join(result.steps_run) or 'nothing'}"
            )
            print(json.dumps(result.summary, indent=2, sort_keys=True))
            if not args.send:
                print("DRY RUN: no messages were sent. Add --send to deliver due messages.")
        return 0
    if cmd == "forget":
        count = engine.forget(email=args.email, phone=args.phone)
        app.emit({"redacted": count}, f"redacted {count} records")
        return 0
    raise BookingError(f"unhandled command {cmd}")


def doctor(app: App) -> int:
    problems = 0
    try:
        cfg = app.cfg
    except ConfigError as exc:
        print(f"config: FAIL {exc}")
        return 1
    print(f"config: ok ({len(cfg.services)} services, zone {cfg.business.timezone})")
    print(f"state: {cfg.state_dir}")
    try:
        Store(cfg.state_dir).load()
        print("state file: ok")
    except StateError as exc:
        print(f"state file: FAIL {exc}")
        problems += 1
    for channel, status in channel_status().items():
        wanted = channel in cfg.channels
        print(f"{channel}: {status}{'' if wanted else ' (not enabled in messaging.channels)'}")
    for source in cfg.sources:
        if source.type == "gcal":
            token = Path(source.token_file or DEFAULT_TOKEN_FILE).expanduser()
            ok = token.exists() or bool(os.environ.get("GOOGLE_ACCESS_TOKEN"))
            print(f"gcal {source.name}: {'token found' if ok else 'no token, run gcal auth'}")
            problems += 0 if ok else 1
        elif source.path:
            path = cfg.resolve(source.path)
            print(
                f"{source.type} {source.name}: {'ok' if path.exists() else 'missing ' + str(path)}"
            )
            problems += 0 if path.exists() else 1
        else:
            print(f"{source.type} {source.name}: url configured (checked on sync)")
    llm = (
        "anthropic"
        if os.environ.get("ANTHROPIC_API_KEY")
        else ("openai" if os.environ.get("OPENAI_API_KEY") else "offline templates")
    )
    print(f"llm: {llm}{'' if cfg.llm_rewrite else ' (llm_rewrite is off)'}")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s %(message)s"
    )
    try:
        return run(args)
    except (
        ConfigError,
        BookingError,
        SlotUnavailable,
        StateError,
        TimeError,
        MessageError,
        LLMError,
        GCalError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
