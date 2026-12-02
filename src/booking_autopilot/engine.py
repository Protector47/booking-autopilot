"""Booking lifecycle: holds, bookings, reminders, waitlist, and the outbox.

Every state change goes through this module, is validated against the slot
rules, and writes an audit entry. Messages are never sent from here. They are
queued in the outbox, where an operator can read them, and leave only through
``send_due`` with ``live=True``.

Booking states::

    hold ──confirm──> confirmed ──complete──> completed
     │                   │ │
     │                   │ └──no_show──> no_show
     └──expire/cancel──> cancelled / expired <──cancel──┘
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from . import busy as busy_mod
from .adapters.base import DeliveryError, NotConfigured
from .adapters.factory import NotifierRegistry
from .config import Config
from .ics import build_invite
from .llm import LLMProvider
from .messages import context, render, rewrite
from .slots import Slot, SlotUnavailable, find_slots, is_active, validate_start
from .store import Store
from .timeutil import Interval, format_duration, humanize_local, parse_dt, to_iso, utcnow

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+[1-9]\d{6,14}$")
MAX_ATTEMPTS = 3
NO_SHOW_GRACE = timedelta(minutes=30)


class BookingError(ValueError):
    """Raised for an invalid booking operation."""


@dataclass
class SendReport:
    sent: list[str] = field(default_factory=list)
    previewed: list[dict] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    waiting: dict[str, str] = field(default_factory=dict)


def normalize_customer(raw: dict[str, Any]) -> dict[str, Any]:
    name = str(raw.get("name") or "").strip()
    email = str(raw.get("email") or "").strip().lower()
    phone = re.sub(r"[\s().-]", "", str(raw.get("phone") or ""))
    if not name:
        raise BookingError("customer name is required")
    if email and not EMAIL_RE.match(email):
        raise BookingError(f"'{email}' does not look like an email address")
    if phone and not PHONE_RE.match(phone):
        raise BookingError(f"phone '{phone}' must be E.164, for example +447700900123")
    if not email and not phone:
        raise BookingError("give the customer an email or a phone number")
    return {
        "name": name,
        "email": email,
        "phone": phone,
        "sms_ok": bool(raw.get("sms_ok")) and bool(phone),
        "notes": str(raw.get("notes") or ""),
    }


class Engine:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        *,
        now: datetime | None = None,
        llm: LLMProvider | None = None,
        actor: str = "cli",
        notifiers: NotifierRegistry | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.now = now or utcnow()
        self.llm = llm
        self.actor = actor
        self.notifiers = notifiers or NotifierRegistry()

    # audit -------------------------------------------------------------

    def _audit(self, action: str, ref: str = "", dry_run: bool = False, **details: Any) -> None:
        self.store.audit(
            action, actor=self.actor, ref=ref, details=details, at=self.now, dry_run=dry_run
        )

    def _history(self, booking: dict, event: str, **details: Any) -> None:
        booking.setdefault("history", []).append(
            {"at": to_iso(self.now), "event": event, "actor": self.actor, **details}
        )

    # calendar ----------------------------------------------------------

    def busy(self) -> list[Interval]:
        return busy_mod.cached_intervals(self.store.data.get("busy_cache") or {})

    def sync(self, *, session: Any = None, gcal_factory: Any = None) -> busy_mod.SyncResult:
        window = Interval(
            self.now - timedelta(days=1),
            self.now + self.cfg.availability.max_advance + timedelta(days=1),
        )
        result = busy_mod.collect_busy(
            self.cfg, window, session=session, gcal_factory=gcal_factory, now=self.now
        )
        self.store.data["busy_cache"] = busy_mod.merge_into_cache(
            self.store.data.get("busy_cache") or {}, result, window, self.now
        )
        self._audit(
            "calendar.sync",
            sources={name: len(items) for name, items in result.by_source.items()},
            errors=result.errors,
        )
        return result

    # slots -------------------------------------------------------------

    def slots(
        self, service_id: str, *, start_day: date | None = None, days: int = 7, limit: int = 0
    ) -> list[Slot]:
        service = self.cfg.service(service_id)
        first = start_day or self.now.astimezone(self.cfg.business.zone).date()
        return find_slots(
            self.cfg,
            service,
            start_day=first,
            days=days,
            busy=self.busy(),
            bookings=self.store.bookings,
            now=self.now,
            limit=limit,
        )

    # bookings ----------------------------------------------------------

    def get(self, booking_id: str) -> dict:
        try:
            return self.store.bookings[booking_id]
        except KeyError as exc:
            raise BookingError(f"no booking '{booking_id}'") from exc

    def _new_booking(
        self,
        service_id: str,
        start: datetime,
        customer: dict,
        *,
        status: str,
        seats: int,
        source: str,
        force: bool,
        hold_ttl: timedelta | None = None,
        waitlist_id: str = "",
    ) -> dict:
        service = self.cfg.service(service_id)
        if seats < 1:
            raise BookingError("seats must be at least 1")
        if seats > service.capacity:
            raise BookingError(f"{service.name} has {service.capacity} seats per slot")
        left = validate_start(
            self.cfg, service, start, self.busy(), self.store.bookings, self.now, force=force
        )
        if seats > left:
            raise BookingError(f"only {left} seats left at that time")
        booking_id = self.store.next_id("BK")
        booking = {
            "id": booking_id,
            "service": service.id,
            "start": to_iso(start),
            "end": to_iso(start + service.duration),
            "status": status,
            "seats": seats,
            "customer": normalize_customer(customer),
            "source": source,
            "sequence": 0,
            "created": to_iso(self.now),
            "hold_expires": to_iso(self.now + (hold_ttl or self.cfg.hold_ttl))
            if status == "hold"
            else "",
            "waitlist_id": waitlist_id,
            "forced": force,
            "history": [],
        }
        self.store.bookings[booking_id] = booking
        self._history(booking, "created", status=status, forced=force)
        self._audit(
            f"booking.{'hold' if status == 'hold' else 'create'}",
            booking_id,
            service=service.id,
            start=booking["start"],
            source=source,
            forced=force,
        )
        return booking

    def hold(
        self,
        service_id: str,
        start: datetime,
        customer: dict,
        *,
        seats: int = 1,
        force: bool = False,
        notify: bool = False,
    ) -> dict:
        booking = self._new_booking(
            service_id, start, customer, status="hold", seats=seats, source="manual", force=force
        )
        if notify:
            self.queue(booking, "hold")
        return booking

    def book(
        self,
        service_id: str,
        start: datetime,
        customer: dict,
        *,
        seats: int = 1,
        force: bool = False,
        notify: bool = True,
    ) -> dict:
        booking = self._new_booking(
            service_id,
            start,
            customer,
            status="confirmed",
            seats=seats,
            source="manual",
            force=force,
        )
        self._after_confirm(booking, notify)
        return booking

    def confirm(self, booking_id: str, *, notify: bool = True) -> dict:
        booking = self.get(booking_id)
        if booking["status"] != "hold":
            raise BookingError(f"{booking_id} is {booking['status']}, only holds can be confirmed")
        if not is_active(booking, self.now):
            service = self.cfg.service(booking["service"])
            validate_start(
                self.cfg,
                service,
                parse_dt(booking["start"]),
                self.busy(),
                self.store.bookings,
                self.now,
                ignore=booking_id,
                force=booking.get("forced", False),
            )
        booking["status"] = "confirmed"
        booking["hold_expires"] = ""
        self._history(booking, "confirmed")
        self._audit("booking.confirm", booking_id)
        self._cancel_pending(booking_id, kinds=("hold", "waitlist_offer"))
        if booking.get("waitlist_id") in self.store.waitlist:
            entry = self.store.waitlist[booking["waitlist_id"]]
            entry["status"] = "booked"
            entry["booking_id"] = booking_id
            self._audit("waitlist.booked", entry["id"], booking=booking_id)
        self._after_confirm(booking, notify)
        return booking

    def _after_confirm(self, booking: dict, notify: bool) -> None:
        if notify:
            self.queue(booking, "confirmation", attach_invite=True)
        self.schedule_reminders(booking)

    def cancel(
        self, booking_id: str, *, reason: str = "", notify: bool = True, fill: bool = True
    ) -> tuple[dict, list[dict]]:
        booking = self.get(booking_id)
        if booking["status"] not in ("hold", "confirmed"):
            raise BookingError(f"{booking_id} is already {booking['status']}")
        was_confirmed = booking["status"] == "confirmed"
        booking["status"] = "cancelled"
        booking["cancel_reason"] = reason
        self._history(booking, "cancelled", reason=reason)
        self._audit("booking.cancel", booking_id, reason=reason)
        self._cancel_pending(booking_id)
        if booking.get("waitlist_id") in self.store.waitlist:
            self._release_waitlist(booking, outcome="declined")
        if notify and was_confirmed:
            self.queue(booking, "cancellation", attach_invite=True, cancelled_invite=True)
        offers = []
        if fill and parse_dt(booking["start"]) > self.now:
            offers = self.fill_slot(booking["service"], parse_dt(booking["start"]))
        return booking, offers

    def reschedule(
        self, booking_id: str, new_start: datetime, *, force: bool = False, notify: bool = True
    ) -> tuple[dict, list[dict]]:
        booking = self.get(booking_id)
        if booking["status"] not in ("hold", "confirmed"):
            raise BookingError(f"{booking_id} is {booking['status']} and cannot be moved")
        service = self.cfg.service(booking["service"])
        validate_start(
            self.cfg,
            service,
            new_start,
            self.busy(),
            self.store.bookings,
            self.now,
            ignore=booking_id,
            force=force,
        )
        old_start = parse_dt(booking["start"])
        old_day, old_clock = humanize_local(old_start, self.cfg.business.zone)
        booking["start"] = to_iso(new_start)
        booking["end"] = to_iso(new_start + service.duration)
        booking["sequence"] = int(booking.get("sequence", 0)) + 1
        self._history(booking, "rescheduled", previous=to_iso(old_start), forced=force)
        self._audit(
            "booking.reschedule", booking_id, previous=to_iso(old_start), start=booking["start"]
        )
        self._cancel_pending(booking_id)
        if booking["status"] == "confirmed":
            if notify:
                self.queue(
                    booking,
                    "reschedule",
                    attach_invite=True,
                    extra={"previous_when": f"{old_day} at {old_clock}"},
                )
            self.schedule_reminders(booking)
        offers = []
        if old_start > self.now:
            offers = self.fill_slot(booking["service"], old_start)
        return booking, offers

    def mark_no_show(self, booking_id: str, *, notify: bool = False) -> dict:
        booking = self.get(booking_id)
        if booking["status"] != "confirmed":
            raise BookingError(f"{booking_id} is {booking['status']}, not confirmed")
        if parse_dt(booking["start"]) > self.now:
            raise BookingError("cannot mark a no show before the appointment starts")
        booking["status"] = "no_show"
        self._history(booking, "no_show")
        self._audit("booking.no_show", booking_id)
        self._cancel_pending(booking_id)
        if notify:
            self.queue(booking, "no_show")
        return booking

    def complete(self, booking_id: str) -> dict:
        booking = self.get(booking_id)
        if booking["status"] != "confirmed":
            raise BookingError(f"{booking_id} is {booking['status']}, not confirmed")
        booking["status"] = "completed"
        self._history(booking, "completed")
        self._audit("booking.complete", booking_id)
        self._cancel_pending(booking_id)
        return booking

    def expire_holds(self) -> list[dict]:
        expired = []
        for booking in list(self.store.bookings.values()):
            if booking["status"] != "hold" or not booking.get("hold_expires"):
                continue
            if parse_dt(booking["hold_expires"]) > self.now:
                continue
            booking["status"] = "expired"
            self._history(booking, "expired")
            self._audit("booking.expire", booking["id"])
            self._cancel_pending(booking["id"])
            expired.append(booking)
            if booking.get("waitlist_id") in self.store.waitlist:
                self._release_waitlist(booking, outcome="expired")
                if parse_dt(booking["start"]) > self.now:
                    self.fill_slot(booking["service"], parse_dt(booking["start"]))
        return expired

    def attendance_review(self) -> list[dict]:
        """Confirmed bookings that ended a while ago and still need an outcome."""
        due = []
        for booking in self.store.bookings.values():
            if booking["status"] == "confirmed" and (
                parse_dt(booking["end"]) + NO_SHOW_GRACE <= self.now
            ):
                due.append(booking)
        return sorted(due, key=lambda item: item["start"])

    # waitlist ----------------------------------------------------------

    def waitlist_add(
        self,
        service_id: str,
        customer: dict,
        *,
        earliest: datetime | None = None,
        latest: datetime | None = None,
        notes: str = "",
    ) -> dict:
        service = self.cfg.service(service_id)
        if earliest and latest and latest <= earliest:
            raise BookingError("latest must be after earliest")
        entry_id = self.store.next_id("WL")
        entry = {
            "id": entry_id,
            "service": service.id,
            "customer": normalize_customer(customer),
            "earliest": to_iso(earliest) if earliest else "",
            "latest": to_iso(latest) if latest else "",
            "notes": notes,
            "status": "waiting",
            "created": to_iso(self.now),
            "offered_slots": [],
            "booking_id": "",
        }
        self.store.waitlist[entry_id] = entry
        self._audit("waitlist.add", entry_id, service=service.id)
        return entry

    def waitlist_remove(self, entry_id: str) -> dict:
        entry = self.store.waitlist.get(entry_id)
        if entry is None:
            raise BookingError(f"no waitlist entry '{entry_id}'")
        entry["status"] = "removed"
        self._audit("waitlist.remove", entry_id)
        return entry

    def _matches(self, entry: dict, service_id: str, start: datetime) -> bool:
        if entry["status"] != "waiting" or entry["service"] != service_id:
            return False
        if to_iso(start) in entry.get("offered_slots", []):
            return False
        if entry.get("earliest") and start < parse_dt(entry["earliest"]):
            return False
        if entry.get("latest") and start > parse_dt(entry["latest"]):
            return False
        return True

    def fill_slot(self, service_id: str, start: datetime) -> list[dict]:
        """Offer a freed slot to waitlisted customers, first come first served.

        Creates a hold for each seat that can be filled and queues an offer
        message. Holds expire after ``waitlist.offer_ttl`` and the slot moves to
        the next person. Nothing is sent until the outbox is sent.
        """
        offers: list[dict] = []
        candidates = sorted(
            (e for e in self.store.waitlist.values() if self._matches(e, service_id, start)),
            key=lambda item: item["created"],
        )
        for entry in candidates:
            try:
                booking = self._new_booking(
                    service_id,
                    start,
                    entry["customer"],
                    status="hold",
                    seats=1,
                    source="waitlist",
                    force=False,
                    hold_ttl=self.cfg.waitlist_offer_ttl,
                    waitlist_id=entry["id"],
                )
            except (SlotUnavailable, BookingError):
                break
            entry["status"] = "offered"
            entry["booking_id"] = booking["id"]
            entry.setdefault("offered_slots", []).append(to_iso(start))
            self._audit("waitlist.offer", entry["id"], booking=booking["id"], start=to_iso(start))
            self.queue(booking, "waitlist_offer")
            offers.append(booking)
        return offers

    def fill_waitlist(self, days: int = 7) -> list[dict]:
        offers: list[dict] = []
        services = {e["service"] for e in self.store.waitlist.values() if e["status"] == "waiting"}
        for service_id in sorted(services):
            if service_id not in self.cfg.services:
                continue
            for slot in self.slots(service_id, days=days):
                if not any(
                    self._matches(e, service_id, slot.start) for e in self.store.waitlist.values()
                ):
                    continue
                offers.extend(self.fill_slot(service_id, slot.start))
        return offers

    def _release_waitlist(self, booking: dict, outcome: str) -> None:
        entry = self.store.waitlist[booking["waitlist_id"]]
        if entry["status"] == "offered" and entry.get("booking_id") == booking["id"]:
            entry["status"] = "waiting"
            entry["booking_id"] = ""
            entry.setdefault("history", []).append(
                {"at": to_iso(self.now), "offer": booking["id"], "outcome": outcome}
            )
            self._audit(f"waitlist.offer_{outcome}", entry["id"], booking=booking["id"])

    # outbox ------------------------------------------------------------

    def _channels_for(self, customer: dict) -> list[tuple[str, str]]:
        out = []
        for channel in self.cfg.channels:
            if channel == "email" and customer.get("email"):
                out.append(("email", customer["email"]))
            if channel == "sms" and customer.get("phone") and customer.get("sms_ok"):
                out.append(("sms", customer["phone"]))
        return out

    def queue(
        self,
        booking: dict,
        kind: str,
        *,
        due: datetime | None = None,
        label: str = "",
        attach_invite: bool = False,
        cancelled_invite: bool = False,
        extra: dict | None = None,
    ) -> list[dict]:
        due = due or self.now
        values = context(self.cfg, booking, due=due, extra=extra)
        rendered = rewrite(self.cfg, render(self.cfg, kind, values), values, self.llm)
        created = []
        for channel, address in self._channels_for(booking["customer"]):
            key = f"{booking['id']}:{kind}:{label}:{booking.get('sequence', 0)}:{channel}"
            if any(
                m.get("dedupe") == key and m["status"] in ("pending", "sending", "sent")
                for m in self.store.outbox.values()
            ):
                continue
            message_id = self.store.next_id("MSG")
            message = {
                "id": message_id,
                "dedupe": key,
                "booking_id": booking["id"],
                "kind": kind,
                "label": label,
                "channel": channel,
                "to": address,
                "subject": rendered.subject if channel == "email" else "",
                "body": rendered.email if channel == "email" else rendered.sms,
                "rewritten": rendered.rewritten,
                "due": to_iso(due),
                "status": "pending",
                "attempts": 0,
                "created": to_iso(self.now),
                "booking_start": booking["start"],
                "booking_sequence": booking.get("sequence", 0),
                "last_error": "",
            }
            if attach_invite and channel == "email":
                service = self.cfg.service(booking["service"])
                message["attachment"] = {
                    "filename": f"{booking['id']}.ics",
                    "method": "CANCEL" if cancelled_invite else "REQUEST",
                    "content": build_invite(
                        uid=f"{booking['id']}@booking-autopilot",
                        start=parse_dt(booking["start"]),
                        end=parse_dt(booking["end"]),
                        summary=f"{service.name} with {self.cfg.business.name}",
                        location=service.location or self.cfg.business.location,
                        description=f"Reference {booking['id']}",
                        organizer_email=self.cfg.business.email,
                        stamp=self.now,
                        sequence=int(booking.get("sequence", 0)),
                        method="REQUEST",
                        cancelled=cancelled_invite,
                    ),
                }
            self.store.outbox[message_id] = message
            self._audit("outbox.queue", message_id, booking=booking["id"], kind=kind)
            created.append(message)
        return created

    def schedule_reminders(self, booking: dict) -> list[dict]:
        start = parse_dt(booking["start"])
        created = []
        for offset in self.cfg.reminder_offsets:
            due = start - offset
            if due <= self.now:
                continue
            label = f"T-{format_duration(offset)}"
            created += self.queue(booking, "reminder", due=due, label=label)
        return created

    def _cancel_pending(self, booking_id: str, kinds: tuple[str, ...] = ()) -> None:
        for message in self.store.outbox.values():
            if message["booking_id"] != booking_id or message["status"] != "pending":
                continue
            if kinds and message["kind"] not in kinds:
                continue
            message["status"] = "cancelled"
            self._audit("outbox.cancel", message["id"], booking=booking_id)

    def _stale_reason(self, message: dict) -> str:
        booking = self.store.bookings.get(message["booking_id"])
        if booking is None:
            return "booking no longer exists"
        if message.get("booking_sequence", 0) != booking.get("sequence", 0):
            return "booking was rescheduled after this was queued"
        kind = message["kind"]
        if kind in ("confirmation", "reminder", "reschedule") and booking["status"] != "confirmed":
            return f"booking is {booking['status']}"
        if kind in ("hold", "waitlist_offer") and booking["status"] != "hold":
            return f"booking is {booking['status']}"
        if (
            kind in ("reminder", "hold", "waitlist_offer")
            and parse_dt(booking["start"]) <= self.now
        ):
            return "appointment already started"
        return ""

    def due_messages(self, channel: str = "") -> list[dict]:
        items = [
            m
            for m in self.store.outbox.values()
            if m["status"] == "pending"
            and parse_dt(m["due"]) <= self.now
            and (not channel or m["channel"] == channel)
        ]
        return sorted(items, key=lambda m: (m["due"], m["id"]))

    def send_due(
        self, *, live: bool = False, channel: str = "", limit: int = 0, save: Any = None
    ) -> SendReport:
        """Send or preview due messages.

        Live sends are at most once: an entry is marked ``sending`` and saved
        before the provider call. If the process dies mid send, the entry stays
        ``sending`` and is listed for a human to check instead of being resent.
        """
        report = SendReport()
        for message in self.due_messages(channel):
            if limit and len(report.sent) + len(report.previewed) >= limit:
                break
            reason = self._stale_reason(message)
            if reason:
                if live:
                    message["status"] = "skipped"
                    message["last_error"] = reason
                    self._audit("outbox.skip", message["id"], reason=reason)
                report.skipped[message["id"]] = reason
                continue
            if not live:
                report.previewed.append(message)
                self._audit(
                    "outbox.preview", message["id"], dry_run=True, channel=message["channel"]
                )
                continue
            try:
                notifier = self.notifiers.get(message["channel"])
            except NotConfigured as exc:
                message["last_error"] = str(exc)
                report.waiting[message["id"]] = str(exc)
                continue
            message["status"] = "sending"
            message["attempts"] = int(message.get("attempts", 0)) + 1
            if save:
                save()
            try:
                delivery = notifier.send(message)
            except DeliveryError as exc:
                message["last_error"] = str(exc)
                message["status"] = "failed" if message["attempts"] >= MAX_ATTEMPTS else "pending"
                self._audit(
                    "outbox.error", message["id"], error=str(exc), attempts=message["attempts"]
                )
                report.failed[message["id"]] = str(exc)
            else:
                message["status"] = "sent"
                message["sent_at"] = to_iso(self.now)
                message["provider"] = delivery.provider
                message["provider_id"] = delivery.provider_id
                message["last_error"] = ""
                self._audit(
                    "outbox.send",
                    message["id"],
                    channel=delivery.channel,
                    provider=delivery.provider,
                )
                report.sent.append(message["id"])
            if save:
                save()
        return report

    def stuck_messages(self) -> list[dict]:
        return [m for m in self.store.outbox.values() if m["status"] == "sending"]

    def resolve_stuck(self, message_id: str, outcome: str) -> dict:
        message = self.store.outbox.get(message_id)
        if message is None or message["status"] != "sending":
            raise BookingError(f"{message_id} is not stuck in sending")
        if outcome not in ("sent", "retry"):
            raise BookingError("outcome must be 'sent' or 'retry'")
        message["status"] = "sent" if outcome == "sent" else "pending"
        self._audit("outbox.resolve", message_id, outcome=outcome)
        return message

    # privacy -----------------------------------------------------------

    def forget(self, *, email: str = "", phone: str = "") -> int:
        """Redact a customer's contact details everywhere. Returns records touched."""
        email = email.strip().lower()
        phone = re.sub(r"[\s().-]", "", phone)
        if not email and not phone:
            raise BookingError("give an email or phone to forget")
        touched = 0

        def hit(customer: dict) -> bool:
            return bool(
                (email and customer.get("email") == email)
                or (phone and customer.get("phone") == phone)
            )

        redacted = {"name": "redacted", "email": "", "phone": "", "sms_ok": False, "notes": ""}
        addresses = {value for value in (email, phone) if value}
        booking_ids: set[str] = set()
        for record in list(self.store.bookings.values()) + list(self.store.waitlist.values()):
            customer = record.get("customer") or {}
            if hit(customer):
                addresses.update(v for v in (customer.get("email"), customer.get("phone")) if v)
                if record["id"].startswith("BK-"):
                    booking_ids.add(record["id"])
                record["customer"] = dict(redacted)
                touched += 1
        for message in self.store.outbox.values():
            if message["booking_id"] in booking_ids or message["to"] in addresses:
                if message["status"] == "pending":
                    message["status"] = "cancelled"
                message["to"] = "redacted"
                message["subject"] = ""
                message["body"] = "redacted"
                message.pop("attachment", None)
                touched += 1
        self._audit("privacy.forget", details_count=touched)
        return touched
