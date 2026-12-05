"""Address suggestions while an agent types a listing's address (Google Places Autocomplete, New).

The browser never sees the Google key: it asks Listgents, Listgents asks Google. Each typing session carries one
session token, so Google bills the keystrokes and the final pick as one session (Autocomplete requests, then
one Place Details Essentials request for the address parts and map point).
"""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque

import httpx

AUTOCOMPLETE = "https://places.googleapis.com/v1/places:autocomplete"
DETAILS = "https://places.googleapis.com/v1/places/{id}"
DETAIL_FIELDS = "addressComponents,location,formattedAddress"  # all Place Details Essentials
PER_HOUR = 300  # suggestions per agent per hour: plenty for typing, a ceiling for a stuck script

_TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class AddressSearchUnavailable(RuntimeError):
    pass


class AddressSearch:
    def __init__(self, cfg, http: httpx.Client | None = None):
        self.cfg = cfg
        self.http = http or httpx.Client(timeout=6)
        self._recent: dict[str, deque] = defaultdict(deque)

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.google_places_api_key)

    def _headers(self, fields: str | None = None) -> dict:
        h = {"X-Goog-Api-Key": self.cfg.google_places_api_key}
        if fields:
            h["X-Goog-FieldMask"] = fields
        return h

    def _allow(self, who: str) -> bool:
        q, now = self._recent[who], time.monotonic()
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= PER_HOUR:
            return False
        q.append(now)
        return True

    @staticmethod
    def _session(token: str) -> str | None:
        return token if token and _TOKEN.match(token) else None

    def suggest(self, who: str, text: str, session: str = "") -> list[dict]:
        """Up to 5 US street addresses matching what's typed so far."""
        text = (text or "").strip()[:120]
        if not self.enabled or len(text) < 3:
            return []
        if not self._allow(who):
            raise AddressSearchUnavailable("Too many address searches. Type the address in full.")
        body = {"input": text, "includedRegionCodes": ["us"],
                "includedPrimaryTypes": ["street_address", "premise", "subpremise"]}
        if self._session(session):
            body["sessionToken"] = session
        try:
            r = self.http.post(AUTOCOMPLETE, json=body, headers=self._headers(
                "suggestions.placePrediction.placeId,suggestions.placePrediction.structuredFormat,"
                "suggestions.placePrediction.text"))
        except httpx.HTTPError:
            raise AddressSearchUnavailable("Address suggestions aren't available right now.")
        if r.status_code >= 300:
            raise AddressSearchUnavailable("Address suggestions aren't available right now.")
        out = []
        for s in (r.json() or {}).get("suggestions", [])[:5]:
            p = s.get("placePrediction") or {}
            fmt = p.get("structuredFormat") or {}
            main = (fmt.get("mainText") or {}).get("text") or (p.get("text") or {}).get("text") or ""
            if p.get("placeId") and main:
                out.append({"id": p["placeId"], "main": main,
                            "secondary": (fmt.get("secondaryText") or {}).get("text", "")})
        return out

    def place(self, place_id: str, session: str = "") -> dict:
        """Street, city, state, ZIP and map point for a picked suggestion."""
        if not self.enabled or not re.match(r"^[A-Za-z0-9_-]{10,300}$", place_id or ""):
            raise AddressSearchUnavailable("Couldn't use that address. Type it in instead.")
        params = {"sessionToken": session} if self._session(session) else None
        try:
            r = self.http.get(DETAILS.format(id=place_id), params=params, headers=self._headers(DETAIL_FIELDS))
        except httpx.HTTPError:
            raise AddressSearchUnavailable("Couldn't use that address. Type it in instead.")
        if r.status_code >= 300:
            raise AddressSearchUnavailable("Couldn't use that address. Type it in instead.")
        return parse_place(r.json() or {})


def parse_place(d: dict) -> dict:
    parts = {}
    for c in d.get("addressComponents") or []:
        for t in c.get("types") or []:
            parts.setdefault(t, c)
    def long(t):
        return (parts.get(t) or {}).get("longText") or ""
    def short(t):
        return (parts.get(t) or {}).get("shortText") or ""
    street = " ".join(x for x in (long("street_number"), short("route") or long("route")) if x)
    if long("subpremise"):
        street += f" #{long('subpremise')}"
    city = long("locality") or long("sublocality") or long("postal_town") or long("administrative_area_level_3")
    loc = d.get("location") or {}
    return {"address": street or (d.get("formattedAddress") or "").split(",")[0], "city": city,
            "state": short("administrative_area_level_1"), "zip": long("postal_code"),
            "latitude": loc.get("latitude"), "longitude": loc.get("longitude")}
