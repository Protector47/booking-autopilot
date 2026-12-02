"""Google Calendar free/busy, read only, with your own OAuth client.

Only the ``calendar.freebusy`` scope is requested. The tool never reads event
titles or attendees and never writes to your calendar. Free/busy is the same
information Google shows anyone you share availability with.

Setup (once):

1. Create an OAuth client of type "Desktop app" in your own Google Cloud
   project and download its JSON as ``client_secret.json``.
2. ``pip install "booking-autopilot[gcal]"``
3. ``booking-autopilot gcal auth --client-secret client_secret.json``

That writes an authorized user token file (mode 0600). Requests after that use
plain HTTPS and refresh the access token when it expires.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from ..timeutil import UTC, Interval, parse_dt, to_iso, utcnow

SCOPES = ["https://www.googleapis.com/auth/calendar.freebusy"]
FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_TOKEN_FILE = "~/.config/booking-autopilot/gcal-token.json"


class GCalError(RuntimeError):
    """Raised when free/busy cannot be fetched."""


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)  # tighten files that already existed
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


class GoogleFreeBusy:
    def __init__(
        self,
        token_file: str | Path = DEFAULT_TOKEN_FILE,
        session: Any = None,
        timeout: int = 30,
        now: datetime | None = None,
    ):
        self.token_file = Path(token_file).expanduser()
        self.session = session or requests.Session()
        self.timeout = timeout
        self.now = now

    def _load(self) -> dict:
        env_token = os.environ.get("GOOGLE_ACCESS_TOKEN")
        if env_token:
            return {"token": env_token}
        if not self.token_file.exists():
            raise GCalError(
                f"no Google token at {self.token_file}. Run 'booking-autopilot gcal auth' "
                "or set GOOGLE_ACCESS_TOKEN."
            )
        try:
            return json.loads(self.token_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise GCalError(f"cannot read token file {self.token_file}: {exc}") from exc

    def _expired(self, creds: dict) -> bool:
        expiry = creds.get("expiry")
        if not expiry:
            return False
        try:
            when = parse_dt(expiry)
        except ValueError:
            return True
        return when - timedelta(seconds=60) <= (self.now or utcnow())

    def _refresh(self, creds: dict) -> dict:
        needed = ("refresh_token", "client_id", "client_secret")
        if not all(creds.get(key) for key in needed):
            raise GCalError("access token expired and the token file has no refresh credentials")
        try:
            resp = self.session.post(
                creds.get("token_uri") or DEFAULT_TOKEN_URI,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": creds["refresh_token"],
                    "client_id": creds["client_id"],
                    "client_secret": creds["client_secret"],
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise GCalError(f"token refresh failed: {exc}") from exc
        creds = dict(creds)
        creds["token"] = data["access_token"]
        lifetime = int(data.get("expires_in", 3600))
        creds["expiry"] = to_iso((self.now or utcnow()) + timedelta(seconds=lifetime))
        write_private(self.token_file, json.dumps(creds, indent=2))
        return creds

    def access_token(self) -> str:
        creds = self._load()
        if self._expired(creds):
            creds = self._refresh(creds)
        token = creds.get("token")
        if not token:
            raise GCalError("token file has no access token")
        return token

    def busy(self, calendar_id: str, window: Interval) -> list[Interval]:
        body = {
            "timeMin": to_iso(window.start),
            "timeMax": to_iso(window.end),
            "items": [{"id": calendar_id}],
        }
        headers = {"Authorization": f"Bearer {self.access_token()}"}
        try:
            resp = self.session.post(FREEBUSY_URL, headers=headers, json=body, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise GCalError(f"free/busy request failed: {exc}") from exc
        calendar = (data.get("calendars") or {}).get(calendar_id) or {}
        if calendar.get("errors"):
            raise GCalError(f"calendar '{calendar_id}' returned errors: {calendar['errors']}")
        out = []
        for item in calendar.get("busy", []):
            start, end = parse_dt(item["start"]), parse_dt(item["end"])
            if end > start:
                out.append(Interval(start.astimezone(UTC), end.astimezone(UTC)))
        return out


def run_auth_flow(client_secret: str | Path, token_file: str | Path = DEFAULT_TOKEN_FILE) -> Path:
    """Run the installed app consent flow in a local browser. Needs the gcal extra."""
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise GCalError(
            'install the optional extra: pip install "booking-autopilot[gcal]"'
        ) from exc
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True)  # pragma: no cover
    target = Path(token_file).expanduser()  # pragma: no cover
    write_private(target, creds.to_json())  # pragma: no cover
    return target  # pragma: no cover
