"""Notifier interface shared by email and SMS adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


class NotConfigured(RuntimeError):
    """The channel has no credentials. The message stays queued."""


class DeliveryError(RuntimeError):
    """The provider rejected or failed the send. The message may be retried."""


@dataclass
class Delivery:
    channel: str
    provider: str
    provider_id: str = ""


class Notifier(ABC):
    channel = "base"
    provider = "base"

    @abstractmethod
    def send(self, message: dict) -> Delivery:
        """Deliver one outbox entry or raise DeliveryError / NotConfigured."""
