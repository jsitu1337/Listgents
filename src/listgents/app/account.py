"""The realtor's account: time zone, plan and usage, terms acceptance, data export and deletion.

Kept apart from the web routes so the sweep, alerts and tests can use the same rules.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, available_timezones

from sqlalchemy import func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from listgents.app.db import (Action, CoordListing, CoordSettings, CoordTask, MessageOut, PlaybookLesson,
                               Quote, Realtor, Vendor, log_event, now)

# Bump when the Terms or Privacy Policy change in a way people must agree to again.
TERMS_VERSION = "2026-12-05"
DELETION_GRACE_DAYS = 30

# The zones a US realtor is likely to pick, first; any valid IANA name is accepted.
COMMON_ZONES = [
    ("America/Los_Angeles", "Pacific"), ("America/Denver", "Mountain"), ("America/Phoenix", "Arizona"),
    ("America/Chicago", "Central"), ("America/New_York", "Eastern"), ("America/Anchorage", "Alaska"),
    ("Pacific/Honolulu", "Hawaii"),
]


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    price: str
    blurb: str


PLANS = {
    "pilot": Plan("pilot", "Pilot", "Free", "Full access while we build Listgents with you. No card needed."),
    "solo": Plan("solo", "Solo", "Set after the pilot", "One agent, unlimited listings."),
    "team": Plan("team", "Team", "Set after the pilot", "Several agents and a shared vendor list."),
}


def tz_for(cfg, realtor: Realtor | None = None) -> ZoneInfo:
    """The realtor's own time zone, else the app default, else UTC."""
    for name in ((realtor.timezone if realtor else None), cfg.timezone, "UTC"):
        if name:
            try:
                return ZoneInfo(name)
            except Exception:
                continue
    return ZoneInfo("UTC")


def valid_zone(name: str) -> bool:
    return bool(name) and name in available_timezones()


def alert_channel(realtor: Realtor) -> str:
    """Where urgent alerts go: their choice, but never a text without a cell number."""
    if realtor.alert_channel == "email" or not realtor.phone:
        return "email"
    return "sms"


def terms_current(realtor: Realtor) -> bool:
    return realtor.terms_version == TERMS_VERSION


def accept_terms(db: Session, realtor: Realtor, how: str) -> None:
    realtor.terms_version, realtor.terms_accepted_at = TERMS_VERSION, now()
    log_event(db, "terms_accepted", f"realtor:{realtor.id}", realtor.id, None, version=TERMS_VERSION, how=how)


def sign_out_everywhere(db: Session, realtor: Realtor) -> None:
    realtor.session_epoch = (realtor.session_epoch or 0) + 1
    log_event(db, "signed_out_everywhere", f"realtor:{realtor.id}", realtor.id, None)


def request_deletion(db: Session, realtor: Realtor) -> datetime:
    realtor.deletion_requested_at = now()
    sign_out_everywhere(db, realtor)
    log_event(db, "deletion_requested", f"realtor:{realtor.id}", realtor.id, None)
    return realtor.deletion_requested_at + timedelta(days=DELETION_GRACE_DAYS)


def cancel_deletion(db: Session, realtor: Realtor) -> None:
    realtor.deletion_requested_at = None
    log_event(db, "deletion_cancelled", f"realtor:{realtor.id}", realtor.id, None)


def deletion_date(realtor: Realtor) -> datetime | None:
    if not realtor.deletion_requested_at:
        return None
    return realtor.deletion_requested_at + timedelta(days=DELETION_GRACE_DAYS)


def usage(db: Session, realtor: Realtor, cfg, at: datetime | None = None) -> dict:
    """This calendar month so far, in the realtor's time zone."""
    tz = tz_for(cfg, realtor)
    local = (at or datetime.now(timezone.utc)).astimezone(tz)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    since = start.astimezone(timezone.utc).replace(tzinfo=None)
    rid = realtor.id

    def count(stmt):
        return db.scalar(stmt) or 0

    sent = dict(db.execute(select(MessageOut.channel, func.count()).where(
        MessageOut.realtor_id == rid, MessageOut.created_at >= since).group_by(MessageOut.channel)).all())
    return {
        "month": start.strftime("%B %Y"),
        "active_listings": count(select(func.count()).select_from(CoordListing).where(
            CoordListing.realtor_id == rid, CoordListing.stage.in_(("signed", "prep")))),
        "new_listings": count(select(func.count()).select_from(CoordListing).where(
            CoordListing.realtor_id == rid, CoordListing.created_at >= since)),
        "emails": sent.get("email", 0),
        "texts": sent.get("sms", 0),
        "auto_booked": count(select(func.count()).select_from(Action).where(
            Action.realtor_id == rid, Action.auto.is_(True), Action.created_at >= since)),
        "approved": count(select(func.count()).select_from(Action).where(
            Action.realtor_id == rid, Action.status == "sent", Action.auto.is_(False),
            Action.created_at >= since)),
    }


def _row(obj) -> dict:
    out = {}
    for attr in sa_inspect(obj).mapper.column_attrs:
        v = getattr(obj, attr.key, None)
        out[attr.columns[0].name] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


def export(db: Session, realtor: Realtor) -> dict:
    """Everything Listgents keeps for this account, as plain JSON. Secrets (CRM keys) are left out."""
    rid = realtor.id
    listings = db.scalars(select(CoordListing).where(CoordListing.realtor_id == rid)).all()
    ids = [x.id for x in listings]
    tasks = db.scalars(select(CoordTask).where(CoordTask.listing_id.in_(ids))).all() if ids else []
    task_ids = [t.id for t in tasks]
    log_event(db, "data_exported", f"realtor:{rid}", rid, None)
    return {
        "exported_at": now().isoformat(),
        "account": _row(realtor),
        "settings": [_row(s) for s in db.scalars(select(CoordSettings).where(CoordSettings.realtor_id == rid))],
        "vendors": [_row(v) for v in db.scalars(select(Vendor).where(Vendor.realtor_id == rid))],
        "listings": [_row(x) for x in listings],
        "tasks": [_row(t) for t in tasks],
        "quotes": [_row(q) for q in db.scalars(select(Quote).where(Quote.task_id.in_(task_ids)))] if task_ids else [],
        "actions": [_row(a) for a in db.scalars(select(Action).where(Action.realtor_id == rid))],
        "messages_sent": [_row(m) for m in db.scalars(select(MessageOut).where(MessageOut.realtor_id == rid))],
        "lessons": [_row(x) for x in db.scalars(select(PlaybookLesson).where(PlaybookLesson.realtor_id == rid))],
    }
