<p align="center">
  <img src="assets/banner.svg" alt="booking-autopilot banner" width="100%">
</p>

<p align="center">
  <a href="https://github.com/Protector47/booking-autopilot/actions/workflows/ci.yml"><img src="https://github.com/Protector47/booking-autopilot/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT license"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue.svg" alt="Python 3.10+">
</p>

# booking-autopilot

A command line tool for appointment based businesses. It reads your opening
hours and services from one YAML file, checks your own calendar for busy time,
proposes free slots, takes holds and bookings, schedules reminders, refills
cancelled slots from a waitlist, and keeps a full audit trail. It runs on your
own SMTP, Twilio, and Google credentials, works fully offline without them,
and sends nothing to a customer until you say so.

## The problem

Small clinics, studios, salons, tutors, and consultants lose real money to two
things: time spent on booking admin, and empty slots from no shows and late
cancellations. Hosted booking platforms fix part of that, but they want a
monthly fee per seat, your customer list on their servers, and their own
branding in every message. Fully automated "AI receptionist" bots go further
and message customers without anyone checking the text, which is how a
patient ends up with a reminder for the wrong day.

booking-autopilot takes a narrower position:

- **Your data, your keys.** Customer records live in a local JSON file with
  0600 permissions. Email goes through your SMTP server, SMS through your
  Twilio account, busy time comes from your own calendar.
- **A human stays in the loop.** Every customer message is queued in an outbox
  you can read. Sending is a dry run unless you pass `--send`. Attendance
  outcomes (no show, completed) are always recorded by a person.
- **Correct before clever.** Times are stored in UTC and computed in the
  business time zone with `zoneinfo`, so daylight saving changes do not shift
  appointments. A calendar source that fails keeps its last good data instead
  of making busy time look free. An LLM rewrite that changes a date, time, or
  reference is thrown away.
- **Small and scriptable.** Two runtime dependencies (PyYAML and requests), one
  CLI, one cron line.

