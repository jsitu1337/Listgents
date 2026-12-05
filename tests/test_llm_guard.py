"""Out-of-credit alerts: the app keeps working on the stand-in and emails NOTIFY_EMAIL."""

import sys
from pathlib import Path

import anthropic
import httpx
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_resend import make  # noqa: E402

from listgents.app.db import Event  # noqa: E402
from listgents.app.llm_guard import GuardedLLM, is_billing_error  # noqa: E402

REQ = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def api_error(cls, status, message, kind="invalid_request_error"):
    body = {"type": "error", "error": {"type": kind, "message": message}}
    return cls(message, response=httpx.Response(status, request=REQ, json=body), body=body)


OUT = api_error(anthropic.BadRequestError, 400,
                "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing.")


class FlakyClient:
    """Raises `error` until `fixed` is set."""

    def __init__(self, error):
        self.error, self.fixed, self.calls = error, False, 0
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        if not self.fixed:
            raise self.error
        return "claude-answer"


class StandIn:
    def __init__(self):
        self.messages = self

    def create(self, **kw):
        return "stand-in-answer"


def test_recognizes_billing_errors_only():
    assert is_billing_error(OUT)
    assert is_billing_error(api_error(anthropic.PaymentRequiredError, 402, "Payment required", "billing_error"))
    assert not is_billing_error(api_error(anthropic.BadRequestError, 400, "max_tokens: too large"))
    assert not is_billing_error(api_error(anthropic.RateLimitError, 429, "rate limited", "rate_limit_error"))
    assert not is_billing_error(ValueError("credit balance"))


def test_guard_falls_back_then_recovers():
    outs, backs = [], []
    real = FlakyClient(OUT)
    g = GuardedLLM(real, StandIn(), on_out=outs.append, on_back=lambda: backs.append(1))
    assert g.messages.create(model="m") == "stand-in-answer" and g.out_of_credit
    assert len(outs) == 1
    real.fixed = True
    assert g.messages.create(model="m") == "claude-answer" and not g.out_of_credit and backs == [1]
    # other errors still surface
    real.fixed, real.error = False, api_error(anthropic.RateLimitError, 429, "slow down", "rate_limit_error")
    try:
        g.messages.create(model="m")
        raise AssertionError("expected RateLimitError")
    except anthropic.RateLimitError:
        pass


def test_app_emails_founder_once_then_when_back(tmp_path):
    app, c, fake = make(tmp_path, anthropic_api_key="sk-ant-test", notify_email="jason@listgents.com")
    svc = app.state.svc
    assert isinstance(svc.llm, GuardedLLM)
    real = FlakyClient(OUT)
    svc.llm.client = real
    for _ in range(3):  # three calls while out: one email
        svc.llm.messages.create(model="m", max_tokens=10, messages=[{"role": "user", "content": "hi"}])
    alerts = [m for m in fake.sent if m["to"] == ["jason@listgents.com"]]
    assert len(alerts) == 1 and "out of credit" in alerts[0]["subject"]
    assert "platform.claude.com/settings/billing" in alerts[0]["text"]
    real.fixed = True
    assert svc.llm.messages.create(model="m", max_tokens=10, messages=[]) == "claude-answer"
    alerts = [m for m in fake.sent if m["to"] == ["jason@listgents.com"]]
    assert len(alerts) == 2 and "working again" in alerts[1]["subject"]
    with app.state.db.session() as s:
        kinds = [e.kind for e in s.scalars(select(Event).where(Event.kind.like("llm_%")))]
    assert kinds.count("llm_out_of_credit") == 1 and kinds.count("llm_credit_back") == 1


def test_no_guard_without_a_key(tmp_path):
    app, c, fake = make(tmp_path)
    assert not isinstance(app.state.svc.llm, GuardedLLM)
