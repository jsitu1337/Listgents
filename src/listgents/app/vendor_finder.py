"""Find local vendors near a listing (Google Places), for trades the agent has no vendor for.

The coordinator suggests up to three well-reviewed, open businesses closest to the home. Nothing is sent to a
suggested business until the agent keeps it, which adds it to their vendor list like any vendor they typed in.

Google gives a phone number for most businesses but never an email, so the business's own website is checked
for a contact address. A vendor with no email is reached by text.

Searches are cached for 30 days per trade and area, and capped per month below Google's free 1,000 Text Search
(Enterprise) requests, so the pilot never pays for them.
"""

from __future__ import annotations

import math
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from listgents.app.db import CoordListing, Event, Vendor, VendorSuggestion, log_event, now
from listgents.app.seed import e164

API = "https://places.googleapis.com/v1/places:searchText"
FIELDS = ",".join(f"places.{f}" for f in ("id", "displayName", "formattedAddress", "internationalPhoneNumber",
                                          "rating", "userRatingCount", "websiteUri", "location", "businessStatus"))
CACHE_DAYS = 30
PICK = 3
MAX_MILES = 15
RADIUS_M = 16000

# What to type into Maps for each trade.
SEARCH = {
    "inspector": "home inspection services",
    "pest_inspector": "termite and pest inspection",
    "roofer": "roofing contractor",
    "plumber": "plumber",
    "electrician": "electrician",
    "handyman": "handyman services",
    "painter": "house painting contractor",
    "flooring": "flooring installation",
    "landscaper": "landscaping services",
    "pressure_washer": "pressure washing service",
    "junk_removal": "junk removal service",
    "window_washer": "window cleaning service",
    "carpet_cleaner": "carpet cleaning service",
    "cleaner": "house cleaning service",
    "stager": "home staging company",
    "photographer": "real estate photographer",
    "sign_installer": "real estate sign installation",
}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
JUNK_EMAIL = re.compile(r"(example\.|sentry|wixpress|godaddy|domain\.com|yourdomain|email\.com|@sentry|"
                        r"\.(png|jpe?g|gif|svg|webp)$|^(noreply|no-reply|donotreply)@)", re.I)
FREE_MAIL = ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com", "icloud.com", "comcast.net",
             "sbcglobal.net", "att.net", "live.com", "me.com", "msn.com")


class FinderUnavailable(RuntimeError):
    """Not configured, out of searches this month, or Google refused (key or billing)."""


@dataclass
class Place:
    place_id: str
    name: str
    address: str | None
    phone: str | None
    website: str | None
    rating: float | None
    reviews: int | None
    lat: float | None
    lng: float | None
    open: bool = True

    @classmethod
    def of(cls, p: dict) -> "Place":
        loc = p.get("location") or {}
        return cls(place_id=p.get("id", ""), name=(p.get("displayName") or {}).get("text", "").strip(),
                   address=p.get("formattedAddress"), phone=e164(p.get("internationalPhoneNumber")),
                   website=p.get("websiteUri"), rating=p.get("rating"), reviews=p.get("userRatingCount"),
                   lat=loc.get("latitude"), lng=loc.get("longitude"),
                   open=p.get("businessStatus", "OPERATIONAL") == "OPERATIONAL")


def miles_between(a_lat, a_lng, b_lat, b_lng) -> float | None:
    if None in (a_lat, a_lng, b_lat, b_lng):
        return None
    r = 3958.8
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lng - a_lng)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def best_email(html: str, website: str | None) -> str | None:
    """The contact address a business lists on its site: its own domain first, then a free-mail address."""
    host = (urlparse(website or "").hostname or "").lower().removeprefix("www.")
    found = []
    for m in EMAIL_RE.findall(html or ""):
        m = m.strip(".").lower()
        if JUNK_EMAIL.search(m) or m in found:
            continue
        found.append(m)
    own = [m for m in found if host and m.split("@")[1].removeprefix("www.") == host]
    free = [m for m in found if m.split("@")[1] in FREE_MAIL]
    return (own or free or [None])[0]