If you need online self booking pages, payments, and staff rotas in a web UI,
use a hosted product or a self hosted one like
[Cal.com](https://github.com/calcom/cal.com). This project is for operators
who want an automation layer they can read, test, and run themselves.

## Features

| Area | What it does |
| --- | --- |
| Availability rules | Weekly hours with breaks, per service hours, date overrides, closures, slot step, minimum notice, booking horizon, buffers before and after, and group capacity, all in YAML. |
| Slot finder | Proposes free slots against busy time from an ICS file or feed, a local busy file, or Google Calendar free/busy. Handles TZID, all day events, recurring events (daily and weekly RRULE with EXDATE), and DST gaps. |
| Holds and bookings | Holds reserve a slot for a set time while a customer decides. Bookings are validated against every rule at write time, so double bookings are impossible through the tool. |
| Customer messages | Confirmation, hold, reminder, reschedule, cancellation, no show, and waitlist offer templates for email and SMS. Confirmations carry an `.ics` invite; cancellations carry a cancel invite. |
| Reminders | T-24h and T-2h by default, any offsets you like. Scheduled at booking time, rescheduled when the booking moves, and skipped automatically if the booking changed. |
| Cancel, reschedule, no show | Each flow updates the booking, cancels stale reminders, queues the right message, and logs who did it. |
| Waitlist fill | A freed slot is offered to the first matching waitlisted customer as a short hold. If they do not take it, it moves to the next person. Group classes offer each freed seat. |
| Adapters | SMTP email, Twilio SMS, and Google Calendar free/busy (read only scope), each with your own credentials. Missing credentials leave messages queued rather than failing. |
| Brand voice (optional) | With an Anthropic or OpenAI key, messages are rewritten in your voice. The rewrite must keep every hard fact verbatim and add no links, or the template is used. |
| Pipeline and audit | One `pipeline` command for cron: sync, expire holds, fill waitlist, send due messages, review. Resumable after a crash. Every action goes to an append only audit log. |

## Architecture

```mermaid
flowchart LR
    cfg[Config YAML<br/>hours, services,<br/>buffers, capacity] --> slots[Slot finder]
    ics[(Your calendar<br/>ICS file or feed)] --> sync[Busy sync]
    file[(Local busy<br/>periods file)] --> sync
    gcal[(Google free/busy<br/>your OAuth token)] -.-> sync
    sync --> cache[(Busy cache)]
    cache --> slots
    slots --> eng[Booking engine<br/>hold, book, confirm,<br/>cancel, reschedule]
    op{{Operator<br/>CLI commands}} --> eng
    eng --> state[(state.json<br/>bookings, waitlist)]
    eng --> wl[Waitlist fill]
    wl --> eng
    eng --> tpl[Templates]
    llm[(LLM, optional<br/>brand voice)] -.-> tpl
    tpl --> outbox[(Outbox<br/>confirmations,<br/>reminders, offers)]
    outbox -->|dry run default| preview[Console preview]
    outbox -->|--send| send[SMTP email<br/>Twilio SMS]
    eng --> audit[(audit.jsonl)]
    send --> audit
```

The engine is the only code that changes state. It validates every change
against the slot rules, writes the booking, queues messages, and appends an
audit entry. The outbox is the only way out to a customer, and it checks each
message against the current booking right before sending, so a reminder for a
booking that was moved or cancelled is skipped instead of sent.

## Install

Requires Python 3.10 or newer.

```bash
git clone https://github.com/Protector47/booking-autopilot.git
cd booking-autopilot
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e .
```

Optional extras:

- `pip install -e ".[gcal]"` for the Google Calendar consent flow
- `pip install -e ".[dev]"` for tests and linting

## Quick start

```bash
booking-autopilot init        # writes booking-autopilot.yaml, busy.ics, busy.yaml, .env.example
booking-autopilot doctor      # checks config, sources, and which channels have credentials
booking-autopilot sync        # reads busy time from your calendar sources
booking-autopilot slots assessment --days 3
booking-autopilot book assessment 2026-12-08T10:00 \
  --name "Sara Khan" --email sara@example.com --phone +447700900123 --sms-ok
booking-autopilot outbox send          # dry run: shows exactly what would go out
booking-autopilot outbox send --send   # delivers due messages
```

Times without an offset are read in `business.timezone`. Add `Z` or an offset
(`2026-12-08T10:00+05:00`) to give an exact instant.

### A short session

This is real output from the example config, with the clock pinned by
`--now` so it is reproducible:

```text
$ booking-autopilot --now 2026-12-07T08:00:00Z sync
clinic-calendar: 12 busy periods
manual-blocks: 1 busy periods

$ booking-autopilot --now 2026-12-07T08:00:00Z slots assessment --from 2026-12-08 --days 1 --limit 6
Tue 2026-12-08 09:00
Tue 2026-12-08 09:15
Tue 2026-12-08 09:30
Tue 2026-12-08 09:45
Tue 2026-12-08 10:00
Tue 2026-12-08 10:15

$ booking-autopilot --now 2026-12-07T08:00:00Z book assessment 2026-12-08T10:00 \
    --name "Sara Khan" --email sara@example.com --phone +447700900123 --sms-ok
BK-00001 confirmed: Tuesday 8 December 2026 10:00

$ booking-autopilot --now 2026-12-07T08:00:00Z reminders
MSG-00004  BK-00001  T-1d     email due Monday 7 December 2026 10:00
MSG-00005  BK-00001  T-1d     sms   due Monday 7 December 2026 10:00
MSG-00006  BK-00001  T-2h     email due Tuesday 8 December 2026 08:00
MSG-00007  BK-00001  T-2h     sms   due Tuesday 8 December 2026 08:00

$ booking-autopilot --now 2026-12-07T08:00:00Z waitlist add assessment --name "Omar Farooq" --email omar@example.com
WL-00008 added to the assessment waitlist

$ booking-autopilot --now 2026-12-07T08:00:00Z cancel BK-00001 --reason "client unwell"
BK-00001 cancelled
offered to waitlist: BK-00011 (Omar Farooq)

$ booking-autopilot --now 2026-12-07T08:05:00Z outbox send --channel sms
DRY RUN: nothing was sent. Add --send to deliver.

=== MSG-00010 cancellation via sms to +447700900123
Northside Physio: Initial assessment on Tuesday 8 December 2026 at 10:00 is cancelled. Ref BK-00001.

sent 0, previewed 1, skipped 0, failed 0, waiting for credentials 0
```

Cancelling the booking cancelled its four reminders, queued a cancellation
for Sara, and offered the freed 10:00 slot to Omar as a two hour hold. When Omar
replies yes, `booking-autopilot confirm BK-00011` books it and schedules his
reminders. If he does not, the next `pipeline` run expires the hold and offers
the slot to the next person on the list.

## Commands

| Command | Purpose |
| --- | --- |
| `init [--dir] [--force]` | Write a starter config, example busy files, and `.env.example`. |
| `doctor` | Validate config, check sources and state, show which channels have credentials. |
| `services` | List services with duration, capacity, and price. |
| `sync` | Refresh busy time from every calendar source. |
| `slots SERVICE [--from DATE] [--days N] [--limit N]` | List free slots. |
| `hold SERVICE START --name ... [--notify]` | Reserve a slot for `holds.ttl` while the customer decides. |
| `book SERVICE START --name ... [--seats N] [--no-notify]` | Book and confirm, queue confirmation and reminders. |
| `confirm ID` | Turn a hold into a booking. An expired hold is revalidated first. |
| `cancel ID [--reason] [--no-notify] [--no-fill]` | Cancel and offer the slot to the waitlist. |
| `reschedule ID START [--force]` | Move a booking, requeue reminders, offer the old slot. |
| `no-show ID [--notify]` | Record a no show after the start time. |
| `complete ID` | Record an attended appointment. |
| `list [--status] [--day]`, `show ID` | Read bookings, their messages, and history. |
| `waitlist add\|list\|fill\|remove` | Manage the waitlist. |
| `outbox list\|show\|send [--send]\|resolve` | Review, preview, deliver, or settle messages. |
| `reminders` | List scheduled reminders. |
| `preview KIND ID` | Render any message for a booking without queueing it. |
| `pipeline [--send] [--fresh]` | The scheduled run. Dry run unless `--send`. |
| `audit [--ref] [--action] [--limit]` | Read the audit log. |
| `forget --email\|--phone` | Redact a customer everywhere and cancel their pending messages. |
| `gcal auth --client-secret FILE` | One time Google consent flow for free/busy. |

Global options go before the command: `-c/--config`, `--now` (pin the clock
for testing or backfills), `--provider {offline,auto,anthropic,openai}`,
`--model`, `--actor` (name recorded in the audit log, defaults to `$USER`),
`--json`, `-v`.

Customer options: `--name` (required), `--email`, `--phone` in E.164 form,
`--sms-ok` (required before any SMS goes to that customer), `--notes` (private,
never sent).

`--force` on `book`, `hold`, and `reschedule` skips opening hours and minimum
notice for the times you squeeze someone in. It never skips busy time or an
overlapping booking.

## Configuration

`booking-autopilot init` writes a complete, commented example. The main parts:

```yaml
business:
  name: Northside Physio
  timezone: Europe/London          # any IANA zone, e.g. Asia/Karachi
  location: 12 High Street, London N1 1AA
  manage_contact: Reply to this email or call 020 7123 4567 to change or cancel.
  voice: Warm and brief. Plain English, no exclamation marks, no emoji.

availability:
  slot_step: 15m
  min_notice: 2h
  max_advance: 30d
  hours:
    mon: ["09:00-12:30", "13:30-18:00"]
    sun: []
  closures: ["2026-12-25"]
  overrides:
    "2026-12-24": ["09:00-12:00"]

services:
  - id: assessment
    name: Initial assessment
    duration: 60m
    buffer_after: 15m
  - id: pilates
    name: Clinical pilates class
    duration: 45m
    capacity: 6
    slot_step: 60m
    hours:
      tue: ["18:00-19:00"]

reminders:
  offsets: [24h, 2h]

messaging:
  channels: [email, sms]
  llm_rewrite: false

calendar:
  sources:
    - type: ics
      path: busy.ics               # or url: https://... your private feed
    - type: file
      path: busy.yaml
    - type: gcal
      calendar_id: primary
```

### Slot rules

A slot is offered when the appointment fits inside an opening window for that
day, starts between `min_notice` and `max_advance` from now, its time plus
buffers does not touch any busy period, it does not overlap another booking or
active hold (including that booking's buffers), and for group services fewer
than `capacity` seats are taken at that start time.

Opening windows come from, in order: a date override, the service's own
`hours`, then the business `hours`. Buffers may run past closing time, so a
60 minute session can end exactly at 12:30 even with a 15 minute buffer after
it. The model is one calendar and one resource. Run a config per practitioner
or room if you need more.

### Message templates

Override any part of any message under `messaging.templates`:

```yaml
messaging:
  templates:
    reminder:
      sms: "Hi $first_name, see you $when_label at $time for $service_name. Ref $ref"
```

Kinds: `hold`, `confirmation`, `reminder`, `reschedule`, `cancellation`,
`no_show`, `waitlist_offer`. Parts: `subject`, `email`, `sms`. Placeholders:
`$business_name`, `$business_phone`, `$business_email`, `$manage_contact`,
`$customer_name`, `$first_name`, `$service_name`, `$duration`, `$price`,
`$location`, `$date`, `$time`, `$timezone`, `$ref`, `$when_label`,
`$hold_expires`, `$previous_when`. An unknown placeholder is an error, not a
blank in a customer's inbox. Use `preview KIND ID` to check a change.

## Human in the loop

| Step | What happens automatically | What needs a person |
| --- | --- | --- |
| Booking, cancel, reschedule | Validation, reminder scheduling, message drafting, waitlist offers as holds | Running the command |
| Messages | Queued in the outbox with the exact text and recipient | `outbox send --send` or `pipeline --send` |
| Waitlist offers | Hold created and offer queued, expired offers pass to the next person | `confirm` when the customer accepts |
| Attendance | `pipeline` lists bookings that ended and still need an outcome | `no-show` or `complete` |
| Interrupted send | Message stays in `sending` and is never resent blindly | `outbox resolve ID --outcome sent\|retry` |

Live sends are at most once. A message is marked `sending` and saved before
the provider call. If the process dies mid send, it stays in that state for a
person to check, instead of risking a duplicate text.

## Credentials and adapters

Copy `.env.example` to `.env`, fill in only what you use, and load it with
your shell or a process manager. Nothing in the config file is secret.

### Email (SMTP)

`SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, and
`SMTP_SECURITY` (`starttls`, `ssl`, or `none`). Works with a Gmail or Outlook
app password, Fastmail, Amazon SES SMTP, or a local Postfix. Confirmation and
reschedule emails carry an `.ics` invite; cancellations carry a cancel invite.

### SMS (Twilio)

`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_FROM` (a number you own)
or `TWILIO_MESSAGING_SERVICE_SID`. SMS is only queued for customers booked
with `--sms-ok`. Twilio handles STOP opt outs on your number.

### Google Calendar free/busy (optional)

1. In your own Google Cloud project, create an OAuth client of type Desktop
   app and download it as `client_secret.json`.
2. `pip install -e ".[gcal]"`
3. `booking-autopilot gcal auth --client-secret client_secret.json`
4. Add a `gcal` source to the config.

Only the `calendar.freebusy` scope is requested. The tool cannot read event
titles or attendees and cannot change your calendar. The token is stored at
`~/.config/booking-autopilot/gcal-token.json` with mode 0600 and refreshed
automatically. `GOOGLE_ACCESS_TOKEN` overrides the file for short lived CI use.

### What needs credentials

| Feature | Works offline | Needs |
| --- | --- | --- |
| Slots, holds, bookings, waitlist, outbox preview, audit | Yes | Nothing |
| ICS from a file, local busy file | Yes | Nothing |
| ICS from your calendar's private feed URL | No | The feed URL |
| Google free/busy | No | Your OAuth client and token |
| Sending email | No | Your SMTP account |
| Sending SMS | No | Your Twilio account |
| Brand voice rewrites | Falls back to templates | `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` (`OPENAI_BASE_URL` for any compatible server, such as a local Ollama) |

When a channel has no credentials, `outbox send --send` reports it and leaves
those messages queued, so adding the key later delivers them.

### Brand voice rewrites

Set `messaging.llm_rewrite: true` and pass `--provider auto` (or a named
provider). Each message is sent to the model with your `business.voice`. The
result is used only if the booking reference, date, and time appear verbatim
in both the email and the SMS, the SMS fits `sms_max_chars`, and no new links
were added. Anything else falls back to the template, and the outbox records
which text was used.

## Pipeline, state, and audit

Run the pipeline from cron or a systemd timer:

```cron
*/10 7-21 * * * cd /srv/clinic && booking-autopilot pipeline --send >> pipeline.log 2>&1
```

Steps: `sync`, `expire`, `waitlist`, `send`, `review`. Progress is saved after
each step, and a run that dies resumes at the first unfinished step (use
`--fresh` to start over). A state lock stops two runs from overlapping.

State lives in `state_dir` (default `.booking-autopilot/`):

- `state.json`: bookings, waitlist, outbox, busy cache, pipeline progress.
  Written atomically with mode 0600.
- `audit.jsonl`: one JSON line per action with time, actor, action, and
  reference ID. Dry run previews are recorded too, flagged `dry_run`. Contact
  details are never written to the audit log.

```text
$ booking-autopilot audit --ref BK-00001
2026-12-07T08:00:00Z  sara       booking.create         BK-00001
2026-12-07T08:00:00Z  sara       booking.cancel         BK-00001
```

## Scope

This tool works only on data you own and control: your calendar, your
customer list, and your own email, SMS, and Google accounts. It does not
scrape booking sites, does not read anyone else's calendar, and does not try
to work around calendar permissions. Pull requests that add those will be
closed.

## Project layout

```text
src/booking_autopilot/
  cli.py          argument parsing and output
  config.py       YAML loading and validation
  timeutil.py     UTC storage, zone conversion, intervals
  ics.py          ICS reader (events, TZID, RRULE subset) and invite writer
  busy.py         busy sources and the busy cache
  slots.py        slot rules and validation
  engine.py       bookings, waitlist, reminders, outbox, privacy
  messages.py     templates and checked brand voice rewrites
  pipeline.py     the resumable scheduled run
  store.py        atomic state, audit log, and lock
  llm.py          Anthropic, OpenAI compatible, and offline providers
  scaffold.py     files written by init
  adapters/       smtp.py, twilio.py, gcal.py, factory.py
examples/         config, ICS, and busy file used by init and the tests
tests/            pytest suite, no network access
```

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest
python scripts/check_dashes.py
npx --yes markdownlint-cli2 "**/*.md" "#node_modules"
```

The test suite blocks all sockets. SMTP, Twilio, Google, and LLM calls are
tested against fakes, and every time dependent test pins the clock.

## Limitations and roadmap

- One resource per config. Multi staff routing is on the roadmap.
- RRULE support covers DAILY and WEEKLY with INTERVAL, COUNT, UNTIL, BYDAY,
  and EXDATE. Other rules use their first occurrence and log a warning.
- No public self booking page. The tool is operator driven by design; an
  optional local web form that writes holds is planned.
- Inbound replies (for example "YES" to a waitlist offer) are handled by a
  person today. A Twilio webhook helper that only proposes actions is planned.

## License

[MIT](LICENSE)

---

Maintained by [Protector47](https://github.com/Protector47) · https://www.protector47.com/
