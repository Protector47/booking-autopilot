import json
import smtplib
import stat
from datetime import datetime, timedelta, timezone

import pytest
import requests

from booking_autopilot.adapters.base import DeliveryError, NotConfigured
from booking_autopilot.adapters.factory import channel_status
from booking_autopilot.adapters.gcal import FREEBUSY_URL, GCalError, GoogleFreeBusy
from booking_autopilot.adapters.smtp import SMTPNotifier
from booking_autopilot.adapters.twilio import TwilioNotifier
from booking_autopilot.timeutil import Interval

from .conftest import NOW, FakeResponse, FakeSession

UTC = timezone.utc
MESSAGE = {
    "id": "MSG-00001",
    "to": "sara@example.com",
    "subject": "Confirmed",
    "body": "Hi Sara",
    "attachment": {"filename": "BK-1.ics", "method": "REQUEST", "content": "BEGIN:VCALENDAR\r\n"},
}


class FakeSMTP:
    instances: list = []

    def __init__(self, host, port, timeout=None, fail=None):
        self.host, self.port = host, port
        self.calls = []
        self.fail = fail
        FakeSMTP.instances.append(self)

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user))
        if self.fail == "login":
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")

    def send_message(self, mail):
        self.calls.append(("send", mail))

    def quit(self):
        self.calls.append("quit")


def smtp(**kwargs):
    defaults = dict(
        host="smtp.example.com",
        sender="Clinic <hello@clinic.example>",
        user="hello",
        password="pw",
        factory=FakeSMTP,
    )
    defaults.update(kwargs)
    return SMTPNotifier(**defaults)


def test_smtp_requires_host_and_sender():
    with pytest.raises(NotConfigured, match="SMTP_HOST"):
        SMTPNotifier()
    with pytest.raises(NotConfigured, match="SMTP_SECURITY"):
        smtp(security="tls13")


def test_smtp_reads_environment(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "mail.example.com")
    monkeypatch.setenv("SMTP_FROM", "a@example.com")
    monkeypatch.setenv("SMTP_PORT", "2525")
    notifier = SMTPNotifier(factory=FakeSMTP)
    assert (notifier.host, notifier.port, notifier.security) == (
        "mail.example.com",
        2525,
        "starttls",
    )


def test_smtp_send_builds_message_with_invite():
    FakeSMTP.instances.clear()
    delivery = smtp().send(MESSAGE)
    client = FakeSMTP.instances[-1]
    assert client.calls[0] == "starttls" and client.calls[1] == ("login", "hello")
    mail = client.calls[2][1]
    assert mail["To"] == "sara@example.com" and mail["Subject"] == "Confirmed"
    parts = list(mail.iter_attachments())
    assert parts[0].get_content_type() == "text/calendar"
    assert parts[0].get_filename() == "BK-1.ics"
    assert delivery.provider_id.startswith("<") and "clinic.example" in delivery.provider_id
    assert client.calls[-1] == "quit"


def test_smtp_without_tls_or_login():
    FakeSMTP.instances.clear()
    smtp(security="none", user="").send({**MESSAGE, "attachment": None})
    assert [c for c in FakeSMTP.instances[-1].calls if isinstance(c, str)] == ["quit"]


def test_smtp_failure_raises_delivery_error():
    def factory(host, port, timeout=None):
        return FakeSMTP(host, port, fail="login")

    with pytest.raises(DeliveryError, match="SMTP send failed"):
        smtp(factory=factory).send(MESSAGE)


def twilio(session, **kwargs):
    defaults = dict(
        account_sid="AC123", auth_token="secret", sender="+15005550006", session=session
    )
    defaults.update(kwargs)
    return TwilioNotifier(**defaults)


def test_twilio_requires_credentials():
    with pytest.raises(NotConfigured, match="TWILIO_ACCOUNT_SID"):
        TwilioNotifier()
    with pytest.raises(NotConfigured, match="TWILIO_FROM"):
        TwilioNotifier(account_sid="AC1", auth_token="x")


def test_twilio_send_posts_form():
    session = FakeSession([FakeResponse(201, {"sid": "SM1"})])
    delivery = twilio(session).send({"id": "m", "to": "+447700900123", "body": "hi"})
    call = session.calls[0]
    assert call["url"].endswith("/Accounts/AC123/Messages.json")
    assert call["data"] == {"To": "+447700900123", "Body": "hi", "From": "+15005550006"}
    assert call["auth"] == ("AC123", "secret")
    assert delivery.provider_id == "SM1"


