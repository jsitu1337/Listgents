"""Edit a listing, cancel or swap a booking, phone links, urgent alerts."""

import re
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import select

from real_agent.app import alerts
from real_agent.app import coordinator as co
from real_agent.app import secrets as sec
from real_agent.app import vendor_inbox as vi
from real_agent.app.config import AppConfig
from real_agent.app.db import (
    Action, CoordListing, CoordTask, Database, MessageOut, Nudge, Quote, Realtor, Vendor, VendorMessage,
)
from real_agent.app.proactive import sweep
from real_agent.app.seed import seed_demo
from real_agent.app.service import Services
from real_agent.app.web import create_app

TZ = ZoneInfo("America/Los_Angeles")
TODAY = datetime.now(TZ).date()


def setup(**cfg):
    database = Database("sqlite://")
    database.create_all()
    s = database.session()
    alex = seed_demo(s)
    co.settings_for(s, alex.id).digest_channel = "off"
    svc = Services.from_config(AppConfig(database_url="sqlite://", **cfg))
    s.commit()
    return s, alex, svc


def painted_and_booked(s, alex, svc, book="Ortega Painting"):
    """Paint job with three quotes in, one booked and the booking sent."""
    l = co.create_listing(s, alex, address="4 Swap St", target_live=TODAY + timedelta(days=40), prep_start=TODAY,
                          scope={"paint"}, today=TODAY, draft_requests=False)
    t = s.scalar(select(CoordTask).where(CoordTask.listing_id == l.id, CoordTask.key == "paint"))
    for a in co.draft_quote_requests(s, alex, t, TODAY):
        co.approve_action(s, svc, alex, a)
    qs = {s.get(Vendor, q.vendor_id).company: q for q in s.scalars(select(Quote).where(Quote.task_id == t.id))}
    for i, (name, q) in enumerate(qs.items()):
        co.record_quote(s, q, 2000 + 300 * i, TODAY + timedelta(days=2))
    for a in co.accept_quote(s, alex, qs[book], TODAY):
        if a.kind in ("booking", "decline"):
            co.approve_action(s, svc, alex, a)
    s.commit()
    return l, t, qs


# --- cancel and swap --------------------------------------------------------------------------

def test_cancel_reopens_job_brings_back_quotes_and_drafts_notice():
    s, alex, svc = setup()
    l, t, qs = painted_and_booked(s, alex, svc)
    acts = co.cancel_booking(s, alex, t, "found_other", reask=True, today=TODAY, svc=svc)
    assert t.status == "quoted" and t.vendor_id is None and t.start is None and not t.pinned
    assert qs["Ortega Painting"].status == "cancelled"
    assert {qs["Brightwall Painters"].status, qs["Patel Pro Paint"].status} == {"received"}
    cancel = [a for a in acts if a.kind == "cancel"]
    assert len(cancel) == 1 and "cancel" in cancel[0].body and cancel[0].status == "pending"
    assert not [a for a in acts if a.kind == "quote_request"]  # every painter was already asked


def test_cancel_before_booking_was_sent_sends_nothing():
    s, alex, svc = setup()
    l = co.create_listing(s, alex, address="5 Quiet St", target_live=TODAY + timedelta(days=40), prep_start=TODAY,
                          scope={"junk"}, today=TODAY, draft_requests=False)
    t = s.scalar(select(CoordTask).where(CoordTask.listing_id == l.id, CoordTask.key == "junk"))
    for a in co.draft_quote_requests(s, alex, t, TODAY):
        co.approve_action(s, svc, alex, a)
    q = s.scalar(select(Quote).where(Quote.task_id == t.id))
    co.record_quote(s, q, 400, TODAY + timedelta(days=1))
    booking = [a for a in co.accept_quote(s, alex, q, TODAY) if a.kind == "booking"][0]
    acts = co.cancel_booking(s, alex, t, "other", reask=False, today=TODAY)
    assert not [a for a in acts if a.kind == "cancel"] and booking.status == "dismissed"


def test_not_needed_takes_the_job_off_the_checklist():
    s, alex, svc = setup()
    l, t, qs = painted_and_booked(s, alex, svc)
    co.cancel_booking(s, alex, t, "not_needed", reask=True, today=TODAY, svc=svc)
    assert t.status == "skipped"
    assert "paint" not in {v.task.key for v in co.compute(s, l, TODAY).tasks}


