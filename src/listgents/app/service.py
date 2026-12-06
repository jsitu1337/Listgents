"""The work done on each inquiry, and the realtor's approve / edit / reject actions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from listgents.app.config import AppConfig
from listgents.app.crm import DbCRMConnector, connector_for
from listgents.app.db import InquiryRow, Realtor, log_event, new_id, now
from listgents.app.ingest import current_consent
from listgents.app.mock_llm import MockAnthropic
from listgents.app.senders import Outbox, Outgoing
from listgents.config import Settings
from listgents.inbox.context import build_context
from listgents.inbox.policy import decide, scan
from listgents.inbox.replies import Draft, draft_reply
from listgents.inbox.triage import triage
from listgents.models import Activity, Inquiry
from listgents.tools import ToolExecutor

URGENCY_RANK = {"high": 0, "medium": 1, "low": 2}


def llm_client(cfg: AppConfig) -> Any:
    if cfg.llm_live:
        import anthropic

        return anthropic.Anthropic(api_key=cfg.anthropic_api_key)
    return MockAnthropic()


def llm_settings(cfg: AppConfig) -> Settings:
    return Settings(api_key=cfg.anthropic_api_key or "mock", model=cfg.model)


def row_to_inquiry(row: InquiryRow) -> Inquiry:
    return Inquiry(
        id=row.id, source=row.source, channel=row.channel, received_at=row.received_at,
        message=row.message, name=row.name, email=row.email, phone=row.phone,
        property_address=row.property_address, property_url=row.property_url,
        subject=row.subject, sms_consent=row.sms_consent,
    )


@dataclass
class Services:
    cfg: AppConfig
    llm: Any
    outbox: Outbox

    @classmethod
    def from_config(cls, cfg: AppConfig) -> "Services":
        return cls(cfg, llm_client(cfg), Outbox(cfg))


def process_inquiry(db: Session, svc: Services, inquiry_id: str, today: date | None = None) -> InquiryRow:
    row = db.get(InquiryRow, inquiry_id)
    if row is None:
        raise LookupError(f"No inquiry {inquiry_id}")
    if row.status not in ("received", "processing", "error"):
        return row  # already handled; jobs can be retried safely
    realtor = db.get(Realtor, row.realtor_id)
    row.status = "processing"
    db.flush()

    connector = connector_for(db, svc.cfg, realtor.id)
    executor = ToolExecutor(connector, today=today)
    inquiry = row_to_inquiry(row)
    if row.channel == "sms":
        inquiry.sms_consent = current_consent(db, realtor.id, row.phone) == "granted"
    elif row.phone:
        inquiry.sms_consent = current_consent(db, realtor.id, row.phone) == "granted"

    ctx = build_context(connector, executor, inquiry, realtor.profile())
    settings = llm_settings(svc.cfg)
    from listgents.app.costs import metered

    with metered(db, realtor.id, None, "buyer_inquiry"):
        tri, _ = triage(svc.llm, settings, ctx)
        draft = None
        if tri.reply_recommended and tri.intent != "spam_or_vendor":
            draft, _ = draft_reply(svc.llm, settings, ctx, tri)
    decision = decide(inquiry, tri, draft, realtor.mode)

    row.sms_consent = inquiry.sms_consent
    row.contact_ext_id = ctx.contact.id if ctx.contact else None
    row.contact_name = ctx.contact.name if ctx.contact else None
    row.matched_by = ctx.matched_by
    row.listing_address = ctx.listing.address if ctx.listing else None
    row.triage = tri.to_dict()
    row.draft = draft.to_dict() if draft else None
    row.decision = decision.to_dict()
    row.urgency_rank = URGENCY_RANK.get(tri.urgency, 3)
    row.llm_mode = "live" if svc.cfg.llm_live else "mock"
    log_event(db, "triaged", "worker", realtor.id, row.id, intent=tri.intent, urgency=tri.urgency, llm=row.llm_mode)
    log_event(db, "decided", "worker", realtor.id, row.id, action=decision.action, flags=decision.flags)

    if decision.action == "auto_send":
        body = draft.body
        if realtor.ai_disclosure:
            body = f"{body}\n\n{realtor.ai_disclosure}"
        msg = svc.outbox.send(db, realtor, Outgoing(draft.channel, draft.to, body, draft.subject),
                              purpose="reply", inquiry_id=row.id)
        if msg.status == "failed":
            row.status = "pending"
            row.error = f"Auto-send failed, waiting for you instead: {msg.error}"
            _alert_realtor(db, svc, realtor, row)
        else:
            row.status = "sent"
            _log_reply_in_crm(db, connector, row, body)
    elif decision.action == "no_reply":
        row.status = "ignored"
    else:
        row.status = "pending"
        _alert_realtor(db, svc, realtor, row)
    db.commit()
    return row


def _alert_realtor(db: Session, svc: Services, realtor: Realtor, row: InquiryRow) -> None:
    tri = row.triage or {}
    link = f"{svc.cfg.app_base_url}/i/{row.id}"
    who = row.contact_name or row.name or row.email or row.phone or "Someone"
    head = {"high": "Urgent", "medium": "New", "low": "New"}.get(tri.get("urgency"), "New")
    text = f"{head}: {who}. {tri.get('summary', '')}"
    text = (text[:200].rsplit(" ", 1)[0] + "...") if len(text) > 200 else text
    if realtor.phone:
        svc.outbox.send(db, realtor, Outgoing("sms", realtor.phone, f"{text} Review: {link}"),
                        purpose="review_alert", inquiry_id=row.id)
    else:
        svc.outbox.send(db, realtor, Outgoing("email", realtor.email, f"{text}\n\nReview and reply: {link}",
                                              subject=f"{head} lead: {who}"),
                        purpose="review_alert", inquiry_id=row.id)


def _log_reply_in_crm(db: Session, connector, row: InquiryRow, body: str) -> None:
    if not row.contact_ext_id:
        return
    if isinstance(connector, DbCRMConnector):
        connector.log_activity(Activity(
            id="act_" + new_id()[:12], contact_id=row.contact_ext_id,
            type="text" if row.channel == "sms" else "email", occurred_on=now().date(),
            summary=f"Replied to inquiry: {body[:160]}", direction="outbound"))
    elif hasattr(connector, "add_note"):
        try:
            connector.add_note(row.contact_ext_id, f"Reply sent by {row.channel} (via Listgents)", body)
            log_event(db, "crm_note_added", "system", row.realtor_id, row.id)
        except Exception as e:  # the reply already went out; don't fail the request over the log
            log_event(db, "crm_note_failed", "system", row.realtor_id, row.id, error=str(e)[:300])


class ActionError(ValueError):
    pass


def approve(db: Session, svc: Services, realtor: Realtor, inquiry_id: str, body: str | None = None,
            subject: str | None = None) -> InquiryRow:
    row = db.get(InquiryRow, inquiry_id)
    if row is None or row.realtor_id != realtor.id:
        raise ActionError("Not found.")
    if row.status != "pending":
        raise ActionError(f"This inquiry is already {row.status}.")
    draft = dict(row.draft or {})
    to = draft.get("to") or (row.email if row.channel == "email" else row.phone)
    if not to:
        raise ActionError("No address to reply to.")
    if row.channel == "sms" and current_consent(db, realtor.id, row.phone) != "granted":
        raise ActionError("This person hasn't agreed to texts (or replied STOP). Reply another way.")
    final = (body if body is not None else draft.get("body", "")).strip()
    if not final:
        raise ActionError("The reply is empty.")
    edited = final != (draft.get("body") or "").strip()
    subj = subject if subject is not None else draft.get("subject")
    msg = svc.outbox.send(db, realtor, Outgoing(row.channel, to, final, subj), purpose="reply",
                          inquiry_id=row.id, edited=edited)
    if msg.status == "failed":
        row.error = msg.error
        db.commit()
        raise ActionError(f"Sending failed: {msg.error}")
    draft.update({"body": final, "subject": subj, "edited": edited})
    row.draft = draft
    row.status = "sent"
    row.error = None
    log_event(db, "approved", f"realtor:{realtor.id}", realtor.id, row.id, edited=edited,
              flags_after_edit=scan(row_to_inquiry(row), Draft(channel=row.channel, body=final, to=to)))
    _log_reply_in_crm(db, connector_for(db, svc.cfg, realtor.id), row, final)
    db.commit()
    return row


def reject(db: Session, realtor: Realtor, inquiry_id: str, reason: str | None = None) -> InquiryRow:
    row = db.get(InquiryRow, inquiry_id)
    if row is None or row.realtor_id != realtor.id:
        raise ActionError("Not found.")
    if row.status != "pending":
        raise ActionError(f"This inquiry is already {row.status}.")
    row.status = "rejected"
    log_event(db, "rejected", f"realtor:{realtor.id}", realtor.id, row.id, reason=reason)
    db.commit()
    return row
