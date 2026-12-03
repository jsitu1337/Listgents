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


# --- approval rules, checklist, costs ----------------------------------------------------

class _Svc:
    def __init__(self):
        from real_agent.app.senders import Outbox
        cfg = AppConfig(database_url="sqlite://")
        self.outbox = Outbox(cfg)


def _fresh_listing(s, alex, scope, target_days=40):
    return co.create_listing(s, alex, address="5 Rule St", target_live=TODAY + timedelta(days=target_days),
                             prep_start=TODAY, scope=scope, today=TODAY, draft_requests=False)


def _send_requests(s, alex, task, svc):
    for a in co.draft_quote_requests(s, alex, task, TODAY):
        co.approve_action(s, svc, alex, a)
    return s.scalars(select(Quote).where(Quote.task_id == task.id, Quote.status == "requested")).all()


def test_auto_book_under_cap_books_and_sends_confirmation_and_declines():
    s, alex = db_with_demo()
    svc = _Svc()
    l = _fresh_listing(s, alex, {"landscaping"})
    t = task(s, l, "landscaping")
    st = co.settings_for(s, alex.id)
    st.auto_book, st.auto_book_max, st.on_time_only = True, 800, True
    (q,) = _send_requests(s, alex, t, svc)  # Greenline is the only landscaper
    r = co.receive_quote(s, svc, alex, q, 650, TODAY + timedelta(days=1), today=TODAY)
    assert r.booked and t.status == "booked" and t.cost == 650
    booking = [a for a in r.actions if a.kind == "booking"][0]
    assert booking.status == "sent" and booking.auto


def test_auto_book_leaves_over_cap_late_and_non_preferred_for_the_realtor():
    s, alex = db_with_demo()
    svc = _Svc()
    l = _fresh_listing(s, alex, {"paint"}, target_days=12)
    t = task(s, l, "paint")
    st = co.settings_for(s, alex.id)
    st.auto_book, st.auto_book_max, st.on_time_only = True, 3000, True
    qs = {s.get(co.Vendor, q.vendor_id).company: q for q in _send_requests(s, alex, t, svc)}
    over = co.receive_quote(s, svc, alex, qs["Ortega Painting"], 3400, TODAY + timedelta(days=6), today=TODAY)
    assert not over.booked and "over your $3,000" in over.reason
    late = co.receive_quote(s, svc, alex, qs["Brightwall Painters"], 2500, TODAY + timedelta(days=20), today=TODAY)
    assert not late.booked and "past the" in late.reason
    st.preferred_only = True
    np = co.receive_quote(s, svc, alex, qs["Patel Pro Paint"], 2000, TODAY + timedelta(days=6), today=TODAY)
    assert not np.booked and "preferred" in np.reason
    assert t.status == "quoted"


def test_listing_cap_overrides_rule():
    s, alex = db_with_demo()
    l = _fresh_listing(s, alex, set())
    st = co.settings_for(s, alex.id)
    st.auto_book, st.auto_book_max = True, 500
    assert co.cap_for(st, l) == 500
    l.auto_cap = 1500
    assert co.cap_for(st, l) == 1500
    l.auto_cap = 0
    assert co.cap_for(st, l) is None


def test_auto_send_requests_rule():
    s, alex = db_with_demo()
    svc = _Svc()
    co.settings_for(s, alex.id).auto_send_requests = True
    l = co.create_listing(s, alex, address="6 Rule St", target_live=TODAY + timedelta(days=30),
                          scope={"windows"}, today=TODAY, svc=svc)
    acts = s.scalars(select(Action).where(Action.listing_id == l.id, Action.kind == "quote_request")).all()
    assert acts and all(a.status == "sent" and a.auto for a in acts)


def test_checklist_add_and_remove_items():
    s, alex = db_with_demo()
    svc = _Svc()
    l = _fresh_listing(s, alex, {"paint"})
    t = task(s, l, "paint")
    _send_requests(s, alex, t, svc)
    change = co.set_checklist(s, alex, l, {"floors", "sewer"}, {"floors": "Hallway hardwood"}, TODAY)
    assert set(change.added) == {"flooring repair or replacement", "sewer lateral inspection"}
    assert change.removed == ["interior paint"] and t.status == "skipped"
    declines = s.scalars(select(Action).where(Action.task_id == t.id, Action.kind == "decline")).all()
    assert len(declines) == 3  # everyone who was asked hears it's off
    floors = task(s, l, "floors")
    req = s.scalars(select(Action).where(Action.task_id == floors.id)).first()
    assert "Hallway hardwood" in req.body
    keys = {v.task.key for v in co.compute(s, l, TODAY).tasks}
    assert "paint" not in keys and "floors" in keys
    co.set_checklist(s, alex, l, {"paint", "floors", "sewer"}, today=TODAY)
    assert t.status == "todo"


