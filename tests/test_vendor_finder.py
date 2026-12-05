"""Finding local vendors near a listing (Google Places): picking, emails from websites, keep/skip, the switch."""

import json
import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, db_with_demo, make_client, task  # noqa: E402

from listgents.app import coordinator as co  # noqa: E402
from listgents.app import vendor_finder as vf  # noqa: E402
from listgents.app.config import AppConfig  # noqa: E402
from listgents.app.db import Action, CoordListing, Vendor, VendorSuggestion  # noqa: E402

HOME = (37.7465, -122.2507)  # Bay Farm, Alameda


def place(pid, name, lat, lng, rating=4.8, reviews=20, phone="+1 510-555-0100", site=None, status="OPERATIONAL"):
    p = {"id": pid, "displayName": {"text": name}, "formattedAddress": f"{pid} St, Alameda, CA 94501",
         "rating": rating, "userRatingCount": reviews, "location": {"latitude": lat, "longitude": lng},
         "businessStatus": status}
    if phone:
        p["internationalPhoneNumber"] = phone
    if site:
        p["websiteUri"] = site
    return p


PLACES = [
    place("far", "Faraway Painting", 37.90, -122.30, phone="+1 510-555-0101"),  # ~11 mi, still allowed
    place("near", "Bay Farm Painters", 37.7430, -122.2520, rating=4.6, reviews=9, phone="+1 510-555-0102",
          site="https://bayfarmpainters.com"),
    place("mid", "Island Painting", 37.7665, -122.2536, phone="+1 510-555-0103", site="https://islandpaint.co"),
    place("closed", "Gone Painting", 37.7466, -122.2508, status="CLOSED_PERMANENTLY"),
    place("weak", "Meh Painting", 37.7470, -122.2510, rating=3.2, reviews=40, phone="+1 510-555-0104"),
    place("new", "Brand New Painting", 37.7468, -122.2509, rating=5.0, reviews=1, phone="+1 510-555-0105"),
    place("next", "Next Coat", 37.7692, -122.2327, phone="+1 510-555-0106"),
    place("sf", "SF Painters", 37.7749, -122.4194, phone="+1 415-555-0107"),  # ~9 mi across the bay
    place("sac", "Sacramento Painting", 38.58, -121.49, phone="+1 916-555-0108"),  # too far
]

SITES = {
    "https://bayfarmpainters.com": '<a href="mailto:Oscar@BayFarmPainters.com">Email</a> sentry@sentry.io',
    "https://islandpaint.co": "<p>Call us</p>",
    "https://islandpaint.co/contact": "Write to islandpaint@yahoo.com or info@example.com",
}


class FakeGoogle:
    def __init__(self, status=200, places=None):
        self.status, self.places, self.calls, self.bodies = status, PLACES if places is None else places, 0, []
        self.http = httpx.Client(transport=httpx.MockTransport(self.handle))
        self.web = httpx.Client(transport=httpx.MockTransport(self.site), follow_redirects=True)

    def handle(self, req):
        self.calls += 1
        assert req.headers["x-goog-api-key"] == "g_test" and "places.internationalPhoneNumber" in req.headers[
            "x-goog-fieldmask"]
        self.bodies.append(json.loads(req.content))
        return httpx.Response(self.status, json={"places": self.places} if self.status == 200 else {"error": {}})

    def site(self, req):
        html = SITES.get(str(req.url).rstrip("/"))
        return httpx.Response(200, text=html, headers={"content-type": "text/html"}) if html else httpx.Response(404)


def finder(fake, **over):
    return vf.VendorFinder(AppConfig(google_places_api_key="g_test", **over), http=fake.http, web=fake.web)


def bay_farm(s, alex, scope=("paint",)):
    for v in s.scalars(select(Vendor).where(Vendor.realtor_id == alex.id, Vendor.trade == "painter")):
        v.trade = "handyman"  # Alex has no painter now
    l = co.create_listing(s, alex, address="401 Kitty Hawk Rd", city="Alameda", target_live=TODAY + timedelta(days=30),
                          scope=set(scope), today=TODAY, draft_requests=False, sqft=1800)
    l.latitude, l.longitude, l.zip = *HOME, "94501"
    s.flush()
    return l


def test_picks_three_closest_good_open_businesses_and_finds_emails():
    s, alex = db_with_demo()
    l = bay_farm(s, alex)
    fake = FakeGoogle()
    got = finder(fake).suggest(s, alex.id, l, "painter")
    assert [g.name for g in got] == ["Bay Farm Painters", "Island Painting", "Next Coat"]
    assert fake.bodies[0]["locationBias"]["circle"]["center"] == {"latitude": HOME[0], "longitude": HOME[1]}
    assert got[0].miles == 0.3 and got[0].phone == "+15105550102"
    assert got[0].email == "oscar@bayfarmpainters.com"  # its own domain, junk addresses ignored
    assert got[1].email == "islandpaint@yahoo.com"  # found on the contact page
    assert got[2].email is None  # no website: will be texted
    # asking again doesn't search or add more
    assert len(finder(fake).suggest(s, alex.id, l, "painter")) == 3 and fake.calls == 1


def test_lowers_the_bar_rather_than_suggesting_nothing():
    few = [place("a", "Ok Painting", 37.75, -122.25, rating=4.2, reviews=4), place("b", "Bad", 37.75, -122.25,
                                                                                  rating=3.0, reviews=50)]
    picked = vf.pick([vf.Place.of(p) for p in few], *HOME, set(), set(), set())
    assert [p.name for p, _ in picked] == ["Ok Painting"]


