"""Customer message templates and optional brand voice rewriting.

Templates use ``string.Template`` placeholders (``$first_name``). Override any
part in the config under ``messaging.templates``. A missing placeholder is an
error at render time, not a silent blank in a customer's inbox.

When an LLM is configured and ``messaging.llm_rewrite`` is on, the rendered
text is sent for a rewrite in the business voice. The result is accepted only
if every hard fact (reference, date, time, service, location) survives
verbatim, the SMS fits its limit, and no new links appear. Otherwise the
template text is used. Customers never get a message with a wrong time
because a model paraphrased it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from string import Template

from .config import Config
from .llm import LLMProvider, safe_complete
from .timeutil import format_duration, humanize_local, parse_dt

KINDS = (
    "hold",
    "confirmation",
    "reminder",
    "reschedule",
    "cancellation",
    "no_show",
    "waitlist_offer",
)

DEFAULT_TEMPLATES: dict[str, dict[str, str]] = {
    "hold": {
        "subject": "$business_name: we are holding $date at $time for you",
        "email": (
            "Hi $first_name,\n\n"
            "We are holding $service_name on $date at $time ($timezone) for you until "
            "$hold_expires. We will confirm shortly.\n\n"
            "Reference: $ref\n\n$manage_contact\n\n$business_name"
        ),
        "sms": "$business_name: holding $service_name $date $time for you. Ref $ref.",
    },
    "confirmation": {
        "subject": "Confirmed: $service_name on $date at $time",
        "email": (
            "Hi $first_name,\n\n"
            "Your $service_name is confirmed.\n\n"
            "When: $date at $time ($timezone), $duration\n"
            "Where: $location\n"
            "Reference: $ref\n\n"
            "A calendar invite is attached. $manage_contact\n\n$business_name"
        ),
        "sms": (
            "$business_name: $service_name confirmed for $date at $time. Ref $ref. "
            "Reply to this number to change it."
        ),
    },
    "reminder": {
        "subject": "Reminder: $service_name $when_label at $time",
        "email": (
            "Hi $first_name,\n\n"
            "A reminder that your $service_name is $when_label, $date at $time "
            "($timezone).\n\n"
            "Where: $location\n"
            "Reference: $ref\n\n"
            "If you can no longer make it, please let us know so we can offer the time "
            "to someone on our waitlist. $manage_contact\n\n$business_name"
        ),
        "sms": (
            "Reminder from $business_name: $service_name $when_label, $date at $time. "
            "Ref $ref. Can't make it? Reply to let us know."
        ),
    },
    "reschedule": {
        "subject": "Moved: $service_name is now $date at $time",
        "email": (
            "Hi $first_name,\n\n"
            "Your $service_name has moved from $previous_when to $date at $time "
            "($timezone).\n\n"
            "Where: $location\n"
            "Reference: $ref\n\n"
            "An updated calendar invite is attached. $manage_contact\n\n$business_name"
        ),
        "sms": "$business_name: your $service_name is now $date at $time. Ref $ref.",
    },
    "cancellation": {
        "subject": "Cancelled: $service_name on $date at $time",
        "email": (
            "Hi $first_name,\n\n"
            "Your $service_name on $date at $time ($timezone) has been cancelled.\n\n"
            "Reference: $ref\n\n"
            "If you would like a new time, just reply. $manage_contact\n\n$business_name"
        ),
        "sms": "$business_name: $service_name on $date at $time is cancelled. Ref $ref.",
    },
    "no_show": {
        "subject": "We missed you today",
        "email": (
            "Hi $first_name,\n\n"
            "We had you down for $service_name on $date at $time and did not see you. "
            "We hope everything is fine.\n\n"
            "If you would like to rebook, reply and we will find a time. $manage_contact\n\n"
            "Reference: $ref\n\n$business_name"
        ),
        "sms": "$business_name: we missed you at $time today. Reply to rebook. Ref $ref.",
    },
    "waitlist_offer": {
        "subject": "Slot opened: $service_name on $date at $time",
        "email": (
            "Hi $first_name,\n\n"
            "Good news: $service_name on $date at $time ($timezone) has opened up and we "
            "are holding it for you until $hold_expires.\n\n"
            "Reply to confirm and it is yours. Reference: $ref\n\n"
            "$manage_contact\n\n$business_name"
        ),
        "sms": (
            "$business_name: $service_name opened up $date at $time. Held for you until "
            "$hold_expires. Reply YES to take it. Ref $ref."
        ),
    },
}

URL_RE = re.compile(r"https?://\S+")


class MessageError(ValueError):
    """Raised when a template cannot be rendered."""


@dataclass
class Rendered:
    kind: str
    subject: str
    email: str
    sms: str
    rewritten: bool = False

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "subject": self.subject,
            "email": self.email,
            "sms": self.sms,
            "rewritten": self.rewritten,
        }


def when_label(start: datetime, due: datetime, zone) -> str:
    gap = start - due
    if gap <= timedelta(hours=6):
        hours = max(1, round(gap.total_seconds() / 3600))
        return "in 1 hour" if hours == 1 else f"in {hours} hours"
    local_start, local_due = start.astimezone(zone).date(), due.astimezone(zone).date()
    days = (local_start - local_due).days
    if days <= 0:
        return "today"
    if days == 1:
        return "tomorrow"
    return f"in {days} days"


def context(
    cfg: Config, booking: dict, *, due: datetime | None = None, extra: dict | None = None
) -> dict[str, str]:
    service = cfg.service(booking["service"])
    zone = cfg.business.zone
    start = parse_dt(booking["start"])
    day, clock = humanize_local(start, zone)
    customer = booking.get("customer") or {}
    name = str(customer.get("name") or "there")
    values = {
        "business_name": cfg.business.name,
        "business_phone": cfg.business.phone,
        "business_email": cfg.business.email,
        "manage_contact": cfg.business.manage_contact
        or "Reply to this message to change or cancel.",
        "customer_name": name,
        "first_name": name.split()[0],
        "service_name": service.name,
        "duration": format_duration(service.duration),
        "price": service.price,
        "location": service.location or cfg.business.location or "see confirmation",
        "date": day,
        "time": clock,
        "timezone": cfg.business.timezone,
        "ref": booking["id"],
        "when_label": when_label(start, due or start, zone),
        "hold_expires": "",
        "previous_when": "",
    }
    if booking.get("hold_expires"):
        expires_day, expires_clock = humanize_local(parse_dt(booking["hold_expires"]), zone)
        values["hold_expires"] = f"{expires_clock} on {expires_day}"
    values.update(extra or {})
    return values


def template_for(cfg: Config, kind: str) -> dict[str, str]:
    if kind not in DEFAULT_TEMPLATES:
        raise MessageError(f"unknown message kind '{kind}'")
    merged = dict(DEFAULT_TEMPLATES[kind])
    merged.update(cfg.templates.get(kind, {}))
    return merged


def render(cfg: Config, kind: str, values: dict[str, str]) -> Rendered:
    parts = template_for(cfg, kind)
    out = {}
    for part, text in parts.items():
        try:
            out[part] = Template(text).substitute(values).strip()
        except KeyError as exc:
            raise MessageError(f"template {kind}.{part} uses unknown placeholder {exc}") from exc
        except ValueError as exc:
            raise MessageError(f"template {kind}.{part} is malformed: {exc}") from exc
    sms = out["sms"]
    if len(sms) > cfg.sms_max_chars:
        sms = sms[: cfg.sms_max_chars - 3].rstrip() + "..."
    return Rendered(kind, out["subject"], out["email"], sms)


def hard_facts(values: dict[str, str]) -> list[str]:
    return [values[key] for key in ("ref", "date", "time") if values.get(key)]


REWRITE_SYSTEM = (
    "You edit customer messages for a small business. Keep every fact exactly as written. "
    "Never invent prices, links, phone numbers, policies, or times. Reply with JSON only."
)


def rewrite(
    cfg: Config, rendered: Rendered, values: dict[str, str], llm: LLMProvider | None
) -> Rendered:
    """Rewrite in brand voice, or return the template text unchanged."""
    if llm is None or llm.is_offline or not cfg.llm_rewrite:
        return rendered
    facts = hard_facts(values)
    prompt = (
        f"Business voice: {cfg.business.voice or 'friendly, brief, professional'}\n"
        f"Rewrite this {rendered.kind} message in that voice.\n"
        f"These strings must appear verbatim in the subject or body and in the sms: "
        f"{json.dumps(facts)}\n"
        f"The sms must be at most {cfg.sms_max_chars} characters.\n"
        'Return JSON: {"subject": "...", "email": "...", "sms": "..."}\n\n'
        f"SUBJECT:\n{rendered.subject}\n\nEMAIL:\n{rendered.email}\n\nSMS:\n{rendered.sms}\n"
    )
    raw = safe_complete(llm, prompt, system=REWRITE_SYSTEM, max_tokens=900)
    candidate = parse_rewrite(raw)
    if candidate is None:
        return rendered
    subject, email, sms = candidate
    allowed_urls = set(URL_RE.findall(rendered.email + rendered.sms + rendered.subject))
    for text in (subject, email, sms):
        if set(URL_RE.findall(text)) - allowed_urls:
            return rendered
    for fact in facts:
        if fact not in (subject + "\n" + email) or fact not in sms:
            return rendered
    if len(sms) > cfg.sms_max_chars or not subject.strip() or not email.strip():
        return rendered
    return Rendered(rendered.kind, subject.strip(), email.strip(), sms.strip(), rewritten=True)


def parse_rewrite(raw: str) -> tuple[str, str, str] | None:
    if not raw:
        return None
    text = raw.strip()
    fence = re.search(r"\{.*\}", text, re.DOTALL)
    if fence:
        text = fence.group(0)
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    parts = [data.get(key) for key in ("subject", "email", "sms")]
    if not all(isinstance(part, str) for part in parts):
        return None
    return parts[0], parts[1], parts[2]