def test_checklist_keeps_booked_items():
    s, alex = db_with_demo()
    pac = listing(s, "1418 Pacific Ave")
    change = co.set_checklist(s, alex, pac, set(), today=TODAY)
    assert "handyman punch list" in change.locked and task(s, pac, "repairs").status == "booked"


def test_cost_summary_for_finished_listing():
    s, alex = db_with_demo()
    cen = listing(s, "2207 Central Ave")
    cs = co.cost_summary(s, cen)
    assert cs.complete and cs.unpriced == 0
    assert cs.committed == 250 + 1040 + 450 + 560 + 3900 + 650 + 135
    a = co.draft_cost_summary(s, alex, cen)
    assert "final rundown" in a.body and "$6,985" in a.body


def test_cost_summary_mid_prep():
    s, _ = db_with_demo()
    cs = co.cost_summary(s, listing(s, "1418 Pacific Ave"))
    assert cs.committed == 575 + 275 + 1150 + 780
    assert (cs.open_low, cs.open_high) == (2850 + 4200, 3400 + 4200)
    assert not cs.complete and cs.unpriced >= 2


def test_rules_checklist_and_costs_pages(tmp_path):
    app, c, token = make_client(tmp_path)
    r = c.post("/rules", data={"csrf_token": token, "auto_book": "1", "auto_book_max": "$1,200",
                               "on_time_only": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert "$1,200" in c.get("/rules").text
    with app.state.db.session() as s:
        cen, pac = listing(s, "2207 Central Ave"), listing(s, "1418 Pacific Ave")
    assert "Prep cost summary" in c.get(f"/listings/{cen.id}").text
    assert "Costs so far" in c.get(f"/listings/{pac.id}").text
    assert "$6,985" in c.get(f"/listings/{cen.id}/costs").text
    csv_text = c.get(f"/listings/{cen.id}/costs.csv").text
    assert "Staging install" in csv_text and "6985" in csv_text
    assert "Sewer lateral inspection" in c.get(f"/listings/{pac.id}/checklist").text
    r = c.post(f"/listings/{pac.id}/checklist", data={"csrf_token": token, "scope": ["repairs", "windows"],
                                                      "note_windows": "Skylights too"}, follow_redirects=False)
    assert "Added" in r.headers["location"]
    r = c.post(f"/listings/{cen.id}/costs/draft", data={"csrf_token": token}, follow_redirects=False)
    assert "drafted" in r.headers["location"]
    r = c.post(f"/listings/{pac.id}/cap", data={"csrf_token": token, "mode": "custom", "cap": "300"},
               follow_redirects=False)
    with app.state.db.session() as s:
        assert listing(s, "1418 Pacific Ave").auto_cap == 300


def test_new_listing_form_with_notes(tmp_path):
    app, c, token = make_client(tmp_path)
    c.post("/listings/new", data={"csrf_token": token, "address": "9 Notes Ln", "seller_name": "Kai",
                                  "target_live": (TODAY + timedelta(days=30)).isoformat(),
                                  "scope": ["carpet_clean"], "note_carpet_clean": "Two bedrooms"})
    with app.state.db.session() as s:
        t = task(s, listing(s, "9 Notes Ln"), "carpet_clean")
        assert t.notes == "Two bedrooms"
        assert "Two bedrooms" in s.scalars(select(Action).where(Action.task_id == t.id)).first().body


def test_final_cost_on_done(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        pac = listing(s, "1418 Pacific Ave")
        rep = task(s, pac, "repairs")
    c.post(f"/listings/{pac.id}/t/{rep.id}/done", data={"csrf_token": token, "final_cost": "1,275"})
    with app.state.db.session() as s:
        assert s.get(CoordTask, rep.id).final_cost == 1275
