"""Turn webhook payloads into stored raw messages, inquiries and queued jobs.

Nothing slow happens here: the webhook must answer within a second or two.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parseaddr, parsedate_to_datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from listgents.app import vendor_inbox as vi
from listgents.app.db import Channel, Consent, InquiryRow, Job, RawMessage, Realtor, Vendor, log_event, now
from listgents.app.seed import e164
from listgents.inbox.parsers import RawEmail, RawSMS, parse_email, parse_sms
from listgents.models import Inquiry

STOP_WORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit"}
START_WORDS = {"start", "unstop", "yes"}
HELP_WORDS = {"help", "info"}

_FWD_MARKERS = re.compile(
    r"^-{2,}\s*Forwarded message\s*-{2,}\s*$|^-{2,}\s*Original Message\s*-{2,}\s*$|^Begin forwarded message:\s*$|^_{10,}\s*$",
    re.I | re.M,
)


@dataclass
class IngestResult:
    status: str  # created | vendor_reply | unmatched | duplicate | unknown_realtor | opt_out | opt_in | help | ignored
    inquiry_id: str | None = None
    realtor_id: str | None = None
    vendor_message_id: str | None = None
    sender: str | None = None  # for "unmatched": who wrote, and what they said
    text: str | None = None
    subject: str | None = None


def _unmatched(db: Session, realtor: Realtor, channel: str, sender: str, text: str, subject: str = "") -> IngestResult:
    """Someone who isn't one of the agent's vendors wrote in. With leads off, we just tell the agent."""
    log_event(db, "inbound_unmatched", "webhook", realtor.id, None, channel=channel, sender=sender,
              preview=(text or "")[:200])
    db.commit()
    return IngestResult("unmatched", realtor_id=realtor.id, sender=sender, text=text, subject=subject)


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def unwrap_forward(body: str) -> tuple[str, str, str] | None:
    """If an email is a manual forward, return (original_from, original_subject, original_body)."""
    m = _FWD_MARKERS.search(body)
    if not m:
        return None
    rest = body[m.end():].lstrip("\n")
    lines = rest.splitlines()
    headers: dict[str, str] = {}
    i = 0
    while i < len(lines) and i < 12:
        line = lines[i].strip()
        if not line:
            if headers:
                break
            i += 1
            continue
        hm = re.match(r"^(From|Date|Sent|Subject|To|Cc|Reply-To)\s*:\s*(.*)$", line, re.I)
        if not hm:
            break
        headers[hm.group(1).lower()] = hm.group(2).strip()
        i += 1
    if "from" not in headers:
        return None
    original_from = parseaddr(headers["from"].replace("[mailto:", "<").replace("]", ">"))[1] or headers["from"]
    return original_from, headers.get("subject", ""), "\n".join(lines[i:]).strip()


def _realtor_by_channel(db: Session, kind: str, value: str | None) -> Realtor | None:
    if not value:
        return None
    ch = db.scalar(select(Channel).where(Channel.kind == kind, Channel.value == value))
    return db.get(Realtor, ch.realtor_id) if ch else None


def _store_inquiry(db: Session, realtor: Realtor, raw: RawMessage, inq: Inquiry) -> InquiryRow:
    row = InquiryRow(
        realtor_id=realtor.id, raw_message_id=raw.id, source=inq.source, channel=inq.channel,
        received_at=inq.received_at, name=inq.name, email=inq.email, phone=inq.phone,
        property_address=inq.property_address, property_url=inq.property_url, subject=inq.subject,
        message=inq.message, sms_consent=inq.sms_consent, status="received",
    )
    db.add(row)
    db.flush()
    db.add(Job(kind="process_inquiry", ref_id=row.id))
    log_event(db, "inquiry_received", "webhook", realtor.id, row.id, source=inq.source, channel=inq.channel)
    return row


def _save_raw(db: Session, realtor: Realtor | None, provider: str, provider_id: str, payload: dict) -> RawMessage | None:
    raw = RawMessage(realtor_id=realtor.id if realtor else None, provider=provider,
                     provider_id=provider_id, payload=payload)
    db.add(raw)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return None
    return raw


def _received_at(date_header: str | None) -> datetime:
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            pass
        try:  # ISO 8601, as Resend sends it ("2026-04-03T22:13:42.674Z")
            dt = datetime.fromisoformat(date_header.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
        except Exception:
            pass
    return now()


def ingest_postmark(db: Session, payload: dict, provider: str = "postmark", create_leads: bool = True) -> IngestResult:
    """Postmark inbound webhook JSON -> inquiry. The realtor is found by the address's +hash."""
    mailbox_hash = payload.get("MailboxHash") or next(
        (t.get("MailboxHash") for t in payload.get("ToFull") or [] if t.get("MailboxHash")), None)
    mailbox_hash, quote_tag = vi.split_hash(mailbox_hash)
    realtor = _realtor_by_channel(db, "email_inbound", mailbox_hash)
    message_id = payload.get("MessageID") or f"{payload.get('From')}|{payload.get('Subject')}|{payload.get('Date')}"
    raw = _save_raw(db, realtor, provider, message_id, payload)
    if raw is None:
        return IngestResult("duplicate")
    if realtor is None:
        log_event(db, "inbound_unknown_realtor", "webhook", None, None, mailbox_hash=mailbox_hash)
        db.commit()
        return IngestResult("unknown_realtor")

    from_addr = (payload.get("FromFull") or {}).get("Email") or parseaddr(payload.get("From", ""))[1]
    subject = payload.get("Subject") or ""
    body = payload.get("TextBody") or html_to_text(payload.get("HtmlBody") or "")
    reply_to = parseaddr(payload.get("ReplyTo") or "")[1] or None

    # A vendor answering a quote request or booking: not a lead.
    vendor = vi.vendor_by_email(db, realtor.id, from_addr)
    tagged = vi.quote_by_tag(db, realtor.id, quote_tag)
    if vendor is None and tagged is not None:
        vendor = db.get(Vendor, tagged.vendor_id)
    if vendor is not None:
        text = (payload.get("StrippedTextReply") or "").strip() or vi.strip_quoted(body)
        vm = vi.store_reply(db, realtor, raw, vendor, "email", text, subject=subject, tag=quote_tag)
        db.commit()
        return IngestResult("vendor_reply", realtor_id=realtor.id, vendor_message_id=vm.id)

    # A realtor forwarding a lead by hand: read the original sender and message instead.
    own = {realtor.email.lower()} | {c.value.lower() for c in db.scalars(
        select(Channel).where(Channel.realtor_id == realtor.id, Channel.kind == "email_from"))}
    if from_addr.lower() in own:
        fwd = unwrap_forward(body)
        if fwd:
            from_addr, inner_subject, body = fwd
            subject = inner_subject or re.sub(r"^(fwd?|fw):\s*", "", subject, flags=re.I)
            reply_to = None
        else:
            log_event(db, "inbound_from_realtor_ignored", "webhook", realtor.id, None, subject=subject)
            db.commit()
            return IngestResult("ignored", realtor_id=realtor.id)

    if not create_leads:
        return _unmatched(db, realtor, "email", from_addr, vi.strip_quoted(body), subject)
    inq = parse_email(RawEmail(from_addr=from_addr, subject=subject, body=body,
                               received_at=_received_at(payload.get("Date")), reply_to=reply_to))
    row = _store_inquiry(db, realtor, raw, inq)
    db.commit()
    return IngestResult("created", row.id, realtor.id)


