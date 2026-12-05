"""Marking a listing complete and deleting one, including what deleting does to billing."""

import json
import re
import sys
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import func, select

sys.path.insert(0, str(Path(__file__).parent))
from test_billing import FakeStripe, new_listing, setup as billing_setup, tok  # noqa: E402
from test_listings import TODAY, db_with_demo, make_client, task  # noqa: E402

from listgents.app import billing as bl  # noqa: E402
from listgents.app import coordinator as co  # noqa: E402
from listgents.app.db import Action, CoordListing, CoordTask, ListingCredit, Quote  # noqa: E402


def lid_of(r):
    return r.headers["location"].split("/")[2].split("?")[0]


def test_complete_moves_to_closed_and_drops_drafts(tmp_path):
    app, c, token = make_client(tmp_path)
    r = c.post("/listings/new", data={"csrf_token": token, "address": "9 Done St", "city": "Alameda",
                                      "scope": ["paint"], "target_live": (TODAY + timedelta(days=30)).isoformat()},
               follow_redirects=False)
    lid = lid_of(r)
    with app.state.db.session() as s:
        pending = s.scalar(select(func.count()).select_from(Action).where(Action.listing_id == lid,
                                                                          Action.status == "pending"))
    assert "Mark complete" in c.get(f"/listings/{lid}").text
    r = c.post(f"/listings/{lid}/complete", data={"csrf_token": token})
    assert "Marked complete" in r.text and "This listing is complete" in r.text
    with app.state.db.session() as s:
        assert s.get(CoordListing, lid).stage == "closed"
        assert not s.scalar(select(func.count()).select_from(Action).where(Action.listing_id == lid,
                                                                           Action.status == "pending"))
    page = c.get("/listings").text
    closed = page[page.index('data-col="closed" aria-label'):]
    assert "9 Done St" in closed
    assert pending is not None


def test_delete_removes_everything(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = s.scalar(select(co.Realtor).where(co.Realtor.email == "alex@example.com"))
        l = co.create_listing(s, alex, address="7 Gone St", city="Alameda", target_live=TODAY + timedelta(days=30),
                              scope={"paint"}, today=TODAY)
        t = task(s, l, "paint")
        q = s.scalar(select(Quote).where(Quote.task_id == t.id))
        s.commit()
        lid, tid = l.id, t.id
    r = c.post(f"/listings/{lid}/delete", data={"csrf_token": token})
    assert "Deleted 7 Gone St." in r.text
    with app.state.db.session() as s:
        assert s.get(CoordListing, lid) is None and s.get(CoordTask, tid) is None
        assert not s.scalar(select(func.count()).select_from(Action).where(Action.listing_id == lid))
    assert c.get(f"/listings/{lid}", follow_redirects=False).status_code == 404


def test_deleting_an_unused_listing_gives_it_back_but_a_used_one_counts(tmp_path):
    app, c, fake, rid = billing_setup(tmp_path)
    lid = lid_of(new_listing(c, "1 Typo St"))  # the free one
    c.post(f"/listings/{lid}/delete", data={"csrf_token": tok(c, "/account")})
    assert c.get("/listings/new", follow_redirects=False).status_code == 200  # free listing is back
    lid = lid_of(new_listing(c, "1 Real St"))
    with app.state.db.session() as s:  # something went out for it
        s.add(Action(realtor_id=rid, listing_id=lid, kind="quote_request", body="Hi", status="sent"))
        s.commit()
    r = c.post(f"/listings/{lid}/delete", data={"csrf_token": tok(c, "/account")})
    assert "doesn" not in r.text
    assert c.get("/listings/new", follow_redirects=False).headers["location"] == "/billing/new-listing"
    # a paid credit used on a listing that's deleted before anything went out comes back
    fake.paid("cs_x", rid, pi="pi_x")
    c.get("/billing/done?session_id=cs_x")
    lid = lid_of(new_listing(c, "2 Paid St"))
    with app.state.db.session() as s:
        assert len(bl.open_credits(s, rid)) == 0
    c.post(f"/listings/{lid}/delete", data={"csrf_token": tok(c, "/account")})
    with app.state.db.session() as s:
        assert len(bl.open_credits(s, rid)) == 1
    # ...but not once something went out
    lid = lid_of(new_listing(c, "3 Paid St"))
    with app.state.db.session() as s:
        s.add(Action(realtor_id=rid, listing_id=lid, kind="quote_request", body="Hi", status="sent"))
        s.commit()
    c.post(f"/listings/{lid}/delete", data={"csrf_token": tok(c, "/account")})
    with app.state.db.session() as s:
        cr = s.scalar(select(ListingCredit).where(ListingCredit.realtor_id == rid))
        assert cr.status == "spent" and cr.listing_id is None and len(bl.open_credits(s, rid)) == 0
    assert "used" in c.get("/account/billing").text


def test_cannot_touch_someone_elses_listing(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        sam = s.scalar(select(co.Realtor).where(co.Realtor.email == "sam@example.com"))
        l = co.create_listing(s, sam, address="5 Sam St", city="Oakland", target_live=TODAY + timedelta(days=30),
                              scope={"paint"}, today=TODAY, draft_requests=False)
        s.commit()
        lid = l.id
    assert c.post(f"/listings/{lid}/delete", data={"csrf_token": token}).status_code == 404
    assert c.post(f"/listings/{lid}/complete", data={"csrf_token": token}).status_code == 404
