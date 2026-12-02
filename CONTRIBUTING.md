# Contributing

Thanks for helping. Bug reports, calendar edge cases (time zones, recurrence
rules, odd ICS exports), template fixes, and new delivery adapters are all
welcome.

## Setup

```bash
git clone https://github.com/Protector47/booking-autopilot.git
cd booking-autopilot
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

## Before you open a pull request

```bash
ruff check .
pytest
python scripts/check_dashes.py
npx --yes markdownlint-cli2 "**/*.md" "#node_modules"
```

CI runs the same checks on Python 3.10 and 3.12.

## Ground rules

- **No network in tests.** `tests/conftest.py` blocks every socket connection
  and clears credential variables. Use `FakeSession` for HTTP, `FakeSMTP` style
  factories for email, and `FakeLLM` for model calls.
- **Keep the human in the loop.** Nothing may reach a customer without going
  through the outbox and an explicit `--send`. Pipeline steps must never change
  a booking's attendance outcome on their own.
- **Never trade correctness for convenience.** A failed calendar source keeps
  its last good busy data. A model rewrite that changes a date, time, or
  reference is discarded. New code paths need the same care.
- **Your data only.** Adapters work against the operator's own calendar and
  accounts. Pull requests that scrape third party booking sites or work around
  someone else's calendar permissions will be closed.
- **Store times in UTC, think in the business zone.** Convert at the edges and
  let `zoneinfo` handle daylight saving.
- **No secrets or contact details in logs.** The audit log records IDs and
  actions, never email addresses, phone numbers, or tokens.
- **Writing style.** Plain, specific sentences. No em or en dashes anywhere in
  code, docs, or templates; CI fails on them.

## Adding a delivery adapter

1. Create `src/booking_autopilot/adapters/<name>.py` with a class that
   subclasses `Notifier` and returns a `Delivery`.
2. Raise `NotConfigured` when credentials are missing (the message stays
   queued) and `DeliveryError` when the provider rejects a send (it is retried
   up to three times).
3. Accept an injectable session or client factory so tests stay offline.
4. Register it in `adapters/factory.py` and document its environment
   variables in the README.

## Reporting bugs

Open an issue with the command you ran, the config with anything private
removed, and the output. For security issues, see [SECURITY.md](SECURITY.md).
