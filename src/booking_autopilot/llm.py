"""LLM providers.

Every generator in this package works without a model: the offline provider
returns an empty string and callers fall back to deterministic templates.
When a key is present, prompts ask for JSON and the result is validated before
use, so a malformed response degrades to the template path instead of failing.
"""

from __future__ import annotations

import logging
import os
from abc import ABC, abstractmethod
from typing import Any

import requests

PROVIDER_NAMES = ("auto", "anthropic", "openai", "offline")
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_DEFAULT_MODEL = "claude-sonnet-4-5"
OPENAI_DEFAULT_MODEL = "gpt-4o-mini"
OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """Raised when a provider cannot return a completion."""


class LLMProvider(ABC):
    name = "base"
    is_offline = False

    @abstractmethod
    def complete(self, prompt: str, *, system: str = "", max_tokens: int = 1500) -> str:
        """Return the model's text for one prompt."""


class OfflineProvider(LLMProvider):
    name = "offline"
    is_offline = True

    def complete(self, prompt: str, *, system: str = "", max_tokens: int = 1500) -> str:
        return ""


class AnthropicProvider(LLMProvider):
    name = "anthropic"

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        session: Any = None,
        timeout: int = 60,
    ):
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        if not self.api_key:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        self.model = model or os.environ.get("ANTHROPIC_MODEL", ANTHROPIC_DEFAULT_MODEL)
        self.session = session or requests.Session()
        self.timeout = timeout

    def complete(self, prompt: str, *, system: str = "", max_tokens: int = 1500) -> str:
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            payload["system"] = system
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        try:
            resp = self.session.post(
                ANTHROPIC_URL, headers=headers, json=payload, timeout=self.timeout
            )
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            raise LLMError(f"anthropic request failed: {exc}") from exc
        blocks = data.get("content", [])
        return "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()


class OpenAIProvider(LLMProvider):
    """OpenAI chat completions, or any compatible server via OPENAI_BASE_URL."""

    name = "openai"

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        session: Any = None,
        timeout: int = 60,
    ):
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        if not self.api_key:
            raise LLMError("OPENAI_API_KEY is not set")
        self.model = model or os.environ.get("OPENAI_MODEL", OPENAI_DEFAULT_MODEL)
        self.base_url = base_url or os.environ.get("OPENAI_BASE_URL", OPENAI_DEFAULT_BASE)
        self.base_url = self.base_url.rstrip("/")
        self.session = session or requests.Session()
        self.timeout = timeout

    def complete(self, prompt: str, *, system: str = "", max_tokens: int = 1500) -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {"model": self.model, "messages": messages, "max_tokens": max_tokens}
        try:
            resp = self.session.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            raise LLMError(f"openai request failed: {exc}") from exc
        try:
            return str(data["choices"][0]["message"]["content"]).strip()
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("unexpected openai response shape") from exc


def get_provider(name: str | None = None, model: str | None = None) -> LLMProvider:
    """Return a provider by name.

    "auto" picks Anthropic, then OpenAI, based on which key is set, and falls
    back to offline. A named provider raises LLMError if it cannot start.
    """
    key = (name or "auto").lower()
    if key == "offline":
        return OfflineProvider()
    if key == "anthropic":
        return AnthropicProvider(model=model)
    if key == "openai":
        return OpenAIProvider(model=model)
    if key == "auto":
        if os.environ.get("ANTHROPIC_API_KEY"):
            return AnthropicProvider(model=model)
        if os.environ.get("OPENAI_API_KEY"):
            return OpenAIProvider(model=model)
        return OfflineProvider()
    raise LLMError(f"unknown provider '{name}', choose one of {', '.join(PROVIDER_NAMES)}")


def safe_complete(
    llm: LLMProvider, prompt: str, *, system: str = "", max_tokens: int = 1500
) -> str:
    """Call the model, returning an empty string on any provider error.

    Generators treat an empty string as "use the template", so one flaky API
    call never kills a long pipeline run.
    """
    if llm.is_offline:
        return ""
    try:
        return llm.complete(prompt, system=system, max_tokens=max_tokens)
    except LLMError as exc:
        log.warning("LLM call failed, using template fallback: %s", exc)
        return ""