def test_swap_books_other_vendor_without_a_second_no_thanks():
    s, alex, svc = setup()
    l, t, qs = painted_and_booked(s, alex, svc)
    before = len(s.scalars(select(Action).where(Action.kind == "decline")).all())
    acts = co.swap_booking(s, alex, t, qs["Brightwall Painters"], TODAY, svc=svc)
    assert t.status == "booked" and t.vendor_id == qs["Brightwall Painters"].vendor_id
    kinds = sorted(a.kind for a in acts)
    assert "cancel" in kinds and "booking" in kinds
    assert len(s.scalars(select(Action).where(Action.kind == "decline")).all()) == before  # Patel isn't told twice


# --- edit a listing -------------------------------------------------------------------------------

def test_update_listing_changes_schedule():
    s, alex, svc = setup()
    har = s.scalar(select(CoordListing).where(CoordListing.address == "88 Harbor Rd"))
    assert co.compute(s, har, TODAY).health == "late"
    changed = co.update_listing(s, alex, har, {"target_live": TODAY + timedelta(days=60), "access_notes": "Code 1234",
                                               "seller_phone": "+15105550111"}, TODAY)
    assert set(changed) == {"target_live", "access_notes", "seller_phone"}
    assert co.compute(s, har, TODAY).health == "on_track"


# --- urgent alerts --------------------------------------------------------------------------------

def booked_with_reply(s, alex, svc, text):
    l, t, qs = painted_and_booked(s, alex, svc)
    v = s.get(Vendor, qs["Ortega Painting"].vendor_id)
    vm = vi.store_reply(s, alex, None, v, "email", text, tag=qs["Ortega Painting"].id[:10])
    s.commit()
    return l, t, qs, vm


def at_hour(h, days=0):
    return datetime.now(TZ).replace(hour=h, minute=0, second=0, microsecond=0) + timedelta(days=days)


def alerts_sent(s):
    return s.scalars(select(MessageOut).where(MessageOut.purpose == "alert")).all()


def test_vendor_backing_out_texts_the_agent_with_a_link(monkeypatch):
    s, alex, svc = setup()
    monkeypatch.setattr(alerts, "_local_hour", lambda cfg, at, realtor=None: 10)
    l, t, qs, vm = booked_with_reply(s, alex, svc, "So sorry, I can't make it after all.")
    vi.process_vendor_reply(s, svc, vm.id, TODAY)
    n = s.scalar(select(Nudge).where(Nudge.kind == "backed_out"))
    sent = alerts_sent(s)
    assert n and n.notified_at and len(sent) == 1
    assert sent[0].channel == "sms" and sent[0].to == alex.phone and "/m/n/" in sent[0].body
    assert len(sent[0].body) < 320


def test_alerts_wait_for_quiet_hours_and_can_be_turned_off(monkeypatch):
    s, alex, svc = setup()
    monkeypatch.setattr(alerts, "_local_hour", lambda cfg, at, realtor=None: 22)
    l, t, qs, vm = booked_with_reply(s, alex, svc, "Sorry, can't do it anymore.")
    vi.process_vendor_reply(s, svc, vm.id, TODAY)
    assert not alerts_sent(s)
    monkeypatch.setattr(alerts, "_local_hour", lambda cfg, at, realtor=None: 9)
    sweep(s, svc, at=at_hour(9, 1).astimezone(timezone.utc))
    assert len([m for m in alerts_sent(s) if "can't do interior paint" in m.body]) == 1
    co.settings_for(s, alex.id).urgent_alerts = False
    s.add(Nudge(realtor_id=alex.id, key="late:x", kind="late", audience="realtor", text="x", status="open"))
    s.commit()
    assert alerts.notify_pending(s, svc, alex) == 0


def test_price_change_on_booked_job_is_urgent(monkeypatch):
    s, alex, svc = setup()
    monkeypatch.setattr(alerts, "_local_hour", lambda cfg, at, realtor=None: 10)
    l, t, qs, vm = booked_with_reply(s, alex, svc, "Turns out it's $3,900 with the trim.")
    vi.process_vendor_reply(s, svc, vm.id, TODAY)
    n = s.scalar(select(Nudge).where(Nudge.kind == "price_change"))
    assert n and "$3,900" in n.text and n.notified_at and vm.status == "review"


def test_late_listing_alert_goes_out_once(monkeypatch):
    s, alex, svc = setup()
    monkeypatch.setattr(alerts, "_local_hour", lambda cfg, at, realtor=None: 10)
    sweep(s, svc, at=at_hour(10).astimezone(timezone.utc))
    sweep(s, svc, at=at_hour(11).astimezone(timezone.utc))
    late = [m for m in alerts_sent(s) if "88 Harbor Rd" in m.body]
    assert len(late) == 1


# --- phone links -----------------------------------------------------------------------------------

