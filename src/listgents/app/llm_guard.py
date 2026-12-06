"""Keeps Listgents working when the Claude API runs out of credit, and tells the founder.

The Claude client is wrapped so that a billing error (no credit left, a spend limit reached, the
organization on hold) never stops a vendor reply from being read or a draft from being written: that
one call falls back to the rule-based stand-in, and an email goes to NOTIFY_EMAIL. Repeat emails are
held back for ALERT_EVERY while the problem lasts, and a short "Claude is back" email goes out once a
call succeeds again.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Callable

log = logging.getLogger("listgents.llm")

ALERT_EVERY = timedelta(hours=12)
BILLING_ERROR_NAMES = ("PaymentRequiredError", "EnforcedSpendLimitReachedError", "ContractSpendLimitReachedError",
                       "LinkedOrganizationSpendLimitReachedError", "OrganizationOnHoldError")
BILLING_PHRASES = ("credit balance", "billing", "spend limit", "insufficient credit", "out of credit")


def is_billing_error(e: BaseException) -> bool:
    """True when the API refused because of credit or billing, not because of a bad request or an outage."""
    try:
        import anthropic
    except ImportError:  # pragma: no cover
        anthropic = None
    if anthropic is not None:
        types = tuple(t for t in (getattr(anthropic, n, None) for n in BILLING_ERROR_NAMES) if isinstance(t, type))
        if types and isinstance(e, types):
            return True
    if getattr(e, "status_code", None) == 402:
        return True
    body = getattr(e, "body", None)
    kind = (body or {}).get("error", {}).get("type") if isinstance(body, dict) else None
    if kind == "billing_error":
        return True
    status = getattr(e, "status_code", None)
    return status in (400, 403) and any(p in str(e).lower() for p in BILLING_PHRASES)


class _Messages:
    def __init__(self, guard: "GuardedLLM"):
        self._g = guard

    def create(self, **kwargs) -> Any:
        return self._g._create(**kwargs)


class GuardedLLM:
    """Looks like an anthropic.Anthropic client (only .messages.create is used)."""

    def __init__(self, client: Any, fallback: Any, on_out: Callable[[BaseException], None] | None = None,
                 on_back: Callable[[], None] | None = None):
        self.client, self.fallback = client, fallback
        self.on_out, self.on_back = on_out, on_back
        self.out_of_credit = False
        self.messages = _Messages(self)

    def _create(self, **kwargs) -> Any:
        from listgents.app.costs import CostCapReached

        try:
            response = self.client.messages.create(**kwargs)
        except CostCapReached as e:  # this listing spent its API budget: the stand-in carries on for free
            log.info("%s Using the rule-based stand-in.", e)
            return self.fallback.messages.create(**kwargs)
        except Exception as e:
            if not is_billing_error(e):
                raise
            log.warning("Claude API refused for billing (%s); using the rule-based stand-in", e)
            first = not self.out_of_credit
            self.out_of_credit = True
            if self.on_out:
                try:
                    self.on_out(e)  # throttled by the callback; called each time so a restart still alerts
                except Exception:  # the alert must never break the work
                    log.exception("Could not send the out-of-credit alert")
            if first:
                log.warning("Claude marked out of credit")
            return self.fallback.messages.create(**kwargs)
        if self.out_of_credit:
            self.out_of_credit = False
            if self.on_back:
                try:
                    self.on_back()
                except Exception:
                    log.exception("Could not send the Claude-is-back note")
        return response


def attach_alerts(svc, database, cfg) -> None:
    """Wrap svc.llm (when it is the real API) and email NOTIFY_EMAIL when credit runs out."""
    if not cfg.llm_live or isinstance(svc.llm, GuardedLLM):
        return
    from sqlalchemy import select

    from listgents.app.db import Event, log_event, now
    from listgents.app.mock_llm import MockAnthropic

    to = cfg.notify_email or cfg.support_email

    def last(db, kind):
        return db.scalar(select(Event).where(Event.kind == kind).order_by(Event.at.desc()).limit(1))

    def on_out(e: BaseException) -> None:
        with database.session() as db:
            prev, back = last(db, "llm_out_of_credit"), last(db, "llm_credit_back")
            ongoing = prev is not None and (back is None or back.at < prev.at)
            if ongoing and now() - prev.at < ALERT_EVERY:
                return
            status = svc.outbox.send_system(
                to, "Listgents: Claude API is out of credit",
                "The Claude API just refused a request because the account is out of credit or hit a spend limit.\n\n"
                f"Error: {str(e)[:300]}\n\n"
                "Listgents keeps running: vendor replies are still received and drafts still get written, but by "
                "the basic rule-based stand-in, so quote reading will be less accurate until this is fixed.\n\n"
                "To fix it, either:\n"
                "- wait for your Max plan's monthly API credit to refresh, or\n"
                "- add prepaid credits in the Claude Console: https://platform.claude.com/settings/billing\n\n"
                "You'll get a note when Claude is working again. Another alert follows only if it's still out in "
                "12 hours.")
            log_event(db, "llm_out_of_credit", "system", None, None, error=str(e)[:300], alert=status)
            db.commit()

    def on_back() -> None:
        with database.session() as db:
            prev, back = last(db, "llm_out_of_credit"), last(db, "llm_credit_back")
            if prev is None or (back is not None and back.at > prev.at):
                return
            status = svc.outbox.send_system(
                to, "Listgents: Claude API is working again",
                "Good news: the Claude API is answering again, so Listgents is back to reading vendor replies "
                "and writing drafts with Claude.")
            log_event(db, "llm_credit_back", "system", None, None, alert=status)
            db.commit()

    from listgents.app.costs import MeteredLLM

    svc.llm = GuardedLLM(MeteredLLM(svc.llm, cfg, svc), MockAnthropic(), on_out=on_out, on_back=on_back)
