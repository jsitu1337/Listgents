"""Follow Up Boss connector (read contacts, history and deals; write notes).

Auth follows Follow Up Boss's docs: each user's API key as the HTTP Basic
username with an empty password, plus the X-System and X-System-Key headers
that identify this app once it is registered with Follow Up Boss.

NOT YET TESTED AGAINST A LIVE ACCOUNT. The response field names below
(`people`, `emails[].value`, `stage`, `notes`, `calls`, `deals`, ...) follow
the public API reference as best understood; confirm them with a trial
account before the pilot and adjust `_contact()` and friends.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import httpx

from listgents.connectors.base import CRMConnector
from listgents.models import Activity, Contact, Deal

BASE_URL = "https://api.followupboss.com/v1"

STAGE_MAP = {
    "lead": "new", "new": "new", "prospect": "nurture", "nurture": "nurture", "attempted contact": "new",
    "active client": "active", "hot prospect": "active", "pending": "under_contract",
    "under contract": "under_contract", "closed": "closed", "past client": "closed", "sphere": "nurture",
    "trash": "lost", "lost": "lost", "unresponsive": "lost",
}


def _day(value: Any) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def _first(items: list | None) -> str | None:
    for i in items or []:
        if i.get("isPrimary"):
            return i.get("value")
    return (items or [{}])[0].get("value") if items else None


class FollowUpBossConnector(CRMConnector):
    name = "followupboss"

    def __init__(self, api_key: str, system: str, system_key: str = "", listings_from: CRMConnector | None = None,
                 http: httpx.Client | None = None, max_people: int = 1000):
        self.http = http or httpx.Client(base_url=BASE_URL, timeout=20)
        self.auth = (api_key, "")
        self.headers = {"X-System": system, "X-System-Key": system_key, "Accept": "application/json"}
        self.listings_from = listings_from
        self.max_people = max_people
        self._people_cache: list[Contact] | None = None

    def _get(self, path: str, **params) -> dict:
        r = self.http.get(path, params=params, auth=self.auth, headers=self.headers)
        r.raise_for_status()
        return r.json()

    # --- mapping ---------------------------------------------------------
    @staticmethod
    def _contact(p: dict) -> Contact:
        tags = [t if isinstance(t, str) else t.get("name", "") for t in p.get("tags") or []]
        stage_name = (p.get("stage") or "").strip().lower()
        ctype = "past_client" if stage_name == "past client" else (
            "seller" if any("seller" in t.lower() for t in tags) else "buyer")
        name = p.get("name") or " ".join(x for x in [p.get("firstName"), p.get("lastName")] if x) or f"Person {p.get('id')}"
        return Contact(
            id=str(p.get("id")), name=name, type=ctype, stage=STAGE_MAP.get(stage_name, "nurture"),
            email=_first(p.get("emails")), phone=_first(p.get("phones")), source=p.get("source"),
            budget_max=p.get("price") or None, tags=tags, notes=p.get("background") or None,
            created_on=_day(p.get("created")), last_contacted_on=_day(p.get("lastActivity") or p.get("updated")),
        )

    # --- CRMConnector -----------------------------------------------------
    def _people(self) -> list[Contact]:
        if self._people_cache is None:
            people, offset = [], 0
            while len(people) < self.max_people:
                data = self._get("/people", limit=100, offset=offset, sort="-updated")
                batch = data.get("people", [])
                people.extend(self._contact(p) for p in batch)
                if len(batch) < 100:
                    break
                offset += 100
            self._people_cache = people
        return self._people_cache

    def list_contacts(self, *, type=None, stage=None, query=None, not_contacted_since=None):
        results = self._people()
        if type:
            results = [c for c in results if c.type == type]
        if stage:
            results = [c for c in results if c.stage == stage]
        if query:
            q = query.lower()
            results = [c for c in results if q in " ".join([c.name, c.email or "", c.notes or "", *c.tags]).lower()]
        if not_contacted_since:
            results = [c for c in results if c.last_contacted_on is None or c.last_contacted_on < not_contacted_since]
        return results

    def get_contact(self, contact_id):
        try:
            return self._contact(self._get(f"/people/{contact_id}"))
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise

    def list_activities(self, *, contact_id=None, since=None, limit=None):
        if not contact_id:
            return []  # account-wide history isn't pulled in the pilot
        acts: list[Activity] = []
        for n in self._get("/notes", personId=contact_id, limit=25).get("notes", []):
            acts.append(Activity(id=f"note_{n.get('id')}", contact_id=str(contact_id), type="note",
                                 occurred_on=_day(n.get("created")) or date.today(),
                                 summary=(n.get("subject") + ": " if n.get("subject") else "") + (n.get("body") or "")[:400]))
        for c in self._get("/calls", personId=contact_id, limit=25).get("calls", []):
            acts.append(Activity(id=f"call_{c.get('id')}", contact_id=str(contact_id), type="call",
                                 occurred_on=_day(c.get("created")) or date.today(),
                                 summary=(c.get("note") or "Call")[:400],
                                 direction="inbound" if c.get("isIncoming") else "outbound"))
        if since:
            acts = [a for a in acts if a.occurred_on >= since]
        acts.sort(key=lambda a: a.occurred_on, reverse=True)
        return acts[:limit] if limit else acts

    def list_listings(self, *, status=None):
        # Follow Up Boss doesn't hold listings; keep them in Listgents' own table.
        return self.listings_from.list_listings(status=status) if self.listings_from else []

    def get_listing(self, listing_id):
        return self.listings_from.get_listing(listing_id) if self.listings_from else None

    def list_deals(self, *, stage=None, contact_id=None):
        params = {"limit": 100}
        if contact_id:
            params["personId"] = contact_id
        deals = []
        for d in self._get("/deals", **params).get("deals", []):
            people = d.get("people") or [{}]
            stage_name = (d.get("stageName") or d.get("stage") or "").lower()
            mapped = ("closed" if "closed" in stage_name else "under_contract" if "contract" in stage_name or "pending" in stage_name
                      else "offer" if "offer" in stage_name else "showing" if "show" in stage_name else "lead")
            deals.append(Deal(id=str(d.get("id")), contact_id=str(people[0].get("id", contact_id or "")),
                              side="sell" if "list" in (d.get("pipelineName") or "").lower() else "buy",
                              stage=mapped, value=d.get("price"), expected_close_on=_day(d.get("projectedCloseDate")),
                              next_step=d.get("description")))
        return [d for d in deals if not stage or d.stage == stage]

    # --- write-back -------------------------------------------------------
    def add_note(self, contact_id: str, subject: str, body: str) -> None:
        r = self.http.post("/notes", json={"personId": int(contact_id) if str(contact_id).isdigit() else contact_id,
                                           "subject": subject, "body": body},
                           auth=self.auth, headers=self.headers)
        r.raise_for_status()
