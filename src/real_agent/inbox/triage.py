"""Step 1 of handling an inquiry: understand it."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from real_agent.config import Settings
from real_agent.inbox.context import InquiryContext
from real_agent.inbox.llm import call_structured

INTENTS = [
    "showing_request",
    "property_question",
    "offer_or_negotiation",
    "seller_inquiry",
    "follow_up_existing",
    "financing_question",
    "spam_or_vendor",
    "other",
]

TRIAGE_TOOL = {
    "name": "record_triage",
    "description": "Record your assessment of the inbound inquiry.",
    "input_schema": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "One or two sentences a busy realtor can read in five seconds.",
            },
            "intent": {"type": "string", "enum": INTENTS},
            "urgency": {
                "type": "string",
                "enum": ["high", "medium", "low"],
                "description": "high = reply within the hour (time-bound request, competing agents, "
                "a client waiting on a promise); medium = today; low = whenever.",
            },
            "lead_temperature": {"type": "string", "enum": ["hot", "warm", "cold", "not_a_lead"]},
            "questions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Each distinct question the sender asked, in plain words.",
            },
            "key_facts": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Useful facts from the message or CRM: timeline, pre-approval, budget, "
                "who else is involved, promises the realtor made.",
            },
            "needs_realtor": {
                "type": "boolean",
                "description": "True if a person must handle this: negotiation, pricing opinion, "
                "a broken promise, legal/disclosure questions, anything the CRM can't answer.",
            },
            "needs_realtor_reason": {"type": "string"},
            "reply_recommended": {"type": "boolean"},
        },
        "required": [
            "summary",
            "intent",
            "urgency",
            "lead_temperature",
            "questions",
            "key_facts",
            "needs_realtor",
            "reply_recommended",
        ],
    },
}

TRIAGE_SYSTEM = """\
You triage inbound messages for a real estate agent. You are given the message, any matching \
CRM record (with past activity and deals), whether the property is one of the agent's own \
listings, and the agent's profile.

Be accurate and conservative. Use only facts in the input. If the sender is an existing \
client, read their history: a message that follows up on something the agent promised \
and didn't deliver is high urgency and needs the realtor. Vendor pitches and spam are \
not leads and need no reply."""


@dataclass
class Triage:
    summary: str
    intent: str
    urgency: str
    lead_temperature: str
    questions: list[str] = field(default_factory=list)
    key_facts: list[str] = field(default_factory=list)
    needs_realtor: bool = False
    needs_realtor_reason: str | None = None
    reply_recommended: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def triage(client: Any, settings: Settings, ctx: InquiryContext) -> tuple[Triage, dict[str, int]]:
    data, tokens = call_structured(
        client,
        settings,
        system=TRIAGE_SYSTEM,
        user=json.dumps(ctx.to_prompt_dict(), indent=2, default=str),
        tool=TRIAGE_TOOL,
    )
    allowed = Triage.__dataclass_fields__.keys()
    return Triage(**{k: v for k, v in data.items() if k in allowed}), tokens
