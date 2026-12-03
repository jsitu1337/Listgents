"""Listing coordinator: schedule math, quote → booking flow, approvals, and the realtor pages."""

import re
from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from real_agent.app import coordinator as co
from real_agent.app.config import AppConfig
from real_agent.app.db import Action, CoordListing, CoordTask, Database, MessageOut, Quote, Realtor
from real_agent.app.seed import seed_demo
from real_agent.app.web import create_app

TODAY = date.today()


def db_with_demo():
    database = Database("sqlite://")
    database.create_all()
    s = database.session()
    alex = seed_demo(s)
    return s, alex


def listing(s, address):
    return s.scalar(select(CoordListing).where(CoordListing.address == address))


def task(s, lst, key):
    return s.scalar(select(CoordTask).where(CoordTask.listing_id == lst.id, CoordTask.key == key))


def test_schedule_follows_dependencies():
    s, alex = db_with_demo()
    l = co.create_listing(s, alex, address="1 Test St", target_live=TODAY + timedelta(days=30),
                          prep_start=TODAY, scope={"repairs", "paint"}, today=TODAY, draft_requests=False)
    sc = co.compute(s, l, TODAY)
    by = sc.by_key
    assert by["paint"].start == by["repairs"].end + timedelta(days=1)
    assert by["clean"].start > max(by["declutter"].end, by["paint"].end)
    assert by["live"].start > by["copy"].end
    assert sc.reserve_days == (l.target_live - sc.projected_live).days
    assert "staging" not in by  # not in scope


def test_demo_has_each_health_state():
    s, _ = db_with_demo()
    assert co.compute(s, listing(s, "88 Harbor Rd"), TODAY).health == "late"
    assert co.compute(s, listing(s, "1418 Pacific Ave"), TODAY).health == "tight"
    assert co.compute(s, listing(s, "915 Lincoln Ave"), TODAY).health == "on_track"


def test_new_listing_drafts_one_request_per_vendor_and_sends_nothing():
    s, alex = db_with_demo()
    l = co.create_listing(s, alex, address="2 Test St", target_live=TODAY + timedelta(days=30),
                          scope={"paint"}, today=TODAY)
    acts = s.scalars(select(Action).where(Action.listing_id == l.id)).all()
    paint = [a for a in acts if a.task_id == task(s, l, "paint").id]
    assert len(paint) == 3 and len({a.vendor_id for a in paint}) == 3
    assert all(a.status == "pending" for a in acts)
    assert s.scalars(select(MessageOut).where(MessageOut.purpose.like("coord_%"))).all() == []


def test_accepting_a_late_quote_shifts_go_live_and_drafts_notices():
    s, alex = db_with_demo()
    pac = listing(s, "1418 Pacific Ave")
    before = co.compute(s, pac, TODAY).projected_live
    paint = task(s, pac, "paint")
    late = max((q for q in s.scalars(select(Quote).where(Quote.task_id == paint.id, Quote.status == "received"))),
               key=lambda q: q.earliest)
    acts = co.accept_quote(s, alex, late, TODAY)
    kinds = [a.kind for a in acts]
    assert kinds.count("booking") == 1 and "decline" in kinds and "seller_update" in kinds
    after = co.compute(s, pac, TODAY).projected_live
    assert after > before
    assert paint.status == "booked" and paint.start == late.earliest


def test_moving_booked_work_cascades_to_later_bookings():
    s, alex = db_with_demo()
    har = listing(s, "88 Harbor Rd")
    paint = task(s, har, "paint")
    clean = task(s, har, "clean")
    clean.status, clean.pinned, clean.start, clean.vendor_id = "booked", True, paint.start + timedelta(days=4), paint.vendor_id
    s.flush()
    acts = co.move_task(s, alex, paint, paint.start + timedelta(days=3), TODAY)
    assert clean.start == paint.start + timedelta(days=paint.duration_days)
    assert any(a.kind == "reschedule" and a.task_id == clean.id for a in acts)


def make_client(tmp_path):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/t.db")
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    c = TestClient(app)
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).id
    c.post("/login/dev", data={"realtor_id": rid})
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/vendors").text).group(1)
    return app, c, token


def test_pages_render_and_home_is_listings(tmp_path):
    app, c, _ = make_client(tmp_path)
    assert c.get("/", follow_redirects=False).headers["location"] == "/listings"
    page = c.get("/listings").text
    assert "88 Harbor Rd" in page and "days late" in page
    with app.state.db.session() as s:
        pac = listing(s, "1418 Pacific Ave")
        paint = task(s, pac, "paint")
    assert "Promised" in c.get(f"/listings/{pac.id}").text
    assert "Book Ortega" in c.get(f"/listings/{pac.id}/t/{paint.id}").text
    assert c.get("/actions").status_code == 200 and c.get("/listings/new").status_code == 200


def test_approve_sends_edited_text_and_marks_request(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        a = s.scalar(select(Action).where(Action.kind == "quote_request", Action.status == "pending"))
        aid, qid = a.id, a.quote_id
    r = c.post(f"/actions/{aid}/approve", data={"csrf_token": token, "body": "Edited by Alex", "subject": "Hi",
                                                "next": "/actions"}, follow_redirects=False)
    assert "done=Sent" in r.headers["location"]
    with app.state.db.session() as s:
        a = s.get(Action, aid)
        msg = s.get(MessageOut, a.message_id)
        assert a.status == "sent" and msg.body == "Edited by Alex" and msg.edited
        assert s.get(Quote, qid).status == "requested"
    r = c.post(f"/actions/{aid}/approve", data={"csrf_token": token, "body": "again"}, follow_redirects=False)
    assert "error=" in r.headers["location"]


def test_other_realtor_cannot_touch_actions(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        aid = s.scalar(select(Action).where(Action.status == "pending")).id
        sam = s.scalar(select(Realtor).where(Realtor.email == "sam@example.com")).id
    c.post("/logout")
    c.post("/login/dev", data={"realtor_id": sam})
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/vendors").text).group(1)
    assert c.post(f"/actions/{aid}/approve", data={"csrf_token": token, "body": "x"}).status_code == 404


def test_create_listing_form(tmp_path):
    app, c, token = make_client(tmp_path)
    r = c.post("/listings/new", data={"csrf_token": token, "address": "77 Form Rd", "seller_name": "Pat Kim",
                                      "target_live": (TODAY + timedelta(days=25)).isoformat(),
                                      "scope": ["staging"], "list_price": "$950,000"}, follow_redirects=False)
    assert "/listings/" in r.headers["location"]
    with app.state.db.session() as s:
        l = listing(s, "77 Form Rd")
        assert l.list_price == 950_000 and task(s, l, "staging") is not None and task(s, l, "paint") is None
