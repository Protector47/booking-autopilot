from __future__ import annotations

import json
import shutil
import socket
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

from booking_autopilot.config import load_config
from booking_autopilot.engine import Engine
from booking_autopilot.llm import LLMProvider
from booking_autopilot.store import Store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
# Monday 7 December 2026, 08:00 in London (UTC+0 in winter).
NOW = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any real socket connection in a test is a bug."""

    def guard(*args, **kwargs):
        raise RuntimeError("network access is disabled in tests")

    monkeypatch.setattr(socket.socket, "connect", guard)
    for name in (
        "SMTP_HOST",
        "SMTP_FROM",
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_FROM",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_ACCESS_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def workdir(tmp_path) -> Path:
    for name in ("booking-autopilot.yaml", "busy.ics", "busy.yaml"):
        shutil.copy(EXAMPLES / name, tmp_path / name)
    return tmp_path


@pytest.fixture
def cfg(workdir):
    return load_config(workdir / "booking-autopilot.yaml")


@pytest.fixture
def store(cfg):
    return Store(cfg.state_dir).load()


@pytest.fixture
def engine(cfg, store):
    eng = Engine(cfg, store, now=NOW, actor="test")
    eng.sync()
    return eng


def customer(name="Sara Khan", email="sara@example.com", phone="+447700900123", sms_ok=True):
    return {"name": name, "email": email, "phone": phone, "sms_ok": sms_ok}


class FakeLLM(LLMProvider):
    name = "fake"
    is_offline = False

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.prompts: list[str] = []

    def complete(self, prompt: str, *, system: str = "", max_tokens: int = 1500) -> str:
        self.prompts.append(prompt)
        if not self.responses:
            return ""
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, str) else json.dumps(value)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")


class FakeSession:
    def __init__(self, responses=None, exc=None):
        self.responses = list(responses or [FakeResponse()])
        self.exc = exc
        self.calls: list[dict] = []

    def _next(self):
        if self.exc:
            raise self.exc
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]

    def post(self, url, **kwargs):
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self._next()

    def get(self, url, **kwargs):
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self._next()