def test_twilio_messaging_service():
    session = FakeSession([FakeResponse(201, {"sid": "SM2"})])
    twilio(session, sender="", messaging_service_sid="MG1").send(
        {"id": "m", "to": "+447700900123", "body": "hi"}
    )
    assert session.calls[0]["data"]["MessagingServiceSid"] == "MG1"
    assert "From" not in session.calls[0]["data"]


def test_twilio_errors():
    session = FakeSession([FakeResponse(400, {"message": "unverified number"})])
    with pytest.raises(DeliveryError, match="unverified number"):
        twilio(session).send({"id": "m", "to": "+447700900123", "body": "hi"})
    with pytest.raises(DeliveryError, match="E.164"):
        twilio(session).send({"id": "m", "to": "07700900123", "body": "hi"})
    broken = FakeSession(exc=requests.ConnectionError("down"))
    with pytest.raises(DeliveryError, match="request failed"):
        twilio(broken).send({"id": "m", "to": "+447700900123", "body": "hi"})


def test_channel_status_reports_without_sending():
    status = channel_status()
    assert status["email"].startswith("not configured")
    assert status["sms"].startswith("not configured")


WINDOW = Interval(NOW, NOW + timedelta(days=7))


def test_gcal_freebusy_with_env_token(monkeypatch, tmp_path):
    monkeypatch.setenv("GOOGLE_ACCESS_TOKEN", "ya29.test")
    payload = {
        "calendars": {
            "primary": {
                "busy": [
                    {"start": "2026-12-08T10:00:00Z", "end": "2026-12-08T11:00:00Z"},
                    {"start": "2026-12-09T10:00:00+01:00", "end": "2026-12-09T10:30:00+01:00"},
                ]
            }
        }
    }
    session = FakeSession([FakeResponse(200, payload)])
    busy = GoogleFreeBusy(tmp_path / "none.json", session=session).busy("primary", WINDOW)
    assert busy[0] == Interval(
        datetime(2026, 12, 8, 10, tzinfo=UTC), datetime(2026, 12, 8, 11, tzinfo=UTC)
    )
    assert busy[1].start == datetime(2026, 12, 9, 9, tzinfo=UTC)
    call = session.calls[0]
    assert call["url"] == FREEBUSY_URL
    assert call["headers"]["Authorization"] == "Bearer ya29.test"
    assert call["json"]["items"] == [{"id": "primary"}]


def test_gcal_refreshes_expired_token(tmp_path):
    token_file = tmp_path / "gcal-token.json"
    token_file.write_text(
        json.dumps(
            {
                "token": "old",
                "refresh_token": "r",
                "client_id": "c",
                "client_secret": "s",
                "expiry": "2026-12-07T07:00:00Z",
            }
        )
    )
    session = FakeSession(
        [
            FakeResponse(200, {"access_token": "new", "expires_in": 3600}),
            FakeResponse(200, {"calendars": {"primary": {"busy": []}}}),
        ]
    )
    client = GoogleFreeBusy(token_file, session=session, now=NOW)
    assert client.busy("primary", WINDOW) == []
    assert session.calls[0]["data"]["grant_type"] == "refresh_token"
    assert session.calls[1]["headers"]["Authorization"] == "Bearer new"
    saved = json.loads(token_file.read_text())
    assert saved["token"] == "new" and saved["expiry"] == "2026-12-07T09:00:00Z"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600


def test_gcal_errors(tmp_path):
    with pytest.raises(GCalError, match="no Google token"):
        GoogleFreeBusy(tmp_path / "missing.json").access_token()
    token_file = tmp_path / "t.json"
    token_file.write_text(json.dumps({"token": "x", "expiry": "2020-01-01T00:00:00Z"}))
    with pytest.raises(GCalError, match="refresh credentials"):
        GoogleFreeBusy(token_file, now=NOW).access_token()
    token_file.write_text(json.dumps({"token": "x"}))
    session = FakeSession(
        [FakeResponse(200, {"calendars": {"primary": {"errors": [{"reason": "notFound"}]}}})]
    )
    with pytest.raises(GCalError, match="notFound"):
        GoogleFreeBusy(token_file, session=session).busy("primary", WINDOW)
    session = FakeSession([FakeResponse(403, {"error": "forbidden"})])
    with pytest.raises(GCalError, match="free/busy request failed"):
        GoogleFreeBusy(token_file, session=session).busy("primary", WINDOW)
    token_file.write_text("{broken")
    with pytest.raises(GCalError, match="cannot read"):
        GoogleFreeBusy(token_file).access_token()
