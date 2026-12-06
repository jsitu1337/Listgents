"""Database tables. SQLite for local testing, Postgres (e.g. Supabase) in production.

Every table except `realtors` carries `realtor_id`, and every query in the app
filters by it. If you later expose these tables through Supabase's own client
APIs, add row-level security policies on `realtor_id` as well.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    Float,
    Numeric,
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # stored as naive UTC


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    pass


class Realtor(Base):
    __tablename__ = "realtors"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320), unique=True)  # login + notifications
    phone: Mapped[str | None] = mapped_column(String(32))  # personal cell, for review alerts
    brokerage: Mapped[str | None] = mapped_column(String(200))
    dre_number: Mapped[str | None] = mapped_column(String(64))
    markets: Mapped[list] = mapped_column(JSON, default=list)
    showing_availability: Mapped[str | None] = mapped_column(Text)
    tone: Mapped[str | None] = mapped_column(Text)
    signature: Mapped[str | None] = mapped_column(Text)
    ai_disclosure: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(16), default="draft_only")  # draft_only | auto_safe
    onboarded_at: Mapped[datetime | None] = mapped_column(DateTime)  # finished first-run setup
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    # --- account ---------------------------------------------------------------------------
    timezone: Mapped[str | None] = mapped_column(String(64))  # IANA name; blank = the app default
    alert_channel: Mapped[str | None] = mapped_column(String(8))  # sms | email; blank = text if a cell is set
    session_epoch: Mapped[int] = mapped_column(Integer, default=0)  # bump to sign out every device
    plan: Mapped[str] = mapped_column(String(16), default="pilot")  # pilot | solo | team
    terms_version: Mapped[str | None] = mapped_column(String(16))  # version of the terms they accepted
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime)
    deletion_requested_at: Mapped[datetime | None] = mapped_column(DateTime)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime)  # turned off by an admin; data kept
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64))
    # --- sign-in -----------------------------------------------------------------------------
    password_hash: Mapped[str | None] = mapped_column(String(255))  # scrypt; blank = no password yet
    password_set_at: Mapped[datetime | None] = mapped_column(DateTime)
    invited_at: Mapped[datetime | None] = mapped_column(DateTime)  # last invite email

    def profile(self) -> dict:
        """The realtor block the model sees."""
        return {
            "name": self.name,
            "brokerage": self.brokerage,
            "phone": self.phone,
            "email": self.email,
            "dre_number": self.dre_number,
            "markets": self.markets or [],
            "showing_availability": self.showing_availability,
            "tone": self.tone,
            "signature": self.signature,
        }


class Channel(Base):
    """How messages reach a realtor: inbound email hash, Twilio number, sending domain/address."""

    __tablename__ = "channels"
    __table_args__ = (UniqueConstraint("kind", "value"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # email_inbound | sms_number | email_from
    value: Mapped[str] = mapped_column(String(320))


class CrmConnection(Base):
    __tablename__ = "crm_connections"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True, unique=True)
    kind: Mapped[str] = mapped_column(String(32), default="local")  # local | followupboss
    api_key_encrypted: Mapped[str | None] = mapped_column(Text)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime)


class ContactRow(Base):
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("realtor_id", "ext_id"),)
    pk: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    ext_id: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSON)  # the Contact dataclass, serialized


class ActivityRow(Base):
    __tablename__ = "activities"
    __table_args__ = (UniqueConstraint("realtor_id", "ext_id"),)
    pk: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    ext_id: Mapped[str] = mapped_column(String(64))
    contact_ext_id: Mapped[str] = mapped_column(String(64), index=True)
    data: Mapped[dict] = mapped_column(JSON)


class ListingRow(Base):
    __tablename__ = "listings"
    __table_args__ = (UniqueConstraint("realtor_id", "ext_id"),)
    pk: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    ext_id: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSON)


class DealRow(Base):
    __tablename__ = "deals"
    __table_args__ = (UniqueConstraint("realtor_id", "ext_id"),)
    pk: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    ext_id: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSON)


class RawMessage(Base):
    """Every webhook body exactly as received. Keep these: they become test fixtures."""

    __tablename__ = "raw_messages"
    __table_args__ = (UniqueConstraint("provider", "provider_id"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str | None] = mapped_column(ForeignKey("realtors.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32))  # postmark | twilio | simulator
    provider_id: Mapped[str] = mapped_column(String(255))
    payload: Mapped[dict] = mapped_column(JSON)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class InquiryRow(Base):
    __tablename__ = "inquiries"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    raw_message_id: Mapped[str | None] = mapped_column(ForeignKey("raw_messages.id"))
    source: Mapped[str] = mapped_column(String(32))
    channel: Mapped[str] = mapped_column(String(16))
    received_at: Mapped[datetime] = mapped_column(DateTime)
    name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(32))
    property_address: Mapped[str | None] = mapped_column(String(300))
    property_url: Mapped[str | None] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text)
    sms_consent: Mapped[bool] = mapped_column(Boolean, default=False)
    contact_ext_id: Mapped[str | None] = mapped_column(String(64))
    contact_name: Mapped[str | None] = mapped_column(String(200))
    matched_by: Mapped[str | None] = mapped_column(String(16))
    listing_address: Mapped[str | None] = mapped_column(String(300))
    triage: Mapped[dict | None] = mapped_column(JSON)
    draft: Mapped[dict | None] = mapped_column(JSON)
    decision: Mapped[dict | None] = mapped_column(JSON)
    # received -> processing -> pending | sent | ignored | error ; pending -> sent | rejected
    status: Mapped[str] = mapped_column(String(16), default="received", index=True)
    urgency_rank: Mapped[int] = mapped_column(Integer, default=3)
    llm_mode: Mapped[str | None] = mapped_column(String(16))  # live | mock
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class MessageOut(Base):
    __tablename__ = "messages_out"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    inquiry_id: Mapped[str | None] = mapped_column(ForeignKey("inquiries.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(32))  # reply | review_alert | login_link
    channel: Mapped[str] = mapped_column(String(16))  # email | sms
    to: Mapped[str] = mapped_column(String(320))
    from_: Mapped[str | None] = mapped_column("from", String(320))
    subject: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(String(32))  # postmark | twilio | dry_run
    provider_id: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(32))  # sent | logged | failed
    error: Mapped[str | None] = mapped_column(Text)
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Consent(Base):
    __tablename__ = "consents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    phone: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(16))  # granted | revoked
    method: Mapped[str] = mapped_column(String(64))  # texted_first | keyword_start | keyword_stop | manual
    at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ApiUsage(Base):
    """One paid API call (Claude, Google, RentCast, a text, an email) and what it cost.

    listing_id and realtor_id are plain columns, not foreign keys, so the history survives a deleted listing
    or account: it's what average cost per listing is worked out from.
    """

    __tablename__ = "api_usage"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    realtor_id: Mapped[str | None] = mapped_column(String(32), index=True)
    listing_id: Mapped[str | None] = mapped_column(String(32), index=True)
    provider: Mapped[str] = mapped_column(String(16))  # anthropic | google | rentcast | twilio | resend | postmark
    sku: Mapped[str] = mapped_column(String(64))  # e.g. claude-sonnet-5-5, places_text_search_enterprise, sms
    purpose: Mapped[str | None] = mapped_column(String(48))  # what it was for, e.g. vendor_reply, context_read
    units: Mapped[int] = mapped_column(Integer, default=1)  # requests, or text segments
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float] = mapped_column(Numeric(10, 5), default=0)


class Event(Base):
    """Append-only audit log."""

    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    realtor_id: Mapped[str | None] = mapped_column(ForeignKey("realtors.id"), index=True)
    inquiry_id: Mapped[str | None] = mapped_column(ForeignKey("inquiries.id"), index=True)
    kind: Mapped[str] = mapped_column(String(48))
    actor: Mapped[str] = mapped_column(String(64))  # system | worker | realtor:<id> | webhook
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_queue", "status", "run_after"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32))  # process_inquiry
    ref_id: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)  # queued|running|done|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    run_after: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


# --- listing coordination ------------------------------------------------------
# A listing's prep work as tasks with dependencies, the vendors who do it, their
# quotes, and every outgoing message the coordinator drafts. Nothing in `actions`
# leaves until the realtor approves it.

LISTING_STAGES = ["pitch", "signed", "prep", "live", "in_escrow", "closed"]
TASK_STATUSES = ["todo", "requested", "quoted", "booked", "done", "blocked"]


class CoordListing(Base):
    __tablename__ = "coord_listings"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    address: Mapped[str] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(120))
    seller_name: Mapped[str | None] = mapped_column(String(200))
    seller_email: Mapped[str | None] = mapped_column(String(320))
    seller_phone: Mapped[str | None] = mapped_column(String(32))
    list_price: Mapped[int | None] = mapped_column(Integer)
    beds: Mapped[int | None] = mapped_column(Integer)
    baths: Mapped[str | None] = mapped_column(String(8))
    sqft: Mapped[int | None] = mapped_column(Integer)
    lot_sqft: Mapped[int | None] = mapped_column(Integer)
    year_built: Mapped[int | None] = mapped_column(Integer)
    property_type: Mapped[str | None] = mapped_column(String(40))  # Single Family | Condo | Townhouse | ...
    zip: Mapped[str | None] = mapped_column(String(10))
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    home_features: Mapped[dict | None] = mapped_column(JSON)  # stories, garage, pool, heating... from records
    facts_source: Mapped[str | None] = mapped_column(String(16))  # rentcast | agent
    stage: Mapped[str] = mapped_column(String(16), default="signed", index=True)
    prep_start: Mapped[date | None] = mapped_column(Date)  # first day work can happen
    target_live: Mapped[date | None] = mapped_column(Date)  # the date promised to the seller
    access_notes: Mapped[str | None] = mapped_column(Text)  # lockbox, pets, seller schedule
    auto_cap: Mapped[int | None] = mapped_column(Integer)  # overrides the realtor's auto-book cap; 0 = never
    paused_at: Mapped[datetime | None] = mapped_column(DateTime)  # set = the coordinator does nothing on its own
    # What the agent told the coordinator about the home (notes, pasted or uploaded inspection reports...)
    context: Mapped[str | None] = mapped_column(Text)
    context_summary: Mapped[str | None] = mapped_column(Text)  # the coordinator's short read of it
    context_suggestions: Mapped[list | None] = mapped_column(JSON)  # [{id, kind, key, note, reason, status}]
    context_read_at: Mapped[datetime | None] = mapped_column(DateTime)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)  # lessons taken from it, after it closed
    # stage "draft": saved but no plan yet; the checklist picks and notes wait here until "Build the plan"
    draft_plan: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Vendor(Base):
    __tablename__ = "vendors"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    company: Mapped[str | None] = mapped_column(String(200))
    trade: Mapped[str] = mapped_column(String(32), index=True)
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(32))
    prefers: Mapped[str] = mapped_column(String(8), default="email")  # email | sms
    preferred: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str | None] = mapped_column(Text)
    service_areas: Mapped[list | None] = mapped_column(JSON)  # cities (or ZIPs) they work in; empty = anywhere
    removed_at: Mapped[datetime | None] = mapped_column(DateTime)  # taken off the bench; history kept
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ListingCredit(Base):
    """One listing an agent can create past their free one, bought through Stripe Checkout."""

    __tablename__ = "listing_credits"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    source: Mapped[str] = mapped_column(String(8))  # stripe
    status: Mapped[str] = mapped_column(String(10), default="pending")  # pending|paid|refunded|spent
    stripe_session_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    payment_intent: Mapped[str | None] = mapped_column(String(64), index=True)
    amount_cents: Mapped[int | None] = mapped_column(Integer)
    currency: Mapped[str | None] = mapped_column(String(8))
    receipt_url: Mapped[str | None] = mapped_column(String(500))
    note: Mapped[str | None] = mapped_column(String(200))
    listing_id: Mapped[str | None] = mapped_column(ForeignKey("coord_listings.id"))  # set when used
    refund_status: Mapped[str | None] = mapped_column(String(10))  # requested | refunded | declined
    refund_reason: Mapped[str | None] = mapped_column(Text)
    refund_requested_at: Mapped[datetime | None] = mapped_column(DateTime)
    refund_decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime)


class VendorSuggestion(Base):
    """A local business the coordinator found for a trade the agent has no vendor for. Nothing is sent to it
    until the agent keeps it, which adds it to their vendor list."""

    __tablename__ = "vendor_suggestions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    listing_id: Mapped[str] = mapped_column(ForeignKey("coord_listings.id"), index=True)
    trade: Mapped[str] = mapped_column(String(32))
    place_id: Mapped[str] = mapped_column(String(128))  # Google place id
    name: Mapped[str] = mapped_column(String(200))
    address: Mapped[str | None] = mapped_column(String(300))
    phone: Mapped[str | None] = mapped_column(String(32))  # E.164
    email: Mapped[str | None] = mapped_column(String(320))  # from the business's own website, when it lists one
    website: Mapped[str | None] = mapped_column(String(500))
    rating: Mapped[float | None] = mapped_column(Float)
    reviews: Mapped[int | None] = mapped_column(Integer)
    miles: Mapped[float | None] = mapped_column(Float)  # from the listing
    status: Mapped[str] = mapped_column(String(8), default="new")  # new | kept | skipped
    vendor_id: Mapped[str | None] = mapped_column(ForeignKey("vendors.id"))  # set when kept
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class CoordTask(Base):
    __tablename__ = "coord_tasks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    listing_id: Mapped[str] = mapped_column(ForeignKey("coord_listings.id"), index=True)
    key: Mapped[str] = mapped_column(String(32))  # template key, unique per listing
    title: Mapped[str] = mapped_column(String(200))
    trade: Mapped[str | None] = mapped_column(String(32))  # None = done by the team, no vendor
    phase: Mapped[str] = mapped_column(String(16), default="prep")  # prep | media | launch
    duration_days: Mapped[int] = mapped_column(Integer, default=1)
    depends_on: Mapped[list] = mapped_column(JSON, default=list)  # task keys
    start: Mapped[date | None] = mapped_column(Date)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)  # start set by a booking, not computed
    status: Mapped[str] = mapped_column(String(16), default="todo")  # ... | skipped (taken off the checklist)
    vendor_id: Mapped[str | None] = mapped_column(ForeignKey("vendors.id"))
    cost: Mapped[int | None] = mapped_column(Integer)  # booked price
    final_cost: Mapped[int | None] = mapped_column(Integer)  # invoiced amount, set when done
    notes: Mapped[str | None] = mapped_column(Text)  # realtor's details for this item, sent to vendors
    sort: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("listing_id", "key"),)


class Quote(Base):
    __tablename__ = "quotes"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("coord_tasks.id"), index=True)
    vendor_id: Mapped[str] = mapped_column(ForeignKey("vendors.id"))
    status: Mapped[str] = mapped_column(String(16), default="requested")  # requested|received|accepted|declined
    amount: Mapped[int | None] = mapped_column(Integer)
    earliest: Mapped[date | None] = mapped_column(Date)
    duration_days: Mapped[int | None] = mapped_column(Integer)
    includes: Mapped[str | None] = mapped_column(Text)
    reply_text: Mapped[str | None] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    received_at: Mapped[datetime | None] = mapped_column(DateTime)


class Action(Base):
    """An outgoing message (or decision) the coordinator prepared. Pending until the realtor acts."""

    __tablename__ = "actions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    listing_id: Mapped[str] = mapped_column(ForeignKey("coord_listings.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("coord_tasks.id"))
    vendor_id: Mapped[str | None] = mapped_column(ForeignKey("vendors.id"))
    quote_id: Mapped[str | None] = mapped_column(ForeignKey("quotes.id"))
    kind: Mapped[str] = mapped_column(String(32))  # quote_request | booking | decline | reschedule | seller_update
    why: Mapped[str | None] = mapped_column(Text)  # one line shown above the draft
    channel: Mapped[str] = mapped_column(String(8), default="email")
    to: Mapped[str | None] = mapped_column(String(320))
    to_name: Mapped[str | None] = mapped_column(String(200))
    subject: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    original_body: Mapped[str | None] = mapped_column(Text)  # what the coordinator wrote, if the agent edited it
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending|sent|dismissed|failed
    message_id: Mapped[str | None] = mapped_column(ForeignKey("messages_out.id"))
    auto: Mapped[bool] = mapped_column(Boolean, default=False)  # sent by an approval rule, not by hand
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class PlaybookLesson(Base):
    """Something Listgents learned about how one agent works, from their finished listings."""

    __tablename__ = "playbook_lessons"
    __table_args__ = (UniqueConstraint("realtor_id", "kind", "key", name="uq_lesson_key"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # vendor | checklist | writing | habit
    key: Mapped[str] = mapped_column(String(120))  # vendor id, checklist item key, or a short slug
    text: Mapped[str] = mapped_column(Text)  # one plain sentence the agent reads
    evidence: Mapped[int] = mapped_column(Integer, default=1)  # how many listings back it up
    data: Mapped[dict | None] = mapped_column(JSON)  # running numbers behind it
    listing_ids: Mapped[list | None] = mapped_column(JSON)  # listings that taught it (each counts once)
    source: Mapped[str] = mapped_column(String(8), default="stats")  # stats | ai
    status: Mapped[str] = mapped_column(String(8), default="active")  # active | off (the agent turned it off)
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=now)


class VendorMessage(Base):
    """A message a vendor sent back: a quote, a pass, a question, a confirmation, a new date."""

    __tablename__ = "vendor_messages"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    vendor_id: Mapped[str] = mapped_column(ForeignKey("vendors.id"), index=True)
    raw_message_id: Mapped[str | None] = mapped_column(ForeignKey("raw_messages.id"))
    channel: Mapped[str] = mapped_column(String(8))  # email | sms
    subject: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)  # the new text only, quoted history stripped
    ref_hint: Mapped[str | None] = mapped_column(String(32))  # quote id prefix from the tagged reply address
    quote_id: Mapped[str | None] = mapped_column(ForeignKey("quotes.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("coord_tasks.id"), index=True)
    listing_id: Mapped[str | None] = mapped_column(ForeignKey("coord_listings.id"), index=True)
    matched_by: Mapped[str | None] = mapped_column(String(16))  # tag | only_open | address | model | realtor
    reading: Mapped[dict | None] = mapped_column(JSON)  # what the model read: intent, amount, date, ...
    # received -> processing -> applied | review | read | error
    status: Mapped[str] = mapped_column(String(16), default="received", index=True)
    outcome: Mapped[str | None] = mapped_column(Text)  # one line shown to the realtor
    error: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime)


class Nudge(Base):
    """One thing the proactive loop did or flagged. The unique key makes every check run once."""

    __tablename__ = "nudges"
    __table_args__ = (UniqueConstraint("realtor_id", "key"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), index=True)
    key: Mapped[str] = mapped_column(String(120))  # e.g. followup1:<quote id>, digest:2026-12-04
    kind: Mapped[str] = mapped_column(String(24))  # followup | reask | checkin | overdue | late | tight | unbooked | stale_quotes | digest
    audience: Mapped[str] = mapped_column(String(8))  # vendor (a message) | realtor (a heads-up)
    listing_id: Mapped[str | None] = mapped_column(ForeignKey("coord_listings.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("coord_tasks.id"))
    quote_id: Mapped[str | None] = mapped_column(ForeignKey("quotes.id"))
    action_id: Mapped[str | None] = mapped_column(ForeignKey("actions.id"))
    message_id: Mapped[str | None] = mapped_column(ForeignKey("messages_out.id"))
    text: Mapped[str] = mapped_column(Text)  # the heads-up shown to the realtor, or a note of what was sent
    status: Mapped[str] = mapped_column(String(12), default="open", index=True)  # open | done | dismissed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime)  # urgent ones are texted to the agent right away


class PilotRequest(Base):
    """An agent who asked for early access from the public landing page."""

    __tablename__ = "pilot_requests"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(254), index=True)
    brokerage: Mapped[str | None] = mapped_column(String(160))
    city: Mapped[str | None] = mapped_column(String(120))
    listings_per_year: Mapped[str | None] = mapped_column(String(16))  # 1-5 | 6-15 | 16-40 | 40+
    phone: Mapped[str | None] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), default="new", index=True)  # new | contacted | pilot | not_now
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class CoordSettings(Base):
    """The realtor's approval rules for the coordinator."""

    __tablename__ = "coord_settings"
    realtor_id: Mapped[str] = mapped_column(ForeignKey("realtors.id"), primary_key=True)
    auto_book: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_book_max: Mapped[int] = mapped_column(Integer, default=500)  # dollars, inclusive
    on_time_only: Mapped[bool] = mapped_column(Boolean, default=True)  # never auto-book past the promised date
    preferred_only: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_send_requests: Mapped[bool] = mapped_column(Boolean, default=False)
    # {trade: dollars}; a trade missing here uses auto_book_max, 0 means always ask
    trade_caps: Mapped[dict | None] = mapped_column(JSON)
    # Checklist items pre-checked on a new listing (None = the catalog's defaults) and notes for each
    default_items: Mapped[list | None] = mapped_column(JSON)
    default_item_notes: Mapped[dict | None] = mapped_column(JSON)
    days_to_live: Mapped[int | None] = mapped_column(Integer)  # default promise: signing to go-live
    # Proactive loop
    auto_followups: Mapped[bool | None] = mapped_column(Boolean)  # send vendor follow-ups without asking
    followup_hours: Mapped[int | None] = mapped_column(Integer)  # silence before the first follow-up
    auto_checkins: Mapped[bool | None] = mapped_column(Boolean)  # send day-before check-ins without asking
    digest_hour: Mapped[int | None] = mapped_column(Integer)  # local hour for the morning digest
    digest_channel: Mapped[str | None] = mapped_column(String(8))  # email | sms | off
    quiet_start: Mapped[int | None] = mapped_column(Integer)  # no vendor messages from this local hour...
    quiet_end: Mapped[int | None] = mapped_column(Integer)  # ...until this one
    urgent_alerts: Mapped[bool | None] = mapped_column(Boolean)  # text the agent at once for urgent problems (None = on)
    find_vendors: Mapped[bool | None] = mapped_column(Boolean)  # suggest nearby vendors for trades with none on file


