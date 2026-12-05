"""The Listings board: Draft, In progress and Closed, moving cards, saving drafts, and closing on its own."""

import re
import sys
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, make_client  # noqa: E402

from listgents.app import billing as bl  # noqa: E402
from listgents.app import coordinator as co  # noqa: E402
from listgents.app.db import Action, CoordListing, CoordTask, Event, Job  # noqa: E402


def column(page, key):
    start = page.index(f'data-col="{key}" aria-label')
    nxt = page.find('<section class="bcol"', start)
    return page[start:nxt if nxt != -1 else None]


def form(token, address, **extra):
    return {"csrf_token": token, "address": address, "city": "Alameda", "scope": ["paint"],
            "target_live": (TODAY + timedelta(days=30)).isoformat(), **extra}


def alex_of(s):
    return s.scalar(select(co.Realtor).where(co.Realtor.email == "alex@example.com"))


def test_columns_and_moves(tmp_path):
    app, c, token = make_client(tmp_path)
    page = c.get("/listings").text
    assert ">Draft<" in page and ">In progress<" in page and ">Closed<" in page and ">Live<" not in page
    r = c.post("/listings/new", data=form(token, "12 Board St"), follow_redirects=False)
    lid = r.headers["location"].split("/")[2].split("?")[0]
    page = c.get("/listings").text
    assert "12 Board St" in column(page, "progress") and "12 Board St" not in column(page, "draft")
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": token, "to": "closed"}).json()["stage"] == "closed"
    with app.state.db.session() as s:
        assert not s.scalar(select(func.count()).select_from(Action).where(Action.listing_id == lid,
                                                                           Action.status == "pending"))
    assert "12 Board St" in column(c.get("/listings").text, "closed")
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": token, "to": "progress"}).json()["stage"] == "prep"
    r = c.post(f"/listings/{lid}/move", data={"csrf_token": token, "to": "draft"}).json()
    assert r["ok"] is False and "can't go back to Draft" in r["message"]
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": token, "to": "nowhere"}).status_code == 400
    assert c.post(f"/listings/{lid}/move", data={"csrf_token": "bad", "to": "progress"}).status_code in (400, 403)


