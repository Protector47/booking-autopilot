import pytest
import requests

from booking_autopilot.llm import (
    AnthropicProvider,
    LLMError,
    OfflineProvider,
    OpenAIProvider,
    get_provider,
    safe_complete,
)

from .conftest import FakeResponse, FakeSession


def test_auto_falls_back_to_offline():
    assert isinstance(get_provider("auto"), OfflineProvider)
    assert get_provider("offline").complete("x") == ""


def test_auto_prefers_anthropic(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    assert isinstance(get_provider("auto"), OpenAIProvider)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert isinstance(get_provider("auto"), AnthropicProvider)


def test_named_provider_without_key_fails():
    with pytest.raises(LLMError):
        get_provider("anthropic")
    with pytest.raises(LLMError, match="unknown provider"):
        get_provider("parrot")


def test_anthropic_request_shape():
    session = FakeSession([FakeResponse(200, {"content": [{"type": "text", "text": "hello"}]})])
    provider = AnthropicProvider(api_key="k", session=session)
    assert provider.complete("hi", system="sys") == "hello"
    call = session.calls[0]
    assert call["headers"]["x-api-key"] == "k"
    assert call["json"]["system"] == "sys"


def test_openai_request_shape():
    payload = {"choices": [{"message": {"content": "hey"}}]}
    session = FakeSession([FakeResponse(200, payload)])
    provider = OpenAIProvider(api_key="k", session=session)
    assert provider.complete("hi") == "hey"
    assert session.calls[0]["url"].endswith("/chat/completions")


def test_safe_complete_swallows_errors():
    session = FakeSession(exc=requests.ConnectionError("down"))
    provider = AnthropicProvider(api_key="k", session=session)
    assert safe_complete(provider, "hi") == ""