def test_short_tokens():
    t = sec.short_sign("k", "m_action", "a" * 32, 60)
    assert len(t) < 60 and sec.short_verify("k", "m_action", t) == "a" * 32
    assert sec.short_verify("k", "m_nudge", t) is None and sec.short_verify("other", "m_action", t) is None
    assert sec.short_verify("k", "m_action", sec.short_sign("k", "m_action", "a", -1)) is None
    assert sec.short_verify("k", "m_action", t[:-2] + "xx") is None


def app_client(tmp_path):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/m.db")
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    return app, TestClient(app), cfg


def test_phone_link_sends_a_message_without_signing_in(tmp_path):
    app, c, cfg = app_client(tmp_path)
    with app.state.db.session() as s:
        a = s.scalar(select(Action).where(Action.status == "pending", Action.kind == "quote_request"))
    path = urlparse(alerts.action_link(cfg, a.id)).path
    page = c.get(path)
    assert page.status_code == 200 and a.why in page.text
    r = c.post(path, data={"op": "send", "body": "Edited on my phone", "subject": "Hi"})
    assert "Sent to" in r.text
    with app.state.db.session() as s:
        assert s.get(Action, a.id).status == "sent"
    assert "Already handled" in c.get(path).text
    assert c.get("/m/a/" + "x" * 40).status_code == 410
    assert c.get("/m/a/" + sec.short_sign(cfg.app_secret, "m_nudge", a.id, 60)).status_code == 410


def test_phone_link_cancels_vendor_who_backed_out(tmp_path, monkeypatch):
    app, c, cfg = app_client(tmp_path)
    monkeypatch.setattr(alerts, "_local_hour", lambda cfg, at, realtor=None: 10)
    with app.state.db.session() as s:
        alex = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
        svc = app.state.svc
        l, t, qs, vm = booked_with_reply(s, alex, svc, "I can't make it, sorry.")
        vi.process_vendor_reply(s, svc, vm.id, TODAY)
        n = s.scalar(select(Nudge).where(Nudge.kind == "backed_out"))
        tid, nid = t.id, n.id
    path = urlparse(alerts.nudge_link(cfg, nid)).path
    assert "Cancel their booking" in c.get(path).text
    r = c.post(path, data={"op": "cancel_reask"})
    assert "Booking cancelled" in r.text
    with app.state.db.session() as s:
        assert s.get(CoordTask, tid).status == "quoted" and s.get(Nudge, nid).status == "done"


def test_queue_link_and_digest_link(tmp_path):
    app, c, cfg = app_client(tmp_path)
    with app.state.db.session() as s:
        alex = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
        co.settings_for(s, alex.id).digest_channel = "email"
        s.commit()
        sweep(s, app.state.svc, at=at_hour(8, 1).astimezone(timezone.utc))
        digest = s.scalar(select(MessageOut).where(MessageOut.purpose == "digest"))
        rid = alex.id
    assert "/m/q/" in digest.body
    link = re.search(r"(/m/q/\S+)", digest.body).group(1)
    page = c.get(link).text
    assert "waiting" in page and "Messages to approve" in page and "/m/a/" in page
    assert c.get("/m/q/" + sec.short_sign(cfg.app_secret, "m_queue", rid, -5)).status_code == 410


# --- pages --------------------------------------------------------------------------------------

def test_edit_and_cancel_pages(tmp_path):
    app, c, cfg = app_client(tmp_path)
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).id
        pac = s.scalar(select(CoordListing).where(CoordListing.address == "1418 Pacific Ave"))
        rep = s.scalar(select(CoordTask).where(CoordTask.listing_id == pac.id, CoordTask.key == "repairs"))
    c.post("/login/dev", data={"realtor_id": rid})
    tok = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get(f"/listings/{pac.id}/edit").text).group(1)
    r = c.post(f"/listings/{pac.id}/edit", data={"csrf_token": tok, "address": "1418 Pacific Avenue",
                                                 "seller_name": "Priya Chen", "seller_phone": "510 555 0102",
                                                 "list_price": "$1,299,000", "target_live": "2027-01-15"},
               follow_redirects=False)
    assert "Saved" in unquote(r.headers["location"])
    with app.state.db.session() as s:
        l = s.get(CoordListing, pac.id)
        assert (l.address, l.list_price, l.target_live) == ("1418 Pacific Avenue", 1_299_000, date(2027, 1, 15))
    assert "Cancel or change this booking" in c.get(f"/listings/{pac.id}/t/{rep.id}").text
    r = c.post(f"/listings/{pac.id}/t/{rep.id}/cancel", data={"csrf_token": tok, "reason": "vendor_cant",
                                                              "reask": "1"}, follow_redirects=False)
    assert "Booking cancelled" in unquote(r.headers["location"])
    with app.state.db.session() as s:
        assert s.get(CoordTask, rep.id).status != "booked"