def pick(places: list[Place], lat, lng, exclude_names: set[str], exclude_phones: set[str],
         exclude_ids: set[str], n: int = PICK) -> list[tuple[Place, float | None]]:
    """The n closest open businesses with strong reviews, skipping ones the agent already has or turned down.
    If too few clear the bar, the bar drops a little rather than suggesting nothing."""
    def ok(p: Place) -> bool:
        return (p.open and p.name and p.place_id not in exclude_ids and p.name.lower() not in exclude_names
                and not (p.phone and p.phone in exclude_phones) and (p.phone or p.website))

    cands = []
    for p in places:
        if not ok(p):
            continue
        d = miles_between(lat, lng, p.lat, p.lng)
        if d is not None and d > MAX_MILES:
            continue
        cands.append((p, d))
    for min_rating, min_reviews in ((4.5, 5), (4.0, 3)):
        good = [(p, d) for p, d in cands if (p.rating or 0) >= min_rating and (p.reviews or 0) >= min_reviews]
        if len(good) >= n or (min_rating, min_reviews) == (4.0, 3):
            good.sort(key=lambda pd: (pd[1] if pd[1] is not None else 99, -(pd[0].reviews or 0)))
            return good[:n]
    return []


class VendorFinder:
    def __init__(self, cfg, http: httpx.Client | None = None, web: httpx.Client | None = None):
        self.cfg = cfg
        self.http = http or httpx.Client(timeout=10)
        self.web = web or httpx.Client(timeout=4, follow_redirects=True,
                                       headers={"User-Agent": "Mozilla/5.0 (compatible; Listgents/1.0)"})

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.google_places_api_key)

    def used_this_month(self, db: Session) -> int:
        start = now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return db.scalar(select(func.count()).select_from(Event).where(
            Event.kind == "vendor_search", Event.at >= start)) or 0

    def _query(self, trade: str, listing: CoordListing) -> tuple[str, dict]:
        what = SEARCH.get(trade, trade.replace("_", " "))
        if listing.latitude is not None and listing.longitude is not None:
            body = {"textQuery": what, "pageSize": 20, "locationBias": {"circle": {
                "center": {"latitude": listing.latitude, "longitude": listing.longitude}, "radius": RADIUS_M}}}
            key = f"{trade}@{listing.latitude:.2f},{listing.longitude:.2f}"
        else:
            where = ", ".join(x for x in (listing.address, listing.city, listing.zip) if x)
            body = {"textQuery": f"{what} near {where}", "pageSize": 20}
            key = f"{trade}@{(listing.zip or listing.city or listing.address or '').lower()}"
        return key, body

    def _cached(self, db: Session, key: str) -> list[dict] | None:
        rows = db.scalars(select(Event).where(Event.kind.in_(("vendor_search", "vendor_search_cached")),
                                              Event.at >= now() - timedelta(days=CACHE_DAYS))
                          .order_by(Event.at.desc()).limit(500))
        for e in rows:
            d = e.detail or {}
            if d.get("key") == key and "places" in d:
                return d["places"]
        return None

    def search(self, db: Session, realtor_id: str, listing: CoordListing, trade: str) -> list[Place]:
        if not self.enabled:
            raise FinderUnavailable("Finding local vendors isn't set up yet.")
        key, body = self._query(trade, listing)
        hit = self._cached(db, key)
        if hit is not None:
            log_event(db, "vendor_search_cached", f"realtor:{realtor_id}", realtor_id, None, key=key,
                      listing_id=listing.id, places=hit)
            return [Place.of(p) for p in hit]
        from listgents.app import costs

        if costs.over_cap(db, self.cfg, listing.id):
            costs._alert_once(db, self.cfg, listing.id, getattr(self, "svc", None), "google")
            raise FinderUnavailable("Finding vendors is paused for this listing. Add vendors by hand for now.")
        if self.used_this_month(db) >= self.cfg.vendor_searches_per_month:
            raise FinderUnavailable("This month's free vendor searches are used up. Add vendors by hand for now.")
        try:
            r = self.http.post(API, json=body, headers={"X-Goog-Api-Key": self.cfg.google_places_api_key,
                                                        "X-Goog-FieldMask": FIELDS})
        except httpx.HTTPError:
            raise FinderUnavailable("Couldn't reach Google to find vendors. Try again in a minute.")
        if r.status_code in (401, 403):
            raise FinderUnavailable("Google refused the vendor search (check the Places API key, that Places API "
                                    "(New) is enabled, and that billing is on).")
        if r.status_code >= 300:
            raise FinderUnavailable("Vendor search is unavailable right now. Try again later.")
        places = (r.json() or {}).get("places") or []
        costs.record(db, "google", "places_text_search_enterprise", realtor_id=realtor_id, listing_id=listing.id,
                     purpose=f"find_{trade}")
        log_event(db, "vendor_search", f"realtor:{realtor_id}", realtor_id, None, key=key, listing_id=listing.id,
                  places=places)
        return [Place.of(p) for p in places]

    def _email_for(self, website: str | None) -> str | None:
        if not website or not website.startswith("http"):
            return None
        for path in ("", "/contact", "/contact-us"):
            try:
                r = self.web.get(urljoin(website, path) if path else website)
            except httpx.HTTPError:
                continue
            if r.status_code < 300 and "html" in r.headers.get("content-type", "html"):
                found = best_email(r.text, website)
                if found:
                    return found
        return None

    def suggest(self, db: Session, realtor_id: str, listing: CoordListing, trade: str) -> list[VendorSuggestion]:
        """Up to three new suggestions for this trade on this listing (the open ones already there count)."""
        mine = db.scalars(select(VendorSuggestion).where(VendorSuggestion.listing_id == listing.id,
                                                         VendorSuggestion.trade == trade)).all()
        current = [s for s in mine if s.status == "new"]
        if len(current) >= PICK:
            return current
        places = self.search(db, realtor_id, listing, trade)
        vendors = db.scalars(select(Vendor).where(Vendor.realtor_id == realtor_id)).all()
        names = {(v.company or "").lower() for v in vendors} | {v.name.lower() for v in vendors}
        phones = {v.phone for v in vendors if v.phone}
        turned_down = {s.place_id for (s,) in db.execute(select(VendorSuggestion).where(
            VendorSuggestion.realtor_id == realtor_id, VendorSuggestion.trade == trade,
            VendorSuggestion.status == "skipped"))} | {s.place_id for s in mine}
        chosen = pick(places, listing.latitude, listing.longitude, names, phones, turned_down,
                      n=PICK - len(current))
        with ThreadPoolExecutor(max_workers=PICK) as pool:
            emails = list(pool.map(lambda pd: self._email_for(pd[0].website), chosen))
        out = []
        for (p, miles), email in zip(chosen, emails):
            s = VendorSuggestion(realtor_id=realtor_id, listing_id=listing.id, trade=trade, place_id=p.place_id,
                                 name=p.name[:200], address=p.address, phone=p.phone, email=email,
                                 website=p.website, rating=p.rating, reviews=p.reviews,
                                 miles=round(miles, 1) if miles is not None else None)
            db.add(s)
            out.append(s)
        db.flush()
        log_event(db, "vendors_suggested", "system", realtor_id, None, listing_id=listing.id, trade=trade,
                  found=[s.name for s in out])
        return current + out


