"""Inquiry pipeline: parse -> match -> triage -> draft -> guardrails -> send or queue."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from real_agent.config import Settings
from real_agent.connectors.base import CRMConnector
from real_agent.inbox.context import InquiryContext, build_context, load_realtor_profile
from real_agent.inbox.policy import Decision, decide
from real_agent.inbox.queue import ApprovalQueue, DryRunSender, Sender
from real_agent.inbox.replies import Draft, draft_reply
from real_agent.inbox.triage import Triage, triage
from real_agent.models import Inquiry
from real_agent.tools import ToolExecutor


@dataclass
class ProcessedInquiry:
    inquiry: Inquiry
    context: InquiryContext
    triage: Triage
    draft: Draft | None
    decision: Decision
    status: str  # "sent" | "pending" | "ignored"
    tokens: dict[str, int]


class InquiryPipeline:
    def __init__(
        self,
        connector: CRMConnector,
        client: Any = None,
        settings: Settings | None = None,
        realtor: dict[str, Any] | None = None,
        mode: str = "draft_only",
        queue: ApprovalQueue | None = None,
        sender: Sender | None = None,
        today: date | None = None,
    ):
        self.settings = settings or Settings.from_env()
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=self.settings.api_key)
        self.client = client
        self.connector = connector
        self.executor = ToolExecutor(connector, today=today)
        self.realtor = realtor or load_realtor_profile()
        self.mode = mode
        self.queue = queue or ApprovalQueue()
        self.sender = sender or DryRunSender()

    def process(self, inquiry: Inquiry) -> ProcessedInquiry:
        tokens = {"input": 0, "output": 0}

        def add(t):
            tokens["input"] += t["input"]
            tokens["output"] += t["output"]

        ctx = build_context(self.connector, self.executor, inquiry, self.realtor)

        tri, t = triage(self.client, self.settings, ctx)
        add(t)

        draft = None
        if tri.reply_recommended and tri.intent != "spam_or_vendor":
            draft, t = draft_reply(self.client, self.settings, ctx, tri)
            add(t)

        decision = decide(inquiry, tri, draft, self.mode)

        item = {
            "id": inquiry.id,
            "inquiry": inquiry.to_dict(),
            "contact": ctx.contact.name if ctx.contact else None,
            "contact_id": ctx.contact.id if ctx.contact else None,
            "matched_by": ctx.matched_by,
            "listing": ctx.listing.address if ctx.listing else None,
            "triage": tri.to_dict(),
            "draft": draft.to_dict() if draft else None,
            "decision": decision.to_dict(),
            "mode": self.mode,
        }

        if decision.action == "auto_send":
            body = draft.body
            disclosure = self.realtor.get("ai_disclosure")
            if disclosure:
                body = f"{body}\n\n{disclosure}"
                item["draft"]["body"] = body
            item["message_id"] = self.sender.send(
                channel=draft.channel, to=draft.to, body=body, subject=draft.subject
            )
            item["status"] = "sent"
        elif decision.action == "no_reply":
            item["status"] = "ignored"
        else:
            item["status"] = "pending"

        self.queue.record(inquiry.id, item)
        return ProcessedInquiry(inquiry, ctx, tri, draft, decision, item["status"], tokens)
