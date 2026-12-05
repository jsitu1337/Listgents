"""Home details by address (RentCast): lookup, cache, monthly cap, and use in vendor requests."""

import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, db_with_demo, make_client, task  # noqa: E402

from listgents.app import coordinator as co  # noqa: E402
from listgents.app.config import AppConfig  # noqa: E402
from listgents.app.db import Action, CoordListing  # noqa: E402
from listgents.app.property_data import LookupUnavailable, PropertyLookup, summary  # noqa: E402

RECORD = {"id": "1418-Pacific-Ave,-Alameda,-CA-94501", "formattedAddress": "1418 Pacific Ave, Alameda, CA 94501",
          "addressLine1": "1418 Pacific Ave", "city": "Alameda", "state": "CA", "zipCode": "94501",
          "county": "Alameda", "latitude": 37.7712, "longitude": -122.2601, "propertyType": "Single Family",
          "bedrooms": 3, "bathrooms": 2, "squareFootage": 1720, "lotSize": 5000, "yearBuilt": 1948,
          "features": {"floorCount": 1, "garage": True, "garageSpaces": 1, "pool": False, "roofType": "Composition"}}


class FakeRentCast:
    def __init__(self, status=200, body=None):
        self.status, self.body, self.calls = status, [RECORD] if body is None else body, 0
        self.http = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, req):
        self.calls += 1
        assert req.headers["x-api-key"] == "rc_test" and req.url.params["address"].endswith(", CA")
        return httpx.Response(self.status, json=self.body if self.status == 200 else {"message": "x"})


def svc(fake, **over):
    return PropertyLookup(AppConfig(rentcast_api_key="rc_test", **over), http=fake.http)


def test_lookup_maps_record_and_caches():
    s, alex = db_with_demo()
    fake = FakeRentCast()
    f = svc(fake).lookup(s, alex.id, "1418 Pacific Ave", "Alameda")
    assert (f.beds, f.baths, f.sqft, f.lot_sqft, f.year_built, f.property_type, f.zip) == (3, "2", 1720, 5000, 1948,
                                                                                           "Single Family", "94501")
    assert f.features == {"floorCount": 1, "garage": True, "garageSpaces": 1, "roofType": "Composition"}
    assert summary(f) == "3 bed / 2 bath single-family home, 1,720 sq ft on a 5,000 sq ft lot, built 1948"
    again = svc(fake).lookup(s, alex.id, "1418  Pacific Ave", "alameda")
    assert again.sqft == 1720 and fake.calls == 1  # cached, not paid for twice


def test_no_match_bad_key_and_monthly_cap():
    s, alex = db_with_demo()
    assert svc(FakeRentCast(status=404)).lookup(s, alex.id, "1 Nowhere St", "Alameda") is None
    with pytest.raises(LookupUnavailable, match="refused"):
        svc(FakeRentCast(status=401)).lookup(s, alex.id, "2 Elm St", "Alameda")
    capped = svc(FakeRentCast(), property_lookups_per_month=1)
    with pytest.raises(LookupUnavailable, match="used up"):
        capped.lookup(s, alex.id, "3 Oak St", "Alameda")  # the 404 above already used this month's one
    with pytest.raises(LookupUnavailable, match="isn't set up"):
        PropertyLookup(AppConfig()).lookup(s, alex.id, "4 Pine St", "Alameda")


def test_quote_requests_describe_the_home():
    s, alex = db_with_demo()
    l = co.create_listing(s, alex, address="1418 Pacific Ave", city="Alameda", target_live=TODAY + timedelta(days=30),
                          scope={"paint"}, today=TODAY, draft_requests=False, beds=3, baths="2", sqft=1720,
                          lot_sqft=5000, year_built=1948, property_type="Single Family")
    l.home_features = {"floorCount": 2}
    (a, *_) = co.draft_quote_requests(s, alex, task(s, l, "paint"), TODAY)
    assert "About the home: 1,720 sq ft, 2 stories." in a.body  # a painter gets size, not the year built
    assert "1948" not in a.body and "lot" not in a.body
    bare = co.create_listing(s, alex, address="9 Bare St", target_live=TODAY + timedelta(days=30),
                             scope={"paint"}, today=TODAY, draft_requests=False)
    (b, *_) = co.draft_quote_requests(s, alex, task(s, bare, "paint"), TODAY)
    assert "About the home" not in b.body


def test_lookup_route_and_form_save(tmp_path):
    app, c, token = make_client(tmp_path)
    # off without a key
    assert "Look up home details" not in c.get("/listings/new").text
    assert c.get("/listings/lookup?address=1418+Pacific+Ave&city=Alameda").json()["ok"] is False
    # on with a key
    fake = FakeRentCast()
    app.state.cfg.rentcast_api_key = "rc_test"
    lookup_svc = app.state.property_lookup
    lookup_svc.http = fake.http
    assert "Look up home details" in c.get("/listings/new").text
    d = c.get("/listings/lookup?address=1418+Pacific+Ave&city=Alameda").json()
    assert d["ok"] and d["facts"]["sqft"] == 1720 and "built 1948" in d["summary"]
    r = c.post("/listings/new", data={"csrf_token": token, "address": "1418 Pacific Ave", "city": "Alameda",
                                      "target_live": (TODAY + timedelta(days=30)).isoformat(), "scope": ["paint"],
                                      "beds": "3", "baths": "2", "sqft": "1,720", "lot_sqft": "5000",
                                      "year_built": "1948", "property_type": "Single Family", "zip": "94501",
                                      "latitude": "37.7712", "longitude": "-122.2601",
                                      "home_features": '{"floorCount": 1}', "facts_source": "rentcast"},
               follow_redirects=False)
    lid = r.headers["location"].split("/listings/")[1].split("?")[0]
    with app.state.db.session() as s:
        l = s.get(CoordListing, lid)
        assert (l.sqft, l.year_built, l.zip, l.facts_source, l.home_features) == (1720, 1948, "94501", "rentcast",
                                                                                  {"floorCount": 1})
        acts = s.scalars(select(Action).where(Action.listing_id == lid, Action.kind == "quote_request")).all()
        by_trade = {}
        for a in acts:
            by_trade.setdefault(s.get(co.Vendor, a.vendor_id).trade, a.body)
        assert "About the home: 1,720 sq ft, single story." in by_trade["painter"]
        assert "About the home: 3 bed / 2 bath, 1,720 sq ft." in by_trade["cleaner"]
        assert "About the home" not in by_trade["sign_installer"]
    assert "Built 1948" in c.get(f"/listings/{lid}").text


def test_details_follow_the_trade():
    from types import SimpleNamespace as NS

    from listgents.app.property_data import details_for_trade
    l = NS(beds=3, baths="2", sqft=1720, lot_sqft=5000, year_built=1948, property_type="Single Family",
           home_features={"floorCount": 2, "roofType": "Composition"})
    assert details_for_trade(l, "painter") == "1,720 sq ft, 2 stories"
    assert details_for_trade(l, "landscaper") == "5,000 sq ft lot"
    assert details_for_trade(l, "roofer") == "2 stories, composition roof, 1,720 sq ft, built 1948"
    assert details_for_trade(l, "sign_installer") == ""
    assert details_for_trade(NS(beds=None, baths=None, sqft=None, lot_sqft=None, year_built=None,
                                property_type=None, home_features=None), "cleaner") == ""
