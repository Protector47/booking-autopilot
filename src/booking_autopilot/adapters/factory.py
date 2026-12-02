"""Build notifiers on demand so a missing credential only affects its channel."""

from __future__ import annotations

from collections.abc import Callable

from .base import NotConfigured, Notifier
from .smtp import SMTPNotifier
from .twilio import TwilioNotifier

BUILDERS: dict[str, Callable[[], Notifier]] = {
    "email": SMTPNotifier,
    "sms": TwilioNotifier,
}


class NotifierRegistry:
    """Caches one notifier per channel and remembers why a channel is unavailable."""

    def __init__(self, builders: dict[str, Callable[[], Notifier]] | None = None):
        self.builders = builders or BUILDERS
        self._cache: dict[str, Notifier] = {}
        self.unavailable: dict[str, str] = {}

    def get(self, channel: str) -> Notifier:
        if channel in self._cache:
            return self._cache[channel]
        if channel in self.unavailable:
            raise NotConfigured(self.unavailable[channel])
        builder = self.builders.get(channel)
        if builder is None:
            raise NotConfigured(f"no adapter for channel '{channel}'")
        try:
            notifier = builder()
        except NotConfigured as exc:
            self.unavailable[channel] = str(exc)
            raise
        self._cache[channel] = notifier
        return notifier


def channel_status() -> dict[str, str]:
    """Report which channels have credentials, without sending anything."""
    status = {}
    for channel, builder in BUILDERS.items():
        try:
            builder()
            status[channel] = "configured"
        except NotConfigured as exc:
            status[channel] = f"not configured: {exc}"
    return status