def ingest_twilio(db: Session, form: dict, provider: str = "twilio", create_leads: bool = True) -> IngestResult:
    """Twilio incoming SMS webhook form -> inquiry. The realtor is found by the number texted."""
    to = e164(form.get("To"))
    sender = e164(form.get("From")) or form.get("From", "")
    body = (form.get("Body") or "").strip()
    realtor = _realtor_by_channel(db, "sms_number", to)
    raw = _save_raw(db, realtor, provider, form.get("MessageSid") or f"{sender}|{body}|{now().isoformat()}", dict(form))
    if raw is None:
        return IngestResult("duplicate")
    if realtor is None:
        log_event(db, "inbound_unknown_realtor", "webhook", None, None, to=to)
        db.commit()
        return IngestResult("unknown_realtor")

    word = body.lower().strip(" .!")
    if word in STOP_WORDS:
        db.add(Consent(realtor_id=realtor.id, phone=sender, status="revoked", method="keyword_stop"))
        log_event(db, "sms_opt_out", "webhook", realtor.id, None, phone=sender)
        db.commit()
        return IngestResult("opt_out", realtor_id=realtor.id)
    if word in START_WORDS:
        db.add(Consent(realtor_id=realtor.id, phone=sender, status="granted", method="keyword_start"))
        log_event(db, "sms_opt_in", "webhook", realtor.id, None, phone=sender)
        db.commit()
        return IngestResult("opt_in", realtor_id=realtor.id)
    if word in HELP_WORDS:
        log_event(db, "sms_help", "webhook", realtor.id, None, phone=sender)
        db.commit()
        return IngestResult("help", realtor_id=realtor.id)

    # Texting us first is consent to a reply in the same thread, unless they opted out before.
    if current_consent(db, realtor.id, sender) != "revoked":
        db.add(Consent(realtor_id=realtor.id, phone=sender, status="granted", method="texted_first"))
    vendor = vi.vendor_by_phone(db, realtor.id, sender)
    if vendor is not None:
        vm = vi.store_reply(db, realtor, raw, vendor, "sms", body)
        db.commit()
        return IngestResult("vendor_reply", realtor_id=realtor.id, vendor_message_id=vm.id)
    if not create_leads:
        return _unmatched(db, realtor, "sms", sender, body)
    inq = parse_sms(RawSMS(from_number=sender, body=body, received_at=now()))
    row = _store_inquiry(db, realtor, raw, inq)
    db.commit()
    return IngestResult("created", row.id, realtor.id)


def current_consent(db: Session, realtor_id: str, phone: str | None) -> str | None:
    if not phone:
        return None
    phone = e164(phone)
    latest = db.scalar(select(Consent).where(Consent.realtor_id == realtor_id, Consent.phone == phone)
                       .order_by(Consent.at.desc(), Consent.id.desc()).limit(1))
    return latest.status if latest else None
