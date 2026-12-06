"""Home details by address from public records (RentCast), so the coordinator knows the house.

Lookups are cached (the same address isn't paid for twice) and capped per month below the free plan's
50 requests, so the pilot never runs into overage charges. Anything RentCast doesn't know, the agent
types in; everything it returns stays editable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from listgents.app.db import Event, log_event, now

API = "https://api.rentcast.io/v1/properties"
CACHE_DAYS = 90
TYPES = ["Single Family", "Condo", "Townhouse", "Multi-Family", "Manufactured", "Land", "Apartment"]
FEATURE_KEYS = ("floorCount", "garage", "garageSpaces", "garageType", "pool", "poolType", "fireplace",
                "heatingType", "coolingType", "roofType", "exteriorType", "foundationType", "architectureType")


class LookupUnavailable(RuntimeError):
    """Not configured, out of lookups this month, or RentCast refused (key or billing)."""


@dataclass
class Facts:
    address: str | None = None
    city: str | None = None
    zip: str | None = None
    beds: int | None = None
    baths: str | None = None
    sqft: int | None = None
    lot_sqft: int | None = None
    year_built: int | None = None
    property_type: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    features: dict | None = None
    county: str | None = None

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


def _baths(v) -> str | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return str(int(f)) if f == int(f) else f"{f:g}"


def _int(v) -> int | None:
    try:
        return int(round(float(v))) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def from_record(r: dict) -> Facts:
    feats = {k: v for k, v in (r.get("features") or {}).items() if k in FEATURE_KEYS and v not in (None, "", False)}
    return Facts(address=r.get("addressLine1"), city=r.get("city"), zip=r.get("zipCode"),
                 beds=_int(r.get("bedrooms")), baths=_baths(r.get("bathrooms")), sqft=_int(r.get("squareFootage")),
                 lot_sqft=_int(r.get("lotSize")), year_built=_int(r.get("yearBuilt")),
                 property_type=r.get("propertyType"), latitude=r.get("latitude"), longitude=r.get("longitude"),
                 features=feats or None, county=r.get("county"))


def normalize(address: str, city: str = "", state: str = "CA") -> str:
    parts = [p for p in (address, city, state) if p and p.strip()]
    return re.sub(r"\s+", " ", ", ".join(p.strip() for p in parts)).strip()


def summary(f) -> str:
    """'3 bed / 2 bath single-family home, 1,720 sq ft on a 5,000 sq ft lot, built 1948' (whatever is known).
    `f` is a Facts or a CoordListing."""
    get = (lambda k: getattr(f, k, None))
    rooms = " / ".join(x for x in (f"{get('beds')} bed" if get("beds") else "",
                                   f"{get('baths')} bath" if get("baths") else "") if x)
    kind = (get("property_type") or "").strip()
    kind = {"Single Family": "single-family home", "Condo": "condo", "Townhouse": "townhouse",
            "Multi-Family": "multi-family building", "Manufactured": "manufactured home"}.get(kind, "home" if rooms else "")
    head = " ".join(x for x in (rooms, kind) if x)
    size = ""
    if get("sqft"):
        size = f"{get('sqft'):,} sq ft"
        if get("lot_sqft"):
            size += f" on a {get('lot_sqft'):,} sq ft lot"
    elif get("lot_sqft"):
        size = f"{get('lot_sqft'):,} sq ft lot"
    feats = get("home_features") if hasattr(f, "home_features") else get("features")
    stories = (feats or {}).get("floorCount")
    bits = [x for x in (head, size, f"{stories} stories" if stories and stories > 1 else "",
                        f"built {get('year_built')}" if get("year_built") else "") if x]
    return ", ".join(bits)


class PropertyLookup:
    def __init__(self, cfg, http: httpx.Client | None = None):
        self.cfg = cfg
        self.http = http or httpx.Client(timeout=10)

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.rentcast_api_key)

    def used_this_month(self, db: Session) -> int:
        start = now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return db.scalar(select(func.count()).select_from(Event).where(
            Event.kind == "property_lookup", Event.at >= start)) or 0

    def _cached(self, db: Session, query: str) -> dict | None:
        rows = db.scalars(select(Event).where(Event.kind.in_(("property_lookup", "property_lookup_cached")),
                                              Event.at >= now() - timedelta(days=CACHE_DAYS))
                          .order_by(Event.at.desc()).limit(500))
        for e in rows:
            d = e.detail or {}
            if d.get("query", "").lower() == query.lower() and "facts" in d:
                return d["facts"]
        return None

    def lookup(self, db: Session, realtor_id: str, address: str, city: str = "", state: str = "CA") -> Facts | None:
        """Facts for the address, or None if records have no match. Raises LookupUnavailable."""
        if not self.enabled:
            raise LookupUnavailable("Property lookup isn't set up.")
        query = normalize(address, city, state)
        if len(query) < 6:
            return None
        hit = self._cached(db, query)
        if hit is not None:
            log_event(db, "property_lookup_cached", f"realtor:{realtor_id}", realtor_id, None, query=query, facts=hit)
            return Facts(**hit) if hit else None
        if self.used_this_month(db) >= self.cfg.property_lookups_per_month:
            raise LookupUnavailable("This month's free property lookups are used up. Enter the details by hand.")
        try:
            r = self.http.get(API, params={"address": query, "limit": 1},
                              headers={"X-Api-Key": self.cfg.rentcast_api_key, "Accept": "application/json"})
        except httpx.HTTPError:
            raise LookupUnavailable("Couldn't reach the property records service. Enter the details by hand.")
        if r.status_code == 404:
            facts = None
        elif r.status_code in (401, 403):
            raise LookupUnavailable("The property records service refused the request (check the RentCast key "
                                    "and plan).")
        elif r.status_code >= 300:
            raise LookupUnavailable("Property records are unavailable right now. Enter the details by hand.")
        else:
            data = r.json()
            rec = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) and data else None)
            facts = from_record(rec) if rec else None
        log_event(db, "property_lookup", f"realtor:{realtor_id}", realtor_id, None, query=query,
                  facts=facts.as_dict() if facts else {})
        from listgents.app import costs

        costs.record(db, "rentcast", "property_lookup", realtor_id=realtor_id, purpose="home_lookup")
        return facts


# What each kind of vendor needs to price the job. The agent's own notes on the task come first; these
# only add the house facts that matter for that trade (a painter needs the size, not the year built).
TRADE_FACTS = {
    "painter": ("sqft", "stories"),
    "cleaner": ("rooms", "sqft"),
    "carpet_cleaner": ("beds", "sqft"),
    "flooring": ("sqft",),
    "landscaper": ("lot",),
    "pressure_washer": ("lot", "stories"),
    "window_washer": ("sqft", "stories"),
    "stager": ("kind", "rooms", "sqft"),
    "photographer": ("kind", "rooms", "sqft", "lot"),
    "inspector": ("kind", "rooms", "sqft", "year"),
    "pest_inspector": ("kind", "sqft", "year", "foundation"),
    "roofer": ("stories", "roof", "sqft", "year"),
    "plumber": ("baths", "year"),
    "electrician": ("sqft", "year"),
    "handyman": ("kind", "sqft"),
}


def details_for_trade(listing, trade: str | None) -> str:
    """The house facts one vendor needs, e.g. '1,720 sq ft, 2 stories' for a painter; '' when none apply."""
    keys = TRADE_FACTS.get(trade or "", ())
    if not keys:
        return ""
    g = lambda k: getattr(listing, k, None)  # noqa: E731
    feats = g("home_features") or {}
    kind = {"Single Family": "single-family home", "Condo": "condo", "Townhouse": "townhouse",
            "Multi-Family": "multi-family building", "Manufactured": "manufactured home"}.get(g("property_type") or "")
    out = []
    for k in keys:
        if k == "kind" and kind:
            out.append(kind)
        elif k == "rooms" and (g("beds") or g("baths")):
            out.append(" / ".join(x for x in (f"{g('beds')} bed" if g("beds") else "",
                                               f"{g('baths')} bath" if g("baths") else "") if x))
        elif k == "beds" and g("beds"):
            out.append(f"{g('beds')} bedrooms")
        elif k == "baths" and g("baths"):
            out.append(f"{g('baths')} bathrooms")
        elif k == "sqft" and g("sqft"):
            out.append(f"{g('sqft'):,} sq ft")
        elif k == "lot" and g("lot_sqft"):
            out.append(f"{g('lot_sqft'):,} sq ft lot")
        elif k == "stories" and feats.get("floorCount"):
            n = feats["floorCount"]
            out.append("single story" if n == 1 else f"{n} stories")
        elif k == "year" and g("year_built"):
            out.append(f"built {g('year_built')}")
        elif k == "roof" and feats.get("roofType"):
            out.append(f"{feats['roofType'].lower()} roof")
        elif k == "foundation" and feats.get("foundationType"):
            out.append(f"{feats['foundationType'].lower()} foundation")
    # "3 bed / 2 bath single-family home" reads better than "single-family home, 3 bed / 2 bath"
    if len(out) >= 2 and kind and out[0] == kind and "bed" in out[1]:
        out = [f"{out[1]} {kind}"] + out[2:]
    return ", ".join(out)
