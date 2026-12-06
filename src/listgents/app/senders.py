"""Outbound email and text. Live providers when keys are set, otherwise a dry run.

Every message, sent or not, is recorded in `messages_out`; a dry run is recorded
with provider "dry_run" and status "logged" so it shows up in the dev outbox.
"""

from __future__ import annotations

from dataclasses import dataclass
from email.utils import formataddr, parseaddr

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from listgents.app.config import AppConfig
from listgents.app.db import Channel, MessageOut, Realtor, log_event
from listgents.app.resend_email import ResendClient

POSTMARK_URL = "https://api.postmarkapp.com/email"
TWILIO_URL = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"


class SendError(RuntimeError):
    pass


# Domains reserved for examples (RFC 2606/6761). Nothing real lives there, so demo accounts and
# addresses on them never reach a provider: their messages are logged like a dry run instead.
DEMO_DOMAINS = ("example.com", "example.org", "example.net")
DEMO_TLDS = (".test", ".example", ".invalid", ".localhost")


def is_demo_address(addr: str | None) -> bool:
    domain = parseaddr(addr or "")[1].rpartition("@")[2].strip().lower()
    if not domain:
        return False
    return (domain in DEMO_DOMAINS or any(domain.endswith("." + d) for d in DEMO_DOMAINS)
            or domain.endswith(DEMO_TLDS))


def is_demo_account(realtor: Realtor) -> bool:
    return is_demo_address(realtor.email)


# Messages about the account itself still go out while it's scheduled for deletion.
ACCOUNT_PURPOSES = {"login_link", "email_change", "account", "invite", "password_reset"}


@dataclass
class Outgoing:
    channel: str  # email | sms
    to: str
    body: str
    subject: str | None = None
    from_: str | None = None
    reply_to: str | None = None


class PostmarkClient:
    def __init__(self, token: str, http: httpx.Client | None = None):
        self.token = token
        self.http = http or httpx.Client(timeout=15)

    def send(self, msg: Outgoing) -> str:
        r = self.http.post(
            POSTMARK_URL,
            headers={"X-Postmark-Server-Token": self.token, "Accept": "application/json"},
            json={"From": msg.from_, "To": msg.to, "Subject": msg.subject or "", "TextBody": msg.body,
                  "ReplyTo": msg.reply_to, "MessageStream": "outbound"},
        )
        data = r.json() if r.content else {}
        if r.status_code >= 300 or data.get("ErrorCode"):
            raise SendError(f"Postmark {r.status_code}: {data.get('Message') or r.text[:200]}")
        return data.get("MessageID", "")


class TwilioClient:
    def __init__(self, sid: str, token: str, messaging_service_sid: str = "", http: httpx.Client | None = None):
        self.sid, self.token, self.mss = sid, token, messaging_service_sid
        self.http = http or httpx.Client(timeout=15)

    def send(self, msg: Outgoing) -> str:
        form = {"To": msg.to, "Body": msg.body}
        if self.mss:
            form["MessagingServiceSid"] = self.mss
        else:
            form["From"] = msg.from_ or ""
        r = self.http.post(TWILIO_URL.format(sid=self.sid), data=form, auth=(self.sid, self.token))
        data = r.json() if r.content else {}
        if r.status_code >= 300:
            raise SendError(f"Twilio {r.status_code}: {data.get('message') or r.text[:200]}")
        return data.get("sid", "")