def keep(db: Session, realtor_id: str, s: VendorSuggestion) -> Vendor:
    """Add a suggested business to the agent's vendor list."""
    if s.vendor_id:
        return db.get(Vendor, s.vendor_id)
    stars = f"{s.rating:.1f}★ from {s.reviews} Google review{'s' if s.reviews != 1 else ''}" if s.rating else ""
    bits = [x for x in (f"Found near the listing{f' ({s.miles} mi)' if s.miles is not None else ''}", stars,
                        s.address, s.website) if x]
    listing = db.get(CoordListing, s.listing_id)
    v = Vendor(realtor_id=realtor_id, name=s.name, company=s.name, trade=s.trade, email=s.email, phone=s.phone,
               prefers="email" if s.email else "sms", notes=". ".join(bits),
               service_areas=[listing.city] if listing and listing.city else None)
    db.add(v)
    db.flush()
    s.status, s.vendor_id = "kept", v.id
    log_event(db, "vendor_kept", f"realtor:{realtor_id}", realtor_id, None, listing_id=s.listing_id,
              trade=s.trade, vendor_id=v.id, name=s.name)
    return v


def skip(db: Session, realtor_id: str, s: VendorSuggestion) -> None:
    s.status = "skipped"
    log_event(db, "vendor_skipped", f"realtor:{realtor_id}", realtor_id, None, listing_id=s.listing_id,
              trade=s.trade, name=s.name)
