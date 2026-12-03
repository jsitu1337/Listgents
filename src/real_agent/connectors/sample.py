"""A connector backed by a local JSON file.

Used for development, demos and tests until a real CRM is connected.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from real_agent.connectors.base import CRMConnector
from real_agent.models import Activity, Contact, Deal, Listing

DEFAULT_SAMPLE_PATH = Path(__file__).resolve().parents[3] / "data" / "sample_crm.json"

_DATE_FIELDS = {
    "created_on",
    "last_contacted_on",
    "occurred_on",
    "listed_on",
    "expected_close_on",
}


def _parse(record: dict[str, Any]) -> dict[str, Any]:
    return {
        k: date.fromisoformat(v) if k in _DATE_FIELDS and isinstance(v, str) else v
        for k, v in record.items()
    }


class JsonCRMConnector(CRMConnector):
    name = "sample_json"

    def __init__(self, path: str | Path = DEFAULT_SAMPLE_PATH):
        self.path = Path(path)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self._contacts = [Contact(**_parse(r)) for r in raw.get("contacts", [])]
        self._activities = [Activity(**_parse(r)) for r in raw.get("activities", [])]
        self._listings = [Listing(**_parse(r)) for r in raw.get("listings", [])]
        self._deals = [Deal(**_parse(r)) for r in raw.get("deals", [])]

    def list_contacts(self, *, type=None, stage=None, query=None, not_contacted_since=None):
        results = self._contacts
        if type:
            results = [c for c in results if c.type == type]
        if stage:
            results = [c for c in results if c.stage == stage]
        if query:
            q = query.lower()
            results = [
                c
                for c in results
                if q in " ".join(
                    [c.name, c.email or "", c.notes or "", *c.tags, *c.areas]
                ).lower()
            ]
        if not_contacted_since:
            results = [
                c
                for c in results
                if c.last_contacted_on is None or c.last_contacted_on < not_contacted_since
            ]
        return list(results)

    def get_contact(self, contact_id):
        return next((c for c in self._contacts if c.id == contact_id), None)

    def list_activities(self, *, contact_id=None, since=None, limit=None):
        results = self._activities
        if contact_id:
            results = [a for a in results if a.contact_id == contact_id]
        if since:
            results = [a for a in results if a.occurred_on >= since]
        results = sorted(results, key=lambda a: a.occurred_on, reverse=True)
        return results[:limit] if limit else results

    def list_listings(self, *, status=None):
        return [l for l in self._listings if not status or l.status == status]

    def get_listing(self, listing_id):
        return next((l for l in self._listings if l.id == listing_id), None)

    def list_deals(self, *, stage=None, contact_id=None):
        return [
            d
            for d in self._deals
            if (not stage or d.stage == stage) and (not contact_id or d.contact_id == contact_id)
        ]
