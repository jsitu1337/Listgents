"""Demo data: two fictional realtors, one with the sample CRM book."""

from __future__ import annotations

import json
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from real_agent.app.crm import import_book
from real_agent.app.account import TERMS_VERSION
from real_agent.app.db import Channel, CrmConnection, Realtor, now
from real_agent.app.seed_listings import seed_listings
from real_agent.connectors.sample import DEFAULT_SAMPLE_PATH, JsonCRMConnector

DEMO_EMAIL = "alex@example.com"
DEMO_INBOUND_HASH = "alex-demo"
DEMO_SMS_NUMBER = "+15105550199"  # the business number leads text
DEMO_ALERT_PHONE = "+15105550100"  # Alex's own cell, gets review alerts


def e164(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        digits = "1" + digits
    return "+" + digits if digits else None


def seed_demo(db: Session, crm_path: str | Path = DEFAULT_SAMPLE_PATH) -> Realtor:
    existing = db.scalar(select(Realtor).where(Realtor.email == DEMO_EMAIL))
    if existing:
        return existing
    profile = json.loads((Path(crm_path).parent / "realtor_profile.json").read_text(encoding="utf-8"))
    alex = Realtor(
        name=profile["name"],
        email=DEMO_EMAIL,
        phone=DEMO_ALERT_PHONE,
        brokerage=profile["brokerage"],
        dre_number=profile["dre_number"],
        markets=profile["markets"],
        showing_availability=profile["showing_availability"],
        tone=profile["tone"],
        signature=profile["signature"],
        ai_disclosure=profile["ai_disclosure"],
        mode="draft_only",
        onboarded_at=now(),
        terms_version=TERMS_VERSION,
        terms_accepted_at=now(),
    )
    db.add(alex)
    db.flush()
    db.add_all([
        Channel(realtor_id=alex.id, kind="email_inbound", value=DEMO_INBOUND_HASH),
        Channel(realtor_id=alex.id, kind="sms_number", value=DEMO_SMS_NUMBER),
        Channel(realtor_id=alex.id, kind="email_from", value=profile["email"]),
        CrmConnection(realtor_id=alex.id, kind="local"),
    ])
    book = JsonCRMConnector(crm_path)
    import_book(db, alex.id, book._contacts, book._activities, book._listings, book._deals)
    seed_listings(db, alex)

    sam = Realtor(
        name="Sam Lee", email="sam@example.com", phone="+15105550150",
        brokerage="Harbor Homes", dre_number="DRE #00000001", markets=["Oakland"],
        showing_availability="Weekends 10am-4pm", tone="Friendly and direct.",
        signature="Sam Lee\nHarbor Homes\n510-555-0150",
        ai_disclosure="(Sent by Sam's assistant.)", mode="draft_only",
    )
    db.add(sam)
    db.flush()
    db.add_all([
        Channel(realtor_id=sam.id, kind="email_inbound", value="sam-demo"),
        Channel(realtor_id=sam.id, kind="sms_number", value="+15105550198"),
        CrmConnection(realtor_id=sam.id, kind="local"),
    ])
    db.commit()
    return alex
