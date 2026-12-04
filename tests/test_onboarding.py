"""Onboarding: the gate, each step's save, vendor import, per-trade limits, new-listing defaults."""

import re
from datetime import date, timedelta
from urllib.parse import unquote

from fastapi.testclient import TestClient
from sqlalchemy import select

from real_agent.app import coordinator as co
from real_agent.app import vendor_import as vimp
from real_agent.app.config import AppConfig
from real_agent.app.db import Channel, CoordListing, CoordSettings, CoordTask, Database, Quote, Realtor, Vendor
from real_agent.app.seed import seed_demo
from real_agent.app.service import Services
from real_agent.app.web import create_app

TODAY = date.today()


def client(tmp_path, who="sam@example.com"):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/o.db")
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    c = TestClient(app)
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == who)).id
    c.post("/login/dev", data={"realtor_id": rid})
    tok = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/onboarding/profile").text).group(1)
    return app, c, tok, rid


def test_new_realtor_is_sent_to_setup_and_demo_realtor_is_not(tmp_path):
    app, c, tok, rid = client(tmp_path)
    r = c.get("/listings", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/onboarding/profile"
    (tmp_path / "alex").mkdir()
    _, alex_client, _, _ = client(tmp_path / "alex", who="alex@example.com")
    assert alex_client.get("/listings", follow_redirects=False).status_code == 200


def test_full_walkthrough(tmp_path):
    app, c, tok, rid = client(tmp_path)
    for step in ["profile", "vendors", "prep", "automations", "done"]:
        assert c.get(f"/onboarding/{step}").status_code == 200, step
    r = c.post("/onboarding/profile", data={"csrf_token": tok, "name": "Sam Lee", "phone": "(510) 555-0150",
                                            "agree_terms": "1",
                                            "brokerage": "Harbor Homes", "markets": "Oakland, Berkeley",
                                            "email_from": "sam@harborhomes.example", "tone": "Friendly.",
                                            "signature": "Sam Lee\nHarbor Homes", "ai_disclosure": "(Sam's assistant)"},
               follow_redirects=False)
    assert r.headers["location"] == "/onboarding/vendors"
    paste = ("name,company,trade,email,phone,preferred\n"
             "Luis Ortega,Ortega Painting,Painting,luis@ortega.example,510-555-0123,yes\n"
             "Rosa Lima,Sparkle,house cleaner,,510-555-0144,\n"
             "Bad Row,Nowhere,astronaut,x@y.example,,\n"
             "Megan Holt,Holt Staging,staging,megan@holt.example,,y\n")
    r = c.post("/onboarding/vendors", data={"csrf_token": tok, "action": "import", "paste": paste},
               follow_redirects=False)
    msg = unquote(r.headers["location"])
    assert "Added 3 vendors" in msg and "astronaut" in msg
    c.post("/onboarding/vendors", data={"csrf_token": tok, "action": "add", "name": "Kim Tran", "trade": "inspector",
                                        "email": "kim@tran.example"})
    r = c.post("/onboarding/prep", data={"csrf_token": tok, "scope": ["paint", "staging", "windows"],
                                         "note_paint": "Warm white, main rooms", "days_to_live": "28"},
               follow_redirects=False)
    assert r.headers["location"] == "/onboarding/automations"
    r = c.post("/onboarding/automations", data={"csrf_token": tok, "auto_book": "1", "auto_book_max": "$600",
                                                "on_time_only": "1", "cap_cleaner": "400", "ask_painter": "1"},
               follow_redirects=False)
    assert r.headers["location"] == "/onboarding/done"
    done = c.get("/onboarding/done").text
    assert "4 vendors, 2 preferred" in done and "28 days" in done and "always ask" in done
    r = c.post("/onboarding/done", data={"csrf_token": tok, "then": "new"}, follow_redirects=False)
    assert r.headers["location"].startswith("/listings/new")
    page = c.get("/listings/new").text
    assert re.search(r'value="windows"\s+checked', page) and "Warm white, main rooms" in page
    assert (TODAY + timedelta(days=28)).isoformat() in page
    assert c.get("/listings", follow_redirects=False).status_code == 200
    with app.state.db.session() as s:
        sam = s.get(Realtor, rid)
        assert sam.onboarded_at and sam.markets == ["Oakland", "Berkeley"] and sam.phone == "+15105550150"
        assert s.scalar(select(Channel).where(Channel.realtor_id == rid, Channel.kind == "email_from")).value == \
            "sam@harborhomes.example"
        st = s.get(CoordSettings, rid)
        assert st.auto_book and st.auto_book_max == 600 and st.trade_caps == {"cleaner": 400, "painter": 0}
        rosa = s.scalar(select(Vendor).where(Vendor.name == "Rosa Lima"))
        assert rosa.trade == "cleaner" and rosa.prefers == "sms"


def test_rules_page_saves_trade_caps(tmp_path):
    app, c, tok, rid = client(tmp_path, who="alex@example.com")
    c.post("/rules", data={"csrf_token": tok, "auto_book": "1", "auto_book_max": "800", "cap_stager": "5000"})
    with app.state.db.session() as s:
        assert s.get(CoordSettings, rid).trade_caps == {"stager": 5000}
    assert "Different limits by trade" in c.get("/rules").text


def test_cap_precedence():
    st = CoordSettings(auto_book=True, auto_book_max=500, trade_caps={"cleaner": 300, "painter": 0})
    l = CoordListing(auto_cap=None)
    assert co.cap_for(st, l, "cleaner") == 300
    assert co.cap_for(st, l, "painter") is None
    assert co.cap_for(st, l, "stager") == 500
    l.auto_cap = 1000
    assert co.cap_for(st, l, "cleaner") == 1000


def test_trade_cap_applies_to_auto_book():
    database = Database("sqlite://")
    database.create_all()
    s = database.session()
    alex = seed_demo(s)
    svc = Services.from_config(AppConfig(database_url="sqlite://"))
    st = co.settings_for(s, alex.id)
    st.auto_book, st.auto_book_max, st.trade_caps = True, 800, {"landscaper": 0}
    l = co.create_listing(s, alex, address="3 Cap St", target_live=TODAY + timedelta(days=40), prep_start=TODAY,
                          scope={"landscaping"}, today=TODAY, draft_requests=False)
    t = s.scalar(select(CoordTask).where(CoordTask.listing_id == l.id, CoordTask.key == "landscaping"))
    for a in co.draft_quote_requests(s, alex, t, TODAY):
        co.approve_action(s, svc, alex, a)
    q = s.scalar(select(Quote).where(Quote.task_id == t.id))
    r = co.receive_quote(s, svc, alex, q, 300, TODAY + timedelta(days=1), today=TODAY)
    assert not r.booked and t.status == "quoted"


def test_import_parser_edge_cases():
    good, bad = vimp.parse("Ana Ruiz\tGreenline\tYard work\tana@g.example\t\nTom\t\tTermite inspection\t\t5105550199")
    assert [g["trade"] for g in good] == ["landscaper", "pest_inspector"]
    assert vimp.match_trade("Pressure washing") == "pressure_washer"
    assert vimp.match_trade("Photography + 3D") == "photographer"
    _, bad = vimp.parse("Joe, Co, painter, not-an-email, ")
    assert "isn't an email" in bad[0][2]
    _, bad = vimp.parse("Joe, Co, painter, , ")
    assert "no email or phone" in bad[0][2]


def test_import_updates_existing_vendor_instead_of_duplicating():
    database = Database("sqlite://")
    database.create_all()
    s = database.session()
    alex = seed_demo(s)
    v = s.scalar(select(Vendor).where(Vendor.company == "Patel Pro Paint"))
    res = vimp.import_vendors(s, alex.id, f"Sam Patel, Patel Pro Paint, painter, {v.email}, , yes")
    assert res.updated == ["Patel Pro Paint"] and not res.added and v.preferred


def test_vendor_in_use_cannot_be_removed(tmp_path):
    app, c, tok, rid = client(tmp_path, who="alex@example.com")
    with app.state.db.session() as s:
        ortega = s.scalar(select(Vendor).where(Vendor.company == "Ortega Painting")).id
    r = c.post("/onboarding/vendors", data={"csrf_token": tok, "action": f"remove:{ortega}"}, follow_redirects=False)
    assert "stay on your list" in unquote(r.headers["location"])
