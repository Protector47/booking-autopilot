"""Starter files written by ``booking-autopilot init``.

The same text ships in ``examples/`` and a test keeps the two in sync.
"""

from __future__ import annotations

from pathlib import Path

CONFIG = """\
# booking-autopilot config. Times are in business.timezone unless they end in Z.
business:
  name: Northside Physio
  timezone: Europe/London
  email: hello@northside-physio.example
  phone: "+442071234567"
  location: 12 High Street, London N1 1AA
  manage_contact: Reply to this email or call 020 7123 4567 to change or cancel.
  voice: Warm and brief. Plain English, no exclamation marks, no emoji.

availability:
  slot_step: 15m        # how often a slot can start
  min_notice: 2h        # earliest booking from now
  max_advance: 30d      # latest booking from now
  hours:
    mon: ["09:00-12:30", "13:30-18:00"]
    tue: ["09:00-12:30", "13:30-18:00"]
    wed: ["09:00-12:30", "13:30-18:00"]
    thu: ["09:00-12:30", "13:30-20:00"]
    fri: ["09:00-16:00"]
    sat: ["10:00-13:00"]
    sun: []
  closures: ["2026-12-25", "2026-12-26", "2027-01-01"]
  overrides:
    "2026-12-24": ["09:00-12:00"]

services:
  - id: assessment
    name: Initial assessment
    duration: 60m
    buffer_after: 15m     # notes and room reset
    price: GBP 75
  - id: follow-up
    name: Follow up session
    duration: 30m
    buffer_after: 10m
    price: GBP 50
  - id: pilates
    name: Clinical pilates class
    duration: 45m
    capacity: 6           # group class, six seats per start time
    slot_step: 60m        # classes start on the hour only
    price: GBP 18
    hours:
      tue: ["18:00-19:00"]
      thu: ["18:00-19:00"]
      sat: ["10:00-11:00"]

holds:
  ttl: 15m

reminders:
  offsets: [24h, 2h]

messaging:
  channels: [email, sms]  # sms only goes to customers booked with --sms-ok
  llm_rewrite: false      # true + an API key rewrites copy in business.voice
  sms_max_chars: 320
  templates: {}           # override any part, see README

waitlist:
  offer_ttl: 2h

calendar:
  sources:
    - type: ics
      name: clinic-calendar
      path: busy.ics          # or url: your calendar's private ICS feed
    - type: file
      name: manual-blocks
      path: busy.yaml
    # - type: gcal
    #   name: google
    #   calendar_id: primary
    #   token_file: ~/.config/booking-autopilot/gcal-token.json

state_dir: .booking-autopilot
"""

BUSY_ICS = """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Northside Physio//Example//EN
BEGIN:VEVENT
UID:team-huddle@example
SUMMARY:Team huddle
DTSTART;TZID=Europe/London:20261207T090000
DTEND;TZID=Europe/London:20261207T093000
RRULE:FREQ=WEEKLY;BYDAY=MO,WE
END:VEVENT
BEGIN:VEVENT
UID:supplier@example
SUMMARY:Supplier visit
DTSTART:20261208T140000Z
DURATION:PT1H30M
END:VEVENT
BEGIN:VEVENT
UID:training@example
SUMMARY:Staff training day
DTSTART;VALUE=DATE:20261211
DTEND;VALUE=DATE:20261212
END:VEVENT
BEGIN:VEVENT
UID:reminder@example
SUMMARY:Order supplies (free time, not busy)
DTSTART:20261209T100000Z
DTEND:20261209T110000Z
TRANSP:TRANSPARENT
END:VEVENT
END:VCALENDAR
"""

BUSY_YAML = """\
# Local busy periods. Naive times are in business.timezone.
busy:
  - start: 2026-12-10T15:00
    end: 2026-12-10T16:30
    note: Dentist
"""

ENV_EXAMPLE = """\
# Copy to .env and fill in only what you use. Never commit .env.
# Email over your own SMTP server
SMTP_HOST=
SMTP_PORT=587
SMTP_USER=
SMTP_PASSWORD=
SMTP_FROM=
SMTP_SECURITY=starttls
# SMS through your own Twilio account
TWILIO_ACCOUNT_SID=
TWILIO_AUTH_TOKEN=
TWILIO_FROM=
TWILIO_MESSAGING_SERVICE_SID=
# Optional LLM for brand voice rewrites
ANTHROPIC_API_KEY=
OPENAI_API_KEY=
"""

FILES = {
    "booking-autopilot.yaml": CONFIG,
    "busy.ics": BUSY_ICS,
    "busy.yaml": BUSY_YAML,
    ".env.example": ENV_EXAMPLE,
}


def write_scaffold(target: Path, force: bool = False) -> list[Path]:
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in FILES.items():
        path = target / name
        if path.exists() and not force:
            continue
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written
