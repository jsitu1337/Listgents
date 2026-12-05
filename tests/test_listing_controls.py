"""Pausing the coordinator per listing, and telling the agent what's missing to get quotes moving."""

import re
import sys
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, _Svc, _fresh_listing, _send_requests, db_with_demo, make_client, task  # noqa: E402

from listgents.app import coordinator as co  # noqa: E402
from listgents.app.db import Action, CoordListing, Event, Realtor, Vendor  # noqa: E402


def test_paused_listing_does_not_auto_book():
    s, alex = db_with_demo()
    svc = _Svc()
    l = _fresh_listing(s, alex, {"landscaping"})
    t = task(s, l, "landscaping")
    st = co.settings_for(s, alex.id)
    st.auto_book, st.auto_book_max, st.on_time_only = True, 800, True
    (q,) = _send_requests(s, alex, t, svc)
    co.pause_listing(s, alex, l)
    r = co.receive_quote(s, svc, alex, q, 650, TODAY + timedelta(days=1), today=TODAY)
    assert not r.booked and "paused" in r.reason and t.status != "booked"
    co.resume_listing(s, alex, l)
    assert l.paused_at is None


def test_paused_listing_holds_automatic_sends_but_not_the_agents_own():
    s, alex = db_with_demo()
    svc = _Svc()
    co.settings_for(s, alex.id).auto_send_requests = True
    l = _fresh_listing(s, alex, {"windows"})
    co.pause_listing(s, alex, l)
    t = task(s, l, "windows")
    acts = co.draft_quote_requests(s, alex, t, TODAY, svc=svc)
    assert acts and all(a.status == "pending" for a in acts)  # auto-send held
    held = co.approve_action(s, svc, alex, acts[0], auto=True)
    assert held.status == "pending"
    assert s.scalar(select(Event).where(Event.kind == "auto_send_held")) is not None
    sent = co.approve_action(s, svc, alex, acts[0])  # the agent pressing Send still works
    assert sent.status == "sent"


def test_setup_gaps_names_missing_trades_and_ready_tasks():
    s, alex = db_with_demo()
    l = _fresh_listing(s, alex, {"paint", "windows"})
    g = co.setup_gaps(s, alex, l)
    assert g["drafts"] == 0 and {t.key for t in g["ready"]} >= {"paint", "windows"}
    for v in s.scalars(select(Vendor).where(Vendor.realtor_id == alex.id, Vendor.trade == "window_washer")):
        v.trade = "handyman"  # no window washer on file any more
    s.flush()
    g = co.setup_gaps(s, alex, l)
    assert any(m["trade"] == "window_washer" for m in g["missing"])
    assert "windows" not in {t.key for t in g["ready"]}


def _new_agent_listing(app, c, token):
    """A listing for an agent with no vendors (demo account Sam), made through the form."""
    with app.state.db.session() as s:
        sam = s.scalar(select(Realtor).where(Realtor.email == "sam@example.com"))
        assert not s.scalars(select(Vendor).where(Vendor.realtor_id == sam.id)).first()
        from listgents.app.db import now
        sam.onboarded_at = now()  # past setup, so /listings shows the list
        s.commit()
        sam_id = sam.id
    c.cookies.clear()
    c.post("/login/dev", data={"realtor_id": sam_id})
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/vendors").text).group(1)
    r = c.post("/listings/new", data={"csrf_token": token, "address": "401 Kitty Hawk Rd",
                                      "target_live": (TODAY + timedelta(days=30)).isoformat(),
                                      "scope": ["paint", "cleaning"]}, follow_redirects=False)
    return r.headers["location"], token, sam_id


def test_created_message_tells_the_truth_with_no_vendors(tmp_path):
    app, c, token = make_client(tmp_path)
    loc, token, _ = _new_agent_listing(app, c, token)
    page = c.get(loc).text
    assert "drafted" not in page.split("Plan created")[1][:200]
    assert "no vendor on file" in page and "Get quotes moving" in page and 'href="/vendors"' in page


def test_pause_and_resume_from_the_listing_page(tmp_path):
    app, c, token = make_client(tmp_path)
    loc, token, _ = _new_agent_listing(app, c, token)
    lid = loc.split("/listings/")[1].split("?")[0]
    assert "Pause coordinator" in c.get(f"/listings/{lid}").text
    r = c.post(f"/listings/{lid}/pause", data={"csrf_token": token}, follow_redirects=True)
    assert "Coordinator paused" in r.text and "Resume coordinator" in r.text
    assert "Paused" in c.get("/listings").text
    r = c.post(f"/listings/{lid}/resume", data={"csrf_token": token}, follow_redirects=True)
    assert "Coordinator resumed" in r.text and "Resume coordinator" not in r.text


def test_draft_requests_button_after_adding_vendors(tmp_path):
    app, c, token = make_client(tmp_path)
    loc, token, sam_id = _new_agent_listing(app, c, token)
    lid = loc.split("/listings/")[1].split("?")[0]
    with app.state.db.session() as s:
        s.add(Vendor(realtor_id=sam_id, name="Luis Ortega", company="Ortega Painting", trade="painter",
                     email="luis@ortega.test"))
        s.commit()
    page = c.get(f"/listings/{lid}").text
    assert re.search(r"Draft quote requests for 1 task", page)
    r = c.post(f"/listings/{lid}/draft-requests", data={"csrf_token": token}, follow_redirects=True)
    assert "Drafted 1 quote request" in r.text
    with app.state.db.session() as s:
        assert s.scalar(select(Action).where(Action.listing_id == lid, Action.kind == "quote_request")) is not None