class Outbox:
    """Chooses the provider for each message and records the result."""

    def __init__(self, cfg: AppConfig, postmark: PostmarkClient | None = None, twilio: TwilioClient | None = None,
                 resend: ResendClient | None = None):
        self.cfg = cfg
        self.resend = resend or (ResendClient(cfg.resend_api_key) if cfg.resend_api_key else None)
        self.postmark = postmark or (PostmarkClient(cfg.postmark_server_token) if cfg.postmark_server_token else None)
        self.twilio = twilio or (TwilioClient(cfg.twilio_account_sid, cfg.twilio_auth_token,
                                              cfg.twilio_messaging_service_sid) if cfg.sms_send_live else None)

    def _channel(self, db: Session, realtor_id: str, kind: str) -> str | None:
        ch = db.scalar(select(Channel).where(Channel.realtor_id == realtor_id, Channel.kind == kind))
        return ch.value if ch else None

    def send(self, db: Session, realtor: Realtor, msg: Outgoing, *, purpose: str,
             inquiry_id: str | None = None, edited: bool = False, listing_id: str | None = None) -> MessageOut:
        if msg.channel == "email":
            msg.from_ = msg.from_ or self._channel(db, realtor.id, "email_from") or self.cfg.default_from_email
            msg.reply_to = msg.reply_to or realtor.email
            client = self.resend or self.postmark
            if client is self.resend and client is not None:
                # Mail to the agent themself (sign-in links, alerts) is from "Listgents";
                # mail to vendors and sellers is in the agent's name.
                to_self = (msg.to or "").strip().lower() == (realtor.email or "").strip().lower()
                msg.from_ = self.verified_from(msg.from_, "Listgents" if to_self else f"{realtor.name} via Listgents")
        else:
            msg.from_ = msg.from_ or self._channel(db, realtor.id, "sms_number")
            client = self.twilio

        row = MessageOut(realtor_id=realtor.id, inquiry_id=inquiry_id, purpose=purpose, channel=msg.channel,
                         to=msg.to, from_=msg.from_, subject=msg.subject, body=msg.body, edited=edited,
                         provider="dry_run", status="logged")
        if realtor.deactivated_at:
            row.status, row.error = "failed", "Account is deactivated; nothing is sent for it."
        elif realtor.deletion_requested_at and purpose not in ACCOUNT_PURPOSES:
            row.status, row.error = "failed", "Account is scheduled for deletion; nothing is sent for it."
        elif is_demo_account(realtor) or (msg.channel == "email" and is_demo_address(msg.to)):
            row.error = "Demo account or example address: logged, not sent."
        elif client is not None:
            row.provider = ("resend" if client is self.resend else "postmark") if msg.channel == "email" else "twilio"
            try:
                row.provider_id = client.send(msg)
                row.status = "sent"
            except Exception as e:  # recorded, surfaced to the caller
                row.status = "failed"
                row.error = str(e)[:500]
            if row.status == "sent":
                from listgents.app import costs

                costs.record(db, row.provider, "sms" if msg.channel == "sms" else "email", realtor_id=realtor.id,
                             listing_id=listing_id, purpose=purpose,
                             units=costs.sms_segments(msg.body) if msg.channel == "sms" else 1)
        row.from_ = msg.from_
        db.add(row)
        db.flush()
        log_event(db, f"message_{row.status}", "system", realtor.id, inquiry_id,
                  message_id=row.id, purpose=purpose, channel=msg.channel, provider=row.provider, to=msg.to)
        return row

    def verified_from(self, from_: str | None, name: str) -> str:
        """Resend only sends from a verified domain. An agent's own address (say @gmail.com), or the
        bare default, becomes "Alex Rivera via Listgents <hello@listgents.com>" (`name` is the display
        name to use); replies still reach the agent or the app through Reply-To."""
        default = self.cfg.default_from_email
        if not default:
            return from_ or ""
        domain = parseaddr(default)[1].rpartition("@")[2].lower()
        shown, addr = parseaddr(from_ or "")
        if addr and addr.rpartition("@")[2].lower() == domain:
            return from_ if shown else formataddr((name, addr))  # always show a name, never a bare address
        return formataddr((name, parseaddr(default)[1]))

    def send_system(self, to: str, subject: str, body: str) -> str:
        """A message from Listgents itself, not on behalf of an agent (e.g. to the founder).
        Returns "sent", "failed: ..." or "logged" when email isn't connected."""
        client = self.resend or self.postmark
        if client is None or not to or is_demo_address(to):
            return "logged"
        msg = Outgoing("email", to, body, subject, formataddr(("Listgents", parseaddr(self.cfg.default_from_email)[1])))
        try:
            client.send(msg)
            return "sent"
        except Exception as e:
            return f"failed: {str(e)[:200]}"
