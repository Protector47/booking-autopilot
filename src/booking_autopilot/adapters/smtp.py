"""Email over your own SMTP server (Gmail app password, Fastmail, SES, Postfix).

Environment variables:

* ``SMTP_HOST`` (required), ``SMTP_PORT`` (default 587)
* ``SMTP_USER`` and ``SMTP_PASSWORD`` (optional for an open relay on localhost)
* ``SMTP_FROM`` (required), for example ``Northside Physio <hello@example.com>``
* ``SMTP_SECURITY``: ``starttls`` (default), ``ssl``, or ``none``
"""

from __future__ import annotations

import os
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

from .base import Delivery, DeliveryError, NotConfigured, Notifier

SECURITY_MODES = ("starttls", "ssl", "none")


class SMTPNotifier(Notifier):
    channel = "email"
    provider = "smtp"

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        user: str | None = None,
        password: str | None = None,
        sender: str | None = None,
        security: str | None = None,
        factory: Callable[..., Any] | None = None,
        timeout: int = 30,
    ):
        env = os.environ
        self.host = host or env.get("SMTP_HOST", "")
        self.port = int(port or env.get("SMTP_PORT", "587"))
        self.user = user or env.get("SMTP_USER", "")
        self.password = password or env.get("SMTP_PASSWORD", "")
        self.sender = sender or env.get("SMTP_FROM", "")
        self.security = (security or env.get("SMTP_SECURITY", "starttls")).lower()
        self.factory = factory
        self.timeout = timeout
        if not self.host or not self.sender:
            raise NotConfigured("email needs SMTP_HOST and SMTP_FROM")
        if self.security not in SECURITY_MODES:
            raise NotConfigured(f"SMTP_SECURITY must be one of {SECURITY_MODES}")

    def build(self, message: dict) -> EmailMessage:
        mail = EmailMessage()
        mail["From"] = self.sender
        mail["To"] = message["to"]
        mail["Subject"] = message.get("subject") or "(no subject)"
        domain = self.sender.rsplit("@", 1)[-1].strip("> ") or "booking-autopilot.local"
        mail["Message-ID"] = make_msgid(idstring=message["id"], domain=domain)
        mail.set_content(message["body"])
        attachment = message.get("attachment")
        if attachment:
            mail.add_attachment(
                attachment["content"].encode("utf-8"),
                maintype="text",
                subtype="calendar",
                filename=attachment.get("filename", "booking.ics"),
                params={"method": attachment.get("method", "PUBLISH")},
            )
        return mail

    def _connect(self):
        if self.factory is not None:
            return self.factory(self.host, self.port, timeout=self.timeout)
        if self.security == "ssl":
            return smtplib.SMTP_SSL(
                self.host, self.port, timeout=self.timeout, context=ssl.create_default_context()
            )
        return smtplib.SMTP(self.host, self.port, timeout=self.timeout)

    def send(self, message: dict) -> Delivery:
        mail = self.build(message)
        try:
            client = self._connect()
            try:
                if self.security == "starttls":
                    client.starttls(context=ssl.create_default_context())
                if self.user:
                    client.login(self.user, self.password)
                client.send_message(mail)
            finally:
                try:
                    client.quit()
                except (smtplib.SMTPException, OSError):
                    pass
        except (smtplib.SMTPException, OSError) as exc:
            raise DeliveryError(f"SMTP send failed: {exc}") from exc
        return Delivery(self.channel, self.provider, str(mail["Message-ID"]))
