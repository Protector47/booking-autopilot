# Security policy

## Supported versions

Security fixes go into the latest release on the `main` branch.

## Reporting a vulnerability

Please do not open a public issue for security problems. Use GitHub's
[private vulnerability reporting](https://github.com/Protector47/booking-autopilot/security/advisories/new)
for this repository. Include steps to reproduce and the impact you expect.
You should get a first response within five working days.

## What the tool stores

- `state.json` in the state directory holds bookings, the waitlist, and the
  message outbox, which includes customer names, email addresses, and phone
  numbers. It is written with mode 0600 through an atomic rename.
- `audit.jsonl` records who did what and when, by booking or message ID. It
  never contains contact details, message bodies, or credentials.
- `booking-autopilot forget --email ...` redacts a customer everywhere and
  cancels their pending messages.
- The `.gitignore` excludes the state directory, `.env` files, OAuth token
  files, and Google client secrets.

## How credentials are handled

- SMTP, Twilio, and LLM keys are read only from environment variables. They are
  never written to disk or logs.
- The Google token file is created with mode 0600 and only holds the
  `calendar.freebusy` scope, which cannot read event details or change your
  calendar.
- Provider error messages are built from the response body and status. Request
  headers and auth values are never echoed.

## Recommendations for operators

- Run the tool under a dedicated user and keep the state directory on an
  encrypted disk if it holds health, legal, or financial appointments.
- Use an SMTP app password or a sending only key, and a Twilio API key scoped to
  messaging where possible.
- Use the private ICS feed of your own calendar. Treat that URL as a secret:
  anyone with it can read your busy times.
- Review the outbox before the first `--send`, and after any template or model
  change. Model rewrites are checked for facts and new links, but you are the
  final reviewer.
- Only enable SMS for customers who agreed to it (`--sms-ok`). Follow the
  messaging rules where you operate (for example TCPA in the US, PECR in the
  UK).
