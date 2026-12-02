"""CRM access for the service: the local database connector and connector selection."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from real_agent.app.config import AppConfig
from real_agent.app.db import ActivityRow, ContactRow, CrmConnection, DealRow, ListingRow
from real_agent.app.secrets import decrypt
from real_agent.connectors.base import CRMConnector
from real_agent.connectors.sample import _parse
from real_agent.models import Activity, Contact, Deal, Listing


def _dump(obj) -> dict:
    d = asdict(obj)
    return {k: (v.isoformat() if isinstance(v, date) else v) for k, v in d.items()}


class DbCRMConnector(CRMConnector):
    """Reads one realtor's book from the app database. Used when no external CRM is connected."""

    name = "local"

    def __init__(self, db: Session, realtor_id: str):
        self.db = db
        self.realtor_id = realtor_id

    def _rows(self, model):
        return self.db.scalars(select(model).where(model.realtor_id == self.realtor_id)).all()

    def _contacts(self) -> list[Contact]:
        return [Contact(**_parse(r.data)) for r in self._rows(ContactRow)]

    def list_contacts(self, *, type=None, stage=None, query=None, not_contacted_since=None):
        results = self._contacts()
        if type:
            results = [c for c in results if c.type == type]
        if stage:
            results = [c for c in results if c.stage == stage]
        if query:
            q = query.lower()
            results = [c for c in results if q in " ".join([c.name, c.email or "", c.notes or "", *c.tags, *c.areas]).lower()]
        if not_contacted_since:
            results = [c for c in results if c.last_contacted_on is None or c.last_contacted_on < not_contacted_since]
        return results

    def get_contact(self, contact_id):
        row = self.db.scalar(select(ContactRow).where(ContactRow.realtor_id == self.realtor_id, ContactRow.ext_id == contact_id))
        return Contact(**_parse(row.data)) if row else None

    def list_activities(self, *, contact_id=None, since=None, limit=None):
        stmt = select(ActivityRow).where(ActivityRow.realtor_id == self.realtor_id)
        if contact_id:
            stmt = stmt.where(ActivityRow.contact_ext_id == contact_id)
        acts = [Activity(**_parse(r.data)) for r in self.db.scalars(stmt).all()]
        if since:
            acts = [a for a in acts if a.occurred_on >= since]
        acts.sort(key=lambda a: a.occurred_on, reverse=True)
        return acts[:limit] if limit else acts

    def list_listings(self, *, status=None):
        listings = [Listing(**_parse(r.data)) for r in self._rows(ListingRow)]
        return [l for l in listings if not status or l.status == status]

    def get_listing(self, listing_id):
        return next((l for l in self.list_listings() if l.id == listing_id), None)

    def list_deals(self, *, stage=None, contact_id=None):
        deals = [Deal(**_parse(r.data)) for r in self._rows(DealRow)]
        return [d for d in deals if (not stage or d.stage == stage) and (not contact_id or d.contact_id == contact_id)]

    # --- writes used by the service ---------------------------------------
    def log_activity(self, activity: Activity) -> None:
        self.db.add(ActivityRow(realtor_id=self.realtor_id, ext_id=activity.id,
                                contact_ext_id=activity.contact_id, data=_dump(activity)))
        row = self.db.scalar(select(ContactRow).where(ContactRow.realtor_id == self.realtor_id,
                                                      ContactRow.ext_id == activity.contact_id))
        if row:
            data = dict(row.data)
            data["last_contacted_on"] = activity.occurred_on.isoformat()
            row.data = data


def import_book(db: Session, realtor_id: str, contacts, activities, listings, deals) -> None:
    for c in contacts:
        db.add(ContactRow(realtor_id=realtor_id, ext_id=c.id, data=_dump(c)))
    for a in activities:
        db.add(ActivityRow(realtor_id=realtor_id, ext_id=a.id, contact_ext_id=a.contact_id, data=_dump(a)))
    for l in listings:
        db.add(ListingRow(realtor_id=realtor_id, ext_id=l.id, data=_dump(l)))
    for d in deals:
        db.add(DealRow(realtor_id=realtor_id, ext_id=d.id, data=_dump(d)))


def connector_for(db: Session, cfg: AppConfig, realtor_id: str) -> CRMConnector:
    """The realtor's own CRM if connected, otherwise the local database."""
    conn = db.scalar(select(CrmConnection).where(CrmConnection.realtor_id == realtor_id))
    if conn and conn.kind == "followupboss" and conn.api_key_encrypted and cfg.followupboss_system:
        from real_agent.connectors.followupboss import FollowUpBossConnector

        return FollowUpBossConnector(
            api_key=decrypt(cfg.app_secret, conn.api_key_encrypted),
            system=cfg.followupboss_system,
            system_key=cfg.followupboss_system_key,
            listings_from=DbCRMConnector(db, realtor_id),
        )
    return DbCRMConnector(db, realtor_id)