def engine_options(url: str) -> dict:
    if url.startswith("sqlite"):
        return {"connect_args": {"check_same_thread": False}}
    if url.startswith("postgresql"):
        # pool_pre_ping survives idle disconnects; prepare_threshold=None keeps psycopg working
        # behind Supabase's transaction pooler (port 6543), which can't hold prepared statements.
        return {"pool_pre_ping": True, "pool_size": 5, "max_overflow": 5,
                "connect_args": {"prepare_threshold": None}}
    return {}


class Database:
    def __init__(self, url: str):
        self.engine = create_engine(url, future=True, **engine_options(url))
        if url.startswith("sqlite"):
            @event.listens_for(self.engine, "connect")
            def _fk_on(dbapi_conn, _):  # enforce foreign keys and allow a reader during writes
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()
        self.SessionLocal = sessionmaker(self.engine, expire_on_commit=False, future=True)

    def create_all(self) -> None:
        Base.metadata.create_all(self.engine)

    def drop_all(self) -> None:
        Base.metadata.drop_all(self.engine)

    def session(self) -> Session:
        return self.SessionLocal()


def log_event(db: Session, kind: str, actor: str, realtor_id: str | None = None,
              inquiry_id: str | None = None, **detail) -> None:
    db.add(Event(kind=kind, actor=actor, realtor_id=realtor_id, inquiry_id=inquiry_id, detail=detail))
