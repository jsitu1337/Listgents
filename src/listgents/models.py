"""Core data model shared by every CRM connector.

Connectors translate whatever their CRM returns into these types, so the
agent and its tools never depend on a specific CRM's schema.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass
class Contact:
    id: str
    name: str
    type: str  # "buyer" | "seller" | "both" | "past_client" | "referral_partner"
    stage: str  # "new" | "nurture" | "active" | "under_contract" | "closed" | "lost"
    email: str | None = None
    phone: str | None = None
    source: str | None = None
    budget_min: int | None = None
    budget_max: int | None = None
    areas: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    notes: str | None = None
    created_on: date | None = None
    last_contacted_on: date | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize(asdict(self))


@dataclass
class Activity:
    id: str
    contact_id: str
    type: str  # "call" | "email" | "text" | "showing" | "meeting" | "note"
    occurred_on: date
    summary: str
    direction: str | None = None  # "inbound" | "outbound"

    def to_dict(self) -> dict[str, Any]:
        return _serialize(asdict(self))


@dataclass
class Listing:
    id: str
    address: str
    city: str
    status: str  # "coming_soon" | "active" | "pending" | "sold" | "withdrawn"
    list_price: int
    beds: float | None = None
    baths: float | None = None
    sqft: int | None = None
    listed_on: date | None = None
    seller_contact_id: str | None = None
    description: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize(asdict(self))


@dataclass
class Deal:
    id: str
    contact_id: str
    side: str  # "buy" | "sell"
    stage: str  # "lead" | "showing" | "offer" | "under_contract" | "closed" | "lost"
    value: int | None = None
    listing_id: str | None = None
    expected_close_on: date | None = None
    next_step: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize(asdict(self))


@dataclass
class Inquiry:
    """One inbound message from a lead, normalized across sources and channels."""

    id: str
    source: str  # "zillow" | "realtor_com" | "sms" | "website" | "email"
    channel: str  # "email" | "sms"  (how a reply would go back)
    received_at: datetime
    message: str
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    property_address: str | None = None
    property_url: str | None = None
    subject: str | None = None
    sms_consent: bool = False  # lead texted us first or opted in on the portal form

    def to_dict(self) -> dict[str, Any]:
        return _serialize(asdict(self))


def _serialize(d: dict[str, Any]) -> dict[str, Any]:
    """Turn dates into ISO strings and drop empty fields to keep tool output compact."""
    out: dict[str, Any] = {}
    for k, v in d.items():
        if v is None or v == [] or v == "":
            continue
        out[k] = v.isoformat() if isinstance(v, (date, datetime)) else v
    return out
