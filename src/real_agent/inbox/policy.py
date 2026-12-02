"""Step 3: decide whether a draft can go out on its own.

This is deliberately plain code, not a model call: the rules that protect the
realtor (fair housing, price talk, texting consent) should be predictable and
easy to audit. The model can be wrong; these checks are the backstop.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from real_agent.inbox.replies import Draft
from real_agent.inbox.triage import Triage
from real_agent.models import Inquiry

MODES = ("draft_only", "auto_safe")

# Intents that are safe to answer automatically when nothing else is flagged.
AUTO_SAFE_INTENTS = {"showing_request"}

# Topics that commonly raise fair housing concerns when an agent characterizes them.
FAIR_HOUSING_PATTERNS = [
    r"\bsafe(ty)?\b",
    r"\bcrime\b",
    r"\bdangerous\b",
    r"\bschools?\b",
    r"\bschool district\b",
    r"\bfamil(y|ies)[- ]friendly\b",
    r"\bfor families\b",
    r"\bdemographics?\b",
    r"\bdivers(e|ity)\b",
    r"\b(church|churches|mosque|synagogue|temple)s?\b",
    r"\bethnic\b",
    r"\bkind of people\b",
    r"\bgood area\b",
    r"\bbad area\b",
    r"\bexclusive\b",
]

MONEY_PATTERNS = [
    r"\$\s?\d",
    r"\b\d+(\.\d+)?\s?(k|m|mm|million)\b",
    r"\b(offer|counter|negotiat\w*|accept|asking price|below asking|over asking|price reduction)\b",
]


def _hits(patterns: list[str], text: str) -> list[str]:
    found = []
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            found.append(m.group(0))
    return found


@dataclass
class Decision:
    action: str  # "auto_send" | "needs_approval" | "no_reply"
    reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def scan(inquiry: Inquiry, draft: Draft | None) -> list[str]:
    """Return guardrail flags for an inquiry and its draft reply."""
    flags = []
    asked = _hits(FAIR_HOUSING_PATTERNS, inquiry.message)
    if asked:
        flags.append(f"fair_housing_topic_in_inquiry: {', '.join(asked)}")
    if draft:
        # In the draft, pointing to objective sources is fine; characterizing is not.
        # We can't tell the difference reliably with regex, so any hit means a human looks.
        said = _hits(FAIR_HOUSING_PATTERNS, draft.body)
        if said:
            flags.append(f"fair_housing_language_in_draft: {', '.join(said)}")
        money = _hits(MONEY_PATTERNS, draft.body)
        if money:
            flags.append(f"price_or_terms_in_draft: {', '.join(money)}")
        if draft.channel == "sms" and not inquiry.sms_consent:
            flags.append("no_sms_consent")
        if draft.channel == "sms" and len(draft.body) > 320:
            flags.append("sms_too_long")
        if not draft.to:
            flags.append("no_reply_address")
    return flags


def decide(inquiry: Inquiry, tri: Triage, draft: Draft | None, mode: str = "draft_only") -> Decision:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")

    if tri.intent == "spam_or_vendor" or tri.lead_temperature == "not_a_lead":
        return Decision("no_reply", ["Not a lead (spam or vendor pitch)."])
    if not tri.reply_recommended or draft is None:
        return Decision("needs_approval", ["Triage did not recommend an automatic reply."])

    flags = scan(inquiry, draft)
    reasons = []
    if mode == "draft_only":
        reasons.append("Draft-only mode: every reply waits for the realtor.")
    if tri.needs_realtor:
        reasons.append("Needs the realtor: " + (tri.needs_realtor_reason or "flagged in triage."))
    if tri.intent not in AUTO_SAFE_INTENTS:
        reasons.append(f"Intent '{tri.intent}' is not on the auto-reply list.")
    if draft.deferred_questions:
        reasons.append(f"{len(draft.deferred_questions)} question(s) left for the realtor.")
    if flags:
        reasons.append("Guardrail flags raised.")

    if reasons:
        return Decision("needs_approval", reasons, flags)
    return Decision("auto_send", ["Safe showing request with no flags."], flags)
