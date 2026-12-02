"""Step 2: draft a reply in the realtor's voice."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from real_agent.config import Settings
from real_agent.inbox.context import InquiryContext
from real_agent.inbox.llm import call_structured
from real_agent.inbox.triage import Triage

DRAFT_TOOL = {
    "name": "draft_reply",
    "description": "Return the reply to send back to the sender.",
    "input_schema": {
        "type": "object",
        "properties": {
            "subject": {"type": "string", "description": "Email subject. Omit for SMS."},
            "body": {"type": "string"},
            "answered_questions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Questions this reply answers, each with the source of the answer.",
            },
            "deferred_questions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Questions this reply does NOT answer and leaves for the realtor.",
            },
        },
        "required": ["body", "answered_questions", "deferred_questions"],
    },
}

DRAFT_SYSTEM = """\
You write replies to real estate leads on behalf of the agent described in `realtor`, in \
their tone. The reply may be sent automatically, so it must be safe to send as written.

Rules:
- Only state facts found in the input (the agent's own listing data, CRM history, the \
agent's profile). Never guess availability, prices, HOA fees, rents, zoning, square footage \
or condition for a property that is not in `own_listing`.
- Never give an opinion on price, what a seller would accept, or negotiation strategy. Say \
the agent will follow up personally.
- Fair housing: do not describe neighborhoods, safety, crime, schools, or who lives in an \
area, and do not steer. If asked, say you can't characterize those, and point them to \
objective sources (the local police department's public crime data, the school district's \
own website).
- Answer what you can, and say plainly the agent will follow up on the rest.
- Propose next steps that use the agent's stated showing availability.
- SMS: under 320 characters, no signature block, no links. Email: short paragraphs, end \
with the agent's signature.
- Write like a person, not a template. No "I hope this email finds you well."
"""


@dataclass
class Draft:
    channel: str
    body: str
    subject: str | None = None
    to: str | None = None
    answered_questions: list[str] = field(default_factory=list)
    deferred_questions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def draft_reply(
    client: Any, settings: Settings, ctx: InquiryContext, tri: Triage
) -> tuple[Draft, dict[str, int]]:
    payload = {
        **ctx.to_prompt_dict(),
        "triage": tri.to_dict(),
        "reply_channel": ctx.inquiry.channel,
    }
    data, tokens = call_structured(
        client,
        settings,
        system=DRAFT_SYSTEM,
        user=json.dumps(payload, indent=2, default=str),
        tool=DRAFT_TOOL,
    )
    inq = ctx.inquiry
    subject = data.get("subject")
    if inq.channel == "email" and not subject:
        subject = "Re: " + (inq.subject or "Your inquiry")
    return (
        Draft(
            channel=inq.channel,
            body=data["body"].strip(),
            subject=subject if inq.channel == "email" else None,
            to=inq.email if inq.channel == "email" else inq.phone,
            answered_questions=data.get("answered_questions", []),
            deferred_questions=data.get("deferred_questions", []),
        ),
        tokens,
    )
