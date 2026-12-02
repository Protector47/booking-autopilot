"""SMS through your own Twilio account.

Environment variables: ``TWILIO_ACCOUNT_SID``, ``TWILIO_AUTH_TOKEN``, and
either ``TWILIO_FROM`` (an E.164 number you own) or
``TWILIO_MESSAGING_SERVICE_SID``.

Only customers who opted in to SMS (``sms_ok``) are ever queued for this
channel. Opt out handling (STOP) is done by Twilio on your number.
"""

from __future__ import annotations

import os
import re
from typing import Any

import requests

from .base import Delivery, DeliveryError, NotConfigured, Notifier

API = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
E164 = re.compile(r"^\+[1-9]\d{6,14}$")


class TwilioNotifier(Notifier):
    channel = "sms"
    provider = "twilio"

    def __init__(
        self,
        account_sid: str | None = None,
        auth_token: str | None = None,
        sender: str | None = None,
        messaging_service_sid: str | None = None,
        session: Any = None,
        timeout: int = 30,
    ):
        env = os.environ
        self.account_sid = account_sid or env.get("TWILIO_ACCOUNT_SID", "")
        self.auth_token = auth_token or env.get("TWILIO_AUTH_TOKEN", "")
        self.sender = sender or env.get("TWILIO_FROM", "")
        self.messaging_service_sid = messaging_service_sid or env.get(
            "TWILIO_MESSAGING_SERVICE_SID", ""
        )
        if not self.account_sid or not self.auth_token:
            raise NotConfigured("sms needs TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN")
        if not self.sender and not self.messaging_service_sid:
            raise NotConfigured("sms needs TWILIO_FROM or TWILIO_MESSAGING_SERVICE_SID")
        self.session = session or requests.Session()
        self.timeout = timeout

    def send(self, message: dict) -> Delivery:
        to = message["to"]
        if not E164.match(to):
            raise DeliveryError(f"'{to}' is not an E.164 phone number")
        data = {"To": to, "Body": message["body"]}
        if self.messaging_service_sid:
            data["MessagingServiceSid"] = self.messaging_service_sid
        else:
            data["From"] = self.sender
        try:
            resp = self.session.post(
                API.format(sid=self.account_sid),
                data=data,
                auth=(self.account_sid, self.auth_token),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise DeliveryError(f"Twilio request failed: {exc}") from exc
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("message", "")
            except ValueError:
                detail = resp.text[:200]
            raise DeliveryError(f"Twilio returned {resp.status_code}: {detail}")
        try:
            sid = resp.json().get("sid", "")
        except ValueError:
            sid = ""
        return Delivery(self.channel, self.provider, sid)
