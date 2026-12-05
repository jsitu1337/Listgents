"""The Listings board: Draft, Live and Closed columns, and moving a card between them."""

import re
import sys
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, make_client  # noqa: E402

from listgents.app import coordinator as co  # noqa: E402
from listgents.app.db import Action, CoordListing  # noqa: E402


def column(page, key):
    start = page.index(f'data-col="{key}" aria-label')
    nxt = page.find('<section class="bcol"', start)
    return page[start:nxt if nxt != -1 else None]


def test_columns_and_moves(tmp_path):
    app, c, token = make_client(tmp_path)
    r = c.post("/listings/new", data={"csrf_token": token, "address": "12 Board St", "city": "Alameda",
                                      "scope": ["paint"], "target_live": (TODAY + timedelta(days=30)).isoformat()},
               follow_redirects=False)
    lid = r.headers["location"].split("/")[2].split("?")[0]
    page = c.get("/listings").text
    assert "12 Board St" in column(page, "draft") and "12 Board St" not in column(page, "live")
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": token, "to": "live"}).json()["stage"] == "live"
    assert "12 Board St" in column(c.get("/listings").text, "live")
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": token, "to": "closed"}).json()["stage"] == "closed"
    with app.state.db.session() as s:
        assert not s.scalar(select(func.count()).select_from(Action).where(Action.listing_id == lid,
                                                                           Action.status == "pending"))
    assert "12 Board St" in column(c.get("/listings").text, "closed")
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": token, "to": "draft"}).json()["stage"] == "prep"
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": token, "to": "nowhere"}).status_code == 400
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": "bad", "to": "live"}).status_code in (400, 403)


def test_in_escrow_stays_in_live_and_closed_is_capped(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = s.scalar(select(co.Realtor).where(co.Realtor.email == "alex@example.com"))
        e = co.create_listing(s, alex, address="1 Escrow Ct", city="Alameda", target_live=TODAY,
                              scope={"paint"}, today=TODAY, draft_requests=False)
        e.stage = "in_escrow"
        for n in range(10):
            x = co.create_listing(s, alex, address=f"{n} Old Rd", city="Alameda", target_live=TODAY,
                                  scope={"paint"}, today=TODAY, draft_requests=False)
            x.stage = "closed"
        s.commit()
        eid = e.id
    page = c.get("/listings").text
    assert "1 Escrow Ct" in column(page, "live")
    assert c.post(f"/listings/{eid}/move", data={"csrf_token": token, "to": "live"}).json()["stage"] == "in_escrow"
    closed = column(page, "closed")
    assert len(re.findall(r'class="card lcard item bcard"', closed)) == 8 and "Show all" in closed
    assert len(re.findall(r'class="card lcard item bcard"', column(c.get("/listings?view=all").text, "closed"))) >= 10
