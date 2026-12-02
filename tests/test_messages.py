from datetime import datetime, timedelta, timezone

import pytest

from booking_autopilot.llm import LLMError
from booking_autopilot.messages import (
    DEFAULT_TEMPLATES,
    KINDS,
    MessageError,
    context,
    parse_rewrite,
    render,
    rewrite,
    when_label,
)
from booking_autopilot.timeutil import get_zone

from .conftest import FakeLLM, customer

UTC = timezone.utc
TUE10 = datetime(2026, 12, 8, 10, tzinfo=UTC)


@pytest.fixture
def booking(engine):
    return engine.book("assessment", TUE10, customer(), notify=False)


def test_every_kind_renders(cfg, booking):
    values = context(cfg, booking, extra={"previous_when": "Monday at 09:00"})
    for kind in KINDS:
        out = render(cfg, kind, values)
        assert out.subject and out.email and out.sms
        assert booking["id"] in out.email and booking["id"] in out.sms
        assert "$" not in out.email + out.sms + out.subject
        assert len(out.sms) <= cfg.sms_max_chars


def test_templates_have_no_em_or_en_dashes():
    text = repr(DEFAULT_TEMPLATES)
    assert "\u2014" not in text and "\u2013" not in text


def test_context_values(cfg, booking):
    values = context(cfg, booking)
    assert values["first_name"] == "Sara"
    assert values["date"] == "Tuesday 8 December 2026"
    assert values["time"] == "10:00"
    assert values["duration"] == "1h"
    assert values["location"] == "12 High Street, London N1 1AA"


def test_when_label():
    zone = get_zone("Europe/London")
    assert when_label(TUE10, TUE10 - timedelta(hours=2), zone) == "in 2 hours"
    assert when_label(TUE10, TUE10 - timedelta(hours=1), zone) == "in 1 hour"
    assert when_label(TUE10, TUE10 - timedelta(hours=24), zone) == "tomorrow"
    assert when_label(TUE10, TUE10 - timedelta(hours=72), zone) == "in 3 days"
    assert when_label(TUE10, TUE10 - timedelta(hours=8), zone) == "today"


def test_template_override_and_unknown_placeholder(cfg, booking):
    cfg.templates = {"reminder": {"sms": "See you $when_label, $first_name. Ref $ref"}}
    out = render(cfg, "reminder", context(cfg, booking, due=TUE10 - timedelta(hours=2)))
    assert out.sms == f"See you in 2 hours, Sara. Ref {booking['id']}"
    cfg.templates = {"reminder": {"sms": "Hi $nickname"}}
    with pytest.raises(MessageError, match="nickname"):
        render(cfg, "reminder", context(cfg, booking))
    with pytest.raises(MessageError, match="unknown message kind"):
        render(cfg, "birthday", context(cfg, booking))


def test_long_sms_is_truncated(cfg, booking):
    cfg.templates = {"reminder": {"sms": "x" * 500}}
    out = render(cfg, "reminder", context(cfg, booking))
    assert len(out.sms) == cfg.sms_max_chars and out.sms.endswith("...")


def good_rewrite(values):
    return {
        "subject": f"See you {values['date']} at {values['time']}",
        "email": (
            f"Hello Sara, all set for {values['date']} at {values['time']}. Ref {values['ref']}."
        ),
        "sms": f"All set: {values['date']} {values['time']}. Ref {values['ref']}",
    }


def test_rewrite_accepted_when_facts_survive(cfg, booking):
    cfg.llm_rewrite = True
    values = context(cfg, booking)
    llm = FakeLLM([good_rewrite(values)])
    out = rewrite(cfg, render(cfg, "confirmation", values), values, llm)
    assert out.rewritten and out.subject.startswith("See you")
    assert cfg.business.voice in llm.prompts[0]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(sms=r["sms"].replace("10:00", "11:00")),
        lambda r: r.update(email=r["email"] + " Pay at https://evil.example/pay"),
        lambda r: r.update(sms=r["sms"] + "x" * 400),
        lambda r: r.update(subject=""),
        lambda r: r.pop("sms"),
    ],
)
def test_rewrite_rejected_falls_back(cfg, booking, mutate):
    cfg.llm_rewrite = True
    values = context(cfg, booking)
    candidate = good_rewrite(values)
    mutate(candidate)
    template = render(cfg, "confirmation", values)
    out = rewrite(cfg, template, values, FakeLLM([candidate]))
    assert not out.rewritten and out == template


def test_rewrite_skipped_when_disabled_or_offline(cfg, booking):
    values = context(cfg, booking)
    template = render(cfg, "confirmation", values)
    llm = FakeLLM([good_rewrite(values)])
    assert rewrite(cfg, template, values, llm) == template  # llm_rewrite is off
    assert llm.prompts == []
    cfg.llm_rewrite = True
    assert rewrite(cfg, template, values, None) == template


def test_rewrite_provider_error_falls_back(cfg, booking):
    cfg.llm_rewrite = True
    values = context(cfg, booking)
    template = render(cfg, "confirmation", values)
    assert rewrite(cfg, template, values, FakeLLM([LLMError("rate limited")])) == template


def test_parse_rewrite_variants():
    assert parse_rewrite('```json\n{"subject": "a", "email": "b", "sms": "c"}\n```') == (
        "a",
        "b",
        "c",
    )
    assert parse_rewrite("not json") is None
    assert parse_rewrite("") is None
    assert parse_rewrite('["a"]') is None
    assert parse_rewrite('{"subject": 1, "email": "b", "sms": "c"}') is None


def test_engine_uses_rewrite_when_enabled(cfg, store):
    from booking_autopilot.engine import Engine

    from .conftest import NOW

    cfg.llm_rewrite = True
    responses = []

    class Router(FakeLLM):
        def complete(self, prompt, *, system="", max_tokens=1500):
            responses.append(prompt)
            return ""

    engine = Engine(cfg, store, now=NOW, llm=Router())
    engine.book("assessment", TUE10, customer(sms_ok=False))
    assert responses  # the model was asked
    assert all(not m["rewritten"] for m in store.outbox.values())
