"""Gather what the agent needs to know before triaging or replying to an inquiry."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from real_agent.connectors.base import CRMConnector
from real_agent.inbox.parsers import normalize_phone
from real_agent.models import Contact, Inquiry, Listing
from real_agent.tools import ToolExecutor

DEFAULT_PROFILE_PATH = Path(__file__).resolve().parents[3] / "data" / "realtor_profile.json"


def load_realtor_profile(path: str | Path = DEFAULT_PROFILE_PATH) -> dict[str, Any]:
    profile = json.loads(Path(path).read_text(encoding="utf-8"))
    profile.pop("_comment", None)
    return profile


def _norm_address(a: str) -> str:
    a = a.lower()
    a = re.sub(r"\b(avenue)\b", "ave", a)
    a = re.sub(r"\b(street)\b", "st", a)
    a = re.sub(r"\b(boulevard)\b", "blvd", a)
    a = re.sub(r"[^a-z0-9#]", "", a)
    return a


def match_contact(connector: CRMConnector, inquiry: Inquiry) -> tuple[Contact | None, str | None]:
    """Find the CRM contact behind an inquiry. Returns (contact, how_it_matched)."""
    contacts = connector.list_contacts()
    if inquiry.email:
        for c in contacts:
            if c.email and c.email.lower() == inquiry.email.lower():
                return c, "email"
    if inquiry.phone:
        target = normalize_phone(inquiry.phone)
        for c in contacts:
            if c.phone and normalize_phone(c.phone) == target:
                return c, "phone"
    # Name alone is weak evidence; only use it when exactly one contact matches.
    if inquiry.name:
        hits = [c for c in contacts if c.name.lower() == inquiry.name.lower()]
        if len(hits) == 1:
            return hits[0], "name"
    return None, None


def match_listing(connector: CRMConnector, inquiry: Inquiry) -> Listing | None:
    """Is the inquiry about one of the realtor's own listings?"""
    if not inquiry.property_address:
        return None
    target = _norm_address(inquiry.property_address)
    for listing in connector.list_listings():
        if _norm_address(listing.address) == target or _norm_address(listing.address).startswith(target):
            return listing
    return None


@dataclass
class InquiryContext:
    inquiry: Inquiry
    realtor: dict[str, Any]
    contact: Contact | None = None
    matched_by: str | None = None
    contact_details: dict[str, Any] | None = None  # profile + deals + recent activities
    listing: Listing | None = None
    notes: list[str] = field(default_factory=list)

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "inquiry": self.inquiry.to_dict(),
            "existing_contact": self.contact_details
            or "No match in the CRM. Treat as a new lead.",
            "matched_by": self.matched_by,
            "own_listing": self.listing.to_dict()
            if self.listing
            else "Not one of the realtor's listings (or no property mentioned). "
            "You have no facts about this property beyond what the lead wrote.",
            "realtor": self.realtor,
        }


def build_context(
    connector: CRMConnector, executor: ToolExecutor, inquiry: Inquiry, realtor: dict[str, Any]
) -> InquiryContext:
    contact, how = match_contact(connector, inquiry)
    ctx = InquiryContext(inquiry=inquiry, realtor=realtor, contact=contact, matched_by=how)
    if contact:
        out, _ = executor.run("get_contact_details", {"contact_id": contact.id, "activity_limit": 8})
        ctx.contact_details = json.loads(out)
    ctx.listing = match_listing(connector, inquiry)
    return ctx