def test_in_escrow_stays_in_progress_and_closed_is_capped(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = alex_of(s)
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
    assert "1 Escrow Ct" in column(page, "progress")
    assert c.post(f"/listings/{eid}/move", data={"csrf_token": token, "to": "progress"}).json()["stage"] == "in_escrow"
    closed = column(page, "closed")
    assert len(re.findall(r'class="card lcard item bcard"', closed)) == 8 and "Show all" in closed
    assert len(re.findall(r'class="card lcard item bcard"', column(c.get("/listings?view=all").text, "closed"))) >= 10


def test_save_a_draft_then_build_its_plan(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        made = bl.listings_made(s, alex_of(s).id)
        actions = s.scalar(select(func.count()).select_from(Action))
    r = c.post("/listings/new", data=form(token, "40 Draft Ln", save="draft", seller_name="Pat Lee",
                                          context="Back fence leans.", note_paint="Two bedrooms upstairs"),
               follow_redirects=False)
    assert r.headers["location"].startswith("/listings?done=Saved")
    with app.state.db.session() as s:
        d = s.scalar(select(CoordListing).where(CoordListing.address == "40 Draft Ln"))
        did = d.id
        assert d.stage == "draft" and d.draft_plan == {"scope": ["paint"], "notes": {"paint": "Two bedrooms upstairs"}}
        assert d.context == "Back fence leans." and d.context_read_at is None
        assert not s.scalar(select(func.count()).select_from(CoordTask).where(CoordTask.listing_id == did))
        assert s.scalar(select(func.count()).select_from(Action)) == actions  # nothing drafted, nothing sent
        assert bl.listings_made(s, alex_of(s).id) == made  # free
    page = c.get("/listings").text
    assert "40 Draft Ln" in column(page, "draft") and "Build the plan" in column(page, "draft")
    assert c.get(f"/listings/{did}", follow_redirects=False).headers["location"] == f"/listings/new?draft={did}"
    page = c.get(f"/listings/new?draft={did}").text
    assert "Draft listing" in page and '"seller_name": "Pat Lee"' in page and "Two bedrooms upstairs" in page
    assert "Delete draft" in page
    # dragging a draft opens its form; it can't jump to Closed
    assert c.post(f"/listings/{did}/move", data={"csrf_token": token, "to": "progress"}).json()["go"] \
        == f"/listings/new?draft={did}"
    # update the draft, then build
    c.post("/listings/new", data=form(token, "40 Draft Lane", save="draft", draft_id=did, scope=["paint", "staging"]))
    r = c.post("/listings/new", data=form(token, "40 Draft Lane", save="build", draft_id=did,
                                          scope=["paint", "staging"], context="Back fence leans."),
               follow_redirects=False)
    assert r.headers["location"].startswith(f"/listings/{did}?created=1")
    with app.state.db.session() as s:
        d = s.get(CoordListing, did)
        assert d.stage == "signed" and d.draft_plan is None and d.address == "40 Draft Lane"
        keys = {t.key for t in s.scalars(select(CoordTask).where(CoordTask.listing_id == did))}
        assert {"paint", "staging"} <= keys
        assert s.scalar(select(func.count()).select_from(Action).where(Action.listing_id == did)) > 0
        assert bl.listings_made(s, alex_of(s).id) == made + 1
    assert "40 Draft Lane" in column(c.get("/listings").text, "progress")
    # once built, the old draft form sends you to the listing
    assert c.get(f"/listings/new?draft={did}", follow_redirects=False).headers["location"] == f"/listings/{did}"


def test_delete_a_draft(tmp_path):
    app, c, token = make_client(tmp_path)
    c.post("/listings/new", data=form(token, "9 Maybe St", save="draft"))
    with app.state.db.session() as s:
        did = s.scalar(select(CoordListing).where(CoordListing.address == "9 Maybe St")).id
    r = c.post(f"/listings/{did}/draft/delete", data={"csrf_token": token})
    assert "Deleted the draft for 9 Maybe St." in r.text
    with app.state.db.session() as s:
        assert s.get(CoordListing, did) is None


def test_closes_on_its_own_when_every_task_is_done(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = alex_of(s)
        l = co.create_listing(s, alex, address="77 Finish Rd", city="Alameda", target_live=TODAY + timedelta(days=30),
                              scope={"paint", "staging"}, today=TODAY, draft_requests=False)
        s.commit()
        tasks = s.scalars(select(CoordTask).where(CoordTask.listing_id == l.id).order_by(CoordTask.sort)).all()
        for t in tasks[:-1]:
            co.complete_task(s, alex, t, TODAY)
            assert l.stage != "closed"
        co.complete_task(s, alex, tasks[-1], TODAY)
        assert l.stage == "closed"
        s.commit()
        ev = s.scalars(select(Event).where(Event.kind == "listing_completed")).all()
        assert ev[-1].detail["auto"] is True
        assert s.scalar(select(func.count()).select_from(Job).where(Job.kind == "review_listing",
                                                                    Job.ref_id == l.id)) == 1
    assert "77 Finish Rd" in column(c.get("/listings").text, "closed")


def test_skipping_the_last_open_item_closes_it(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = alex_of(s)
        l = co.create_listing(s, alex, address="5 Skip Way", city="Alameda", target_live=TODAY + timedelta(days=30),
                              scope={"paint", "staging"}, today=TODAY, draft_requests=False)
        s.flush()
        for t in s.scalars(select(CoordTask).where(CoordTask.listing_id == l.id, CoordTask.key != "staging")):
            co.complete_task(s, alex, t, TODAY)
        assert l.stage != "closed"
        co.set_checklist(s, alex, l, {"paint"}, today=TODAY)  # staging comes off: nothing left
        assert l.stage == "closed"


def test_sweep_closes_listings_that_were_already_finished(tmp_path):
    from listgents.app.worker import run_sweep

    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        l = co.create_listing(s, alex_of(s), address="1 Old Done St", city="Alameda", target_live=TODAY,
                              scope={"paint"}, today=TODAY, draft_requests=False)
        for t in s.scalars(select(CoordTask).where(CoordTask.listing_id == l.id)):
            t.status = "done"  # finished before auto-close existed
        s.commit()
        lid = l.id
    run_sweep(app.state.db, app.state.svc)
    with app.state.db.session() as s:
        assert s.get(CoordListing, lid).stage == "closed"
