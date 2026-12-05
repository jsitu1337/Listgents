"""Vendors page: add by trade, remove (kept for history) and undo."""

import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, db_with_demo, make_client, task  # noqa: E402

from listgents.app import coordinator as co  # noqa: E402
from listgents.app.db import Action, Vendor  # noqa: E402
from listgents.app.vendor_import import import_vendors  # noqa: E402


def test_add_in_a_trade_and_need_a_way_to_reach_them(tmp_path):
    app, c, token = make_client(tmp_path)
    page = c.get("/vendors").text
    assert "+ Add painter" in page and 'id="trade-painter"' in page
    r = c.post("/vendors", data={"csrf_token": token, "trade": "roofer", "name": "Ray", "company": "Ray Roofing",
                                 "phone": "510-555-0199"})
    assert "Added Ray Roofing." in r.text
    with app.state.db.session() as s:
        v = s.scalar(select(Vendor).where(Vendor.company == "Ray Roofing"))
        assert v.trade == "roofer" and v.prefers == "sms"  # no email: reached by text
    r = c.post("/vendors", data={"csrf_token": token, "trade": "roofer", "name": "Nobody"})
    assert "Add an email or a mobile number" in r.text


def test_remove_undo_and_never_asked_again(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = s.scalar(select(co.Realtor).where(co.Realtor.email == "alex@example.com"))
        painters = s.scalars(select(Vendor).where(Vendor.realtor_id == alex.id, Vendor.trade == "painter")).all()
        l = co.create_listing(s, alex, address="3 Remove St", city="Alameda", target_live=TODAY + timedelta(days=30),
                              scope={"paint"}, today=TODAY)
        s.commit()
        gone = painters[0]
        gone_id, name = gone.id, gone.company or gone.name
        pending = s.scalars(select(Action).where(Action.vendor_id == gone_id, Action.status == "pending")).all()
        lid = l.id
    r = c.post(f"/vendors/{gone_id}/remove", data={"csrf_token": token})
    assert f"Removed {name}" in r.text and "Undo" in r.text
    assert r.text.count(f"<b>{name}</b>") == 0
    with app.state.db.session() as s:
        assert s.get(Vendor, gone_id).removed_at is not None
        assert all(a.status == "dismissed" for a in s.scalars(select(Action).where(Action.vendor_id == gone_id,
                                                                                    Action.listing_id == lid)))
        alex = s.scalar(select(co.Realtor).where(co.Realtor.email == "alex@example.com"))
        l2 = co.create_listing(s, alex, address="4 Remove St", city="Alameda", target_live=TODAY + timedelta(days=30),
                               scope={"paint"}, today=TODAY, draft_requests=False)
        sent_to = {a.vendor_id for a in co.draft_quote_requests(s, alex, task(s, l2, "paint"), TODAY)}
        assert gone_id not in sent_to
        s.commit()
    assert pending is not None
    r = c.post(f"/vendors/{gone_id}/restore", data={"csrf_token": token})
    assert f"Added {name}." in r.text and f"<b>{name}</b>" in r.text


def test_reimporting_brings_a_removed_vendor_back():
    s, alex = db_with_demo()
    v = s.scalars(select(Vendor).where(Vendor.realtor_id == alex.id, Vendor.email.is_not(None))).first()
    v.removed_at = co.now()
    s.flush()
    import_vendors(s, alex.id, f"Name,Trade,Email\n{v.name},{co.TRADES[v.trade]},{v.email}\n")
    assert v.removed_at is None


def test_cannot_remove_someone_elses_vendor(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        sam = s.scalar(select(co.Realtor).where(co.Realtor.email == "sam@example.com"))
        v = Vendor(realtor_id=sam.id, name="Sam's guy", trade="painter", email="guy@sam.test")
        s.add(v)
        s.commit()
        vid = v.id
    assert c.post(f"/vendors/{vid}/remove", data={"csrf_token": token}).status_code == 404


def test_edit_a_vendor(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = s.scalar(select(co.Realtor).where(co.Realtor.email == "alex@example.com"))
        v = s.scalars(select(Vendor).where(Vendor.realtor_id == alex.id, Vendor.trade == "painter")).first()
        vid = v.id
    assert f'id="edit-{vid}"' in c.get("/vendors").text
    r = c.post(f"/vendors/{vid}/edit", data={"csrf_token": token, "name": "Luis O.", "company": "Ortega & Sons",
                                             "trade": "handyman", "email": "LUIS@ortega.test", "phone": "510 555 0111",
                                             "prefers": "sms", "service_areas": "Alameda, Oakland",
                                             "preferred": "1"})
    assert "Saved changes to Ortega &amp; Sons." in r.text
    with app.state.db.session() as s:
        v = s.get(Vendor, vid)
        assert (v.name, v.company, v.trade, v.email, v.phone, v.prefers, v.service_areas, v.preferred) == (
            "Luis O.", "Ortega & Sons", "handyman", "luis@ortega.test", "+15105550111", "sms",
            ["Alameda", "Oakland"], True)
    r = c.post(f"/vendors/{vid}/edit", data={"csrf_token": token, "name": "Luis O.", "trade": "handyman",
                                             "email": "", "phone": ""})
    assert "Keep an email or a mobile number" in r.text and f'id="edit-{vid}" ' in r.text
    with app.state.db.session() as s:
        assert s.get(Vendor, vid).email == "luis@ortega.test"  # unchanged
    r = c.post(f"/vendors/{vid}/edit", data={"csrf_token": token, "name": "X", "trade": "handyman",
                                             "email": "only@email.test", "prefers": "sms"})
    with app.state.db.session() as s:
        assert s.get(Vendor, vid).prefers == "email"  # no phone left, so email