def test_skips_vendors_already_on_file_and_turned_down():
    s, alex = db_with_demo()
    l = bay_farm(s, alex)
    s.add(Vendor(realtor_id=alex.id, name="Island Painting", trade="handyman"))
    s.flush()
    fake = FakeGoogle()
    f = finder(fake)
    got = f.suggest(s, alex.id, l, "painter")
    assert "Island Painting" not in [g.name for g in got]
    vf.skip(s, alex.id, got[0])
    l2 = co.create_listing(s, alex, address="403 Kitty Hawk Rd", city="Alameda",
                           target_live=TODAY + timedelta(days=30), scope={"paint"}, today=TODAY, draft_requests=False)
    l2.latitude, l2.longitude = HOME
    again = f.suggest(s, alex.id, l2, "painter")
    assert got[0].name not in [g.name for g in again]
    assert fake.calls == 1  # same area: cached


def test_unavailable_cases():
    s, alex = db_with_demo()
    l = bay_farm(s, alex)
    with pytest.raises(vf.FinderUnavailable, match="isn't set up"):
        vf.VendorFinder(AppConfig()).suggest(s, alex.id, l, "painter")
    with pytest.raises(vf.FinderUnavailable, match="refused"):
        finder(FakeGoogle(status=403)).suggest(s, alex.id, l, "painter")
    with pytest.raises(vf.FinderUnavailable, match="used up"):
        finder(FakeGoogle(), vendor_searches_per_month=0).suggest(s, alex.id, l, "painter")


def test_keep_adds_vendor_and_greets_the_business():
    s, alex = db_with_demo()
    l = bay_farm(s, alex)
    got = finder(FakeGoogle()).suggest(s, alex.id, l, "painter")
    v = vf.keep(s, alex.id, got[2])  # Next Coat: phone only
    assert (v.trade, v.prefers, v.phone, v.company) == ("painter", "sms", "+15105550106", "Next Coat")
    assert "4.8★ from 20 Google reviews" in v.notes and v.service_areas == ["Alameda"]
    (a,) = co.draft_quote_requests(s, alex, task(s, l, "paint"), TODAY)
    assert a.channel == "sms" and a.to == "+15105550106"
    assert a.body.startswith("Hi there,") and a.body.endswith("Reply STOP to opt out.")
    e = vf.keep(s, alex.id, got[0])
    (b,) = co.draft_quote_requests(s, alex, task(s, l, "paint"), TODAY, vendor_ids=[e.id])
    assert b.channel == "email" and b.to == "oscar@bayfarmpainters.com" and "STOP" not in b.body


def test_listing_page_switch_and_routes(tmp_path):
    app, c, token = make_client(tmp_path)
    fake = FakeGoogle()
    app.state.vendor_finder.http, app.state.vendor_finder.web = fake.http, fake.web
    with app.state.db.session() as s:
        alex = s.scalar(select(co.Realtor).where(co.Realtor.email == "alex@example.com"))
        for v in s.scalars(select(Vendor).where(Vendor.realtor_id == alex.id, Vendor.trade == "painter")):
            v.trade = "handyman"
        s.commit()
    new = {"csrf_token": token, "address": "401 Kitty Hawk Rd", "city": "Alameda", "scope": ["paint"],
           "target_live": (TODAY + timedelta(days=30)).isoformat(), "latitude": str(HOME[0]),
           "longitude": str(HOME[1])}
    # no key: no Find button, nothing searched
    lid = c.post("/listings/new", data=new, follow_redirects=False).headers["location"].split("/")[2].split("?")[0]
    assert "Find 3 nearby" not in c.get(f"/listings/{lid}").text and fake.calls == 0
    # key on, switch off: a Find button, no automatic search
    app.state.cfg.google_places_api_key = "g_test"
    assert "Find 3 nearby" in c.get(f"/listings/{lid}").text
    assert "Find local vendors when I don't have one" in c.get("/rules").text
    r = c.post(f"/listings/{lid}/find-vendors", data={"csrf_token": token, "trade": "painter"})
    assert "Found 3 painters near the home" in r.text and "Bay Farm Painters" in r.text and "will text" in r.text
    with app.state.db.session() as s:
        sug = {x.name: x.id for x in s.scalars(select(VendorSuggestion).where(VendorSuggestion.listing_id == lid))}
    r = c.post(f"/suggestions/{sug['Bay Farm Painters']}/keep", data={"csrf_token": token})
    assert "Added Bay Farm Painters to your vendors. Drafted a quote request by email" in r.text
    r = c.post(f"/suggestions/{sug['Island Painting']}/skip", data={"csrf_token": token})
    assert "be suggested again" in r.text
    with app.state.db.session() as s:
        acts = s.scalars(select(Action).where(Action.listing_id == lid, Action.kind == "quote_request")).all()
        assert [a.to for a in acts if a.to == "oscar@bayfarmpainters.com"]
    # switch on: a new listing gets suggestions as soon as it's created
    c.post("/rules", data={"csrf_token": token, "find_vendors": "1"})
    with app.state.db.session() as s:
        assert co.settings_for(s, alex.id).find_vendors
        for v in s.scalars(select(Vendor).where(Vendor.realtor_id == alex.id, Vendor.trade == "painter")):
            v.trade = "handyman"
        s.commit()
    lid2 = c.post("/listings/new", data={**new, "address": "405 Kitty Hawk Rd"},
                  follow_redirects=False).headers["location"].split("/")[2].split("?")[0]
    page = c.get(f"/listings/{lid2}").text
    assert "Keep &amp; ask for a quote" in page and "Next Coat" in page
    with app.state.db.session() as s:
        other = s.scalar(select(CoordListing).where(CoordListing.id == lid2))
        assert other.realtor_id == alex.id
