"""Cities a vendor works in: parsing, matching a listing, and what the coordinator does when no one covers it."""

import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, db_with_demo, make_client, task  # noqa: E402

from listgents.app import coordinator as co  # noqa: E402
from listgents.app.db import CoordListing, Vendor  # noqa: E402
from listgents.app.vendor_import import import_vendors  # noqa: E402


def test_parse_and_match():
    assert co.parse_areas("Alameda, CA; oakland\n San Leandro, Oakland") == ["Alameda", "Oakland", "San Leandro"]
    assert co.parse_areas("") == []
    v = Vendor(name="P", trade="painter", service_areas=["Alameda", "94606"])
    assert co.serves(v, CoordListing(address="1 A St", city="alameda, ca"))
    assert co.serves(v, CoordListing(address="1 A St", city="Oakland", zip="94606"))
    assert not co.serves(v, CoordListing(address="1 A St", city="Berkeley", zip="94704"))
    assert co.serves(v, CoordListing(address="1 A St"))  # no city on the listing: can't tell, so yes
    assert co.serves(Vendor(name="Q", trade="painter"), CoordListing(address="1 A St", city="Fresno"))  # anywhere


def only_painter(s, alex, areas):
    for v in s.scalars(select(Vendor).where(Vendor.realtor_id == alex.id, Vendor.trade == "painter")):
        v.trade = "handyman"
    p = Vendor(realtor_id=alex.id, name="Pat Lee", company="Lee Painting", trade="painter", email="pat@lee.test",
               preferred=True, service_areas=areas)
    s.add(p)
    s.flush()
    return p


def test_out_of_area_vendor_is_skipped_and_shows_as_a_gap():
    s, alex = db_with_demo()
    p = only_painter(s, alex, ["Alameda"])
    far = co.create_listing(s, alex, address="9 Elm St", city="Berkeley", target_live=TODAY + timedelta(days=30),
                            scope={"paint"}, today=TODAY, draft_requests=False)
    with pytest.raises(co.CoordError, match="None of your painters work in Berkeley"):
        co.draft_quote_requests(s, alex, task(s, far, "paint"), TODAY)
    gaps = co.setup_gaps(s, alex, far)
    (m,) = [m for m in gaps["missing"] if m["trade"] == "painter"]
    assert m["away"] == ["Lee Painting"] and gaps["place"] == "Berkeley"
    # picked by hand on the task page, they're still asked
    (a,) = co.draft_quote_requests(s, alex, task(s, far, "paint"), TODAY, vendor_ids=[p.id])
    assert a.to == "pat@lee.test"
    near = co.create_listing(s, alex, address="1 Park St", city="Alameda", target_live=TODAY + timedelta(days=30),
                             scope={"paint"}, today=TODAY, draft_requests=False)
    (b,) = co.draft_quote_requests(s, alex, task(s, near, "paint"), TODAY)
    assert b.to == "pat@lee.test"
    assert "painter" not in [m["trade"] for m in co.setup_gaps(s, alex, near)["missing"]]


def test_import_reads_cities_column():
    s, alex = db_with_demo()
    csv = 'Name,Trade,Email,Cities\nRay,Roofer,ray@roof.test,"Oakland, Piedmont"\n'
    r = import_vendors(s, alex.id, csv)
    assert r.added
    v = s.scalar(select(Vendor).where(Vendor.email == "ray@roof.test"))
    assert v.service_areas == ["Oakland", "Piedmont"]


def test_vendor_page_add_and_edit_cities(tmp_path):
    app, c, token = make_client(tmp_path)
    page = c.get("/vendors").text
    assert "Cities served" in page and "Works anywhere" in page
    c.post("/vendors", data={"csrf_token": token, "name": "Kim", "trade": "cleaner", "email": "kim@clean.test",
                             "service_areas": "Alameda, CA, San Leandro"})
    with app.state.db.session() as s:
        v = s.scalar(select(Vendor).where(Vendor.email == "kim@clean.test"))
        assert v.service_areas == ["Alameda", "San Leandro"]
        vid = v.id
    r = c.post(f"/vendors/{vid}/areas", data={"csrf_token": token, "service_areas": "Oakland"})
    assert "Cities saved" in r.text and "Works in Oakland" in r.text
    c.post(f"/vendors/{vid}/areas", data={"csrf_token": token, "service_areas": ""})
    with app.state.db.session() as s:
        assert s.get(Vendor, vid).service_areas is None
