"""Account pages: profile, email change, sign out everywhere, notifications, billing, terms, export, deletion."""

import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from sqlalchemy import select

from real_agent.app import account as acct
from real_agent.app import coordinator as co
from real_agent.app.config import AppConfig
from real_agent.app.db import MessageOut, Realtor
from real_agent.app.senders import Outgoing
from real_agent.app.web import create_app


def client(tmp_path, who="alex@example.com"):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/a.db")
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    c = TestClient(app)
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == who)).id
    c.post("/login/dev", data={"realtor_id": rid})
    tok = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/account").text).group(1)
    return app, c, tok, rid


def get(app, rid):
    with app.state.db.session() as s:
        r = s.get(Realtor, rid)
        s.expunge(r)
        return r


def test_every_account_tab_loads_and_nav_points_to_account(tmp_path):
    app, c, tok, rid = client(tmp_path)
    for path in ("/account", "/account/notifications", "/settings", "/account/billing", "/account/legal"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert 'href="/account/billing"' in r.text  # tabs present
    page = c.get("/listings").text
    assert 'class="who me"' in page and 'href="/account/billing"' in page and ">Account</a>" not in page
    assert "Free" in c.get("/account/billing").text and "No card on file" in c.get("/account/billing").text


def test_public_legal_pages_need_no_sign_in(tmp_path):
    app, c, tok, rid = client(tmp_path)
    anon = TestClient(app)
    for path in ("/terms", "/privacy"):
        r = anon.get(path)
        assert r.status_code == 200 and acct.TERMS_VERSION in r.text
    assert "No mobile information will be shared" in anon.get("/privacy").text
    assert "Reply STOP" in anon.get("/terms").text


def test_profile_saves_and_rejects_bad_time_zone(tmp_path):
    app, c, tok, rid = client(tmp_path)
    r = c.post("/account", data={"csrf_token": tok, "name": "Alex R. Rivera", "phone": "(510) 555-0111",
                                 "brokerage": "Bayside", "markets": "Alameda, Oakland",
                                 "timezone": "America/Chicago"}, follow_redirects=False)
    assert "saved=profile" in r.headers["location"]
    a = get(app, rid)
    assert a.name == "Alex R. Rivera" and a.phone == "+15105550111" and a.timezone == "America/Chicago"
    assert a.markets == ["Alameda", "Oakland"]
    r = c.post("/account", data={"csrf_token": tok, "name": "Alex", "timezone": "other",
                                 "timezone_other": "Mars/Olympus"}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert get(app, rid).timezone == "America/Chicago"
    # picking the app default stores nothing, so a future default change follows through
    c.post("/account", data={"csrf_token": tok, "name": "Alex", "timezone": app.state.cfg.timezone})
    assert get(app, rid).timezone is None


def test_connections_tab_no_longer_wipes_profile(tmp_path):
    app, c, tok, rid = client(tmp_path)
    before = get(app, rid)
    r = c.post("/settings", data={"csrf_token": tok, "mode": "draft_only", "crm_kind": "local"},
               follow_redirects=False)
    assert r.status_code == 303
    after = get(app, rid)
    assert (after.name, after.phone, after.signature) == (before.name, before.phone, before.signature)


def test_email_change_needs_confirmation_from_new_address(tmp_path):
    app, c, tok, rid = client(tmp_path)
    r = c.post("/account/email", data={"csrf_token": tok, "email": "sam@example.com"}, follow_redirects=False)
    assert "another" in r.headers["location"]  # taken by the other demo realtor
    r = c.post("/account/email", data={"csrf_token": tok, "email": "Alex.New@Example.com"}, follow_redirects=False)
    assert "email_sent" in r.headers["location"]
    assert get(app, rid).email == "alex@example.com"  # unchanged until confirmed
    with app.state.db.session() as s:
        sent = s.scalars(select(MessageOut).where(MessageOut.purpose == "email_change")).all()
    assert {m.to for m in sent} == {"alex.new@example.com", "alex@example.com"}
    link = next(m.body for m in sent if m.to == "alex.new@example.com")
    token = parse_qs(urlparse(re.search(r"(http\S+)", link).group(1)).query)["token"][0]
    r = TestClient(app).get(f"/account/email/confirm?token={token}", follow_redirects=False)
    assert "saved=email" in r.headers["location"]
    assert get(app, rid).email == "alex.new@example.com"
    assert "expired" in TestClient(app).get("/account/email/confirm?token=junk", follow_redirects=False).headers["location"]


def test_sign_out_everywhere_kills_existing_sessions(tmp_path):
    app, c, tok, rid = client(tmp_path)
    other = TestClient(app)
    other.post("/login/dev", data={"realtor_id": rid})
    assert other.get("/listings", follow_redirects=False).status_code == 200
    r = c.post("/account/signout-all", data={"csrf_token": tok}, follow_redirects=False)
    assert r.headers["location"].startswith("/login")
    for cl in (c, other):
        assert cl.get("/listings", follow_redirects=False).status_code == 303
    fresh = TestClient(app)
    fresh.post("/login/dev", data={"realtor_id": rid})
    assert fresh.get("/listings", follow_redirects=False).status_code == 200


def test_notifications_save_and_alert_channel(tmp_path):
    app, c, tok, rid = client(tmp_path)
    c.post("/account/notifications", data={"csrf_token": tok, "alert_channel": "email", "digest_channel": "off",
                                           "digest_hour": "6", "quiet_start": "21", "quiet_end": "7"})
    with app.state.db.session() as s:
        st = co.settings_for(s, rid)
        assert (st.urgent_alerts, st.digest_channel, st.digest_hour, st.quiet_start, st.quiet_end) == \
            (False, "off", 6, 21, 7)
        r = s.get(Realtor, rid)
        assert r.alert_channel == "email" and acct.alert_channel(r) == "email"
        r.alert_channel, phone = "sms", r.phone
        assert acct.alert_channel(r) == "sms"
        r.phone = None
        assert acct.alert_channel(r) == "email"  # never a text without a number
        r.phone = phone


def test_realtor_time_zone_drives_local_hour(tmp_path):
    from real_agent.app.alerts import _local_hour

    app, c, tok, rid = client(tmp_path)
    at = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
    r = get(app, rid)
    r.timezone = "America/New_York"
    assert _local_hour(app.state.cfg, at, r) == 10
    r.timezone = None
    assert _local_hour(app.state.cfg, at, r) == 7  # app default, Los Angeles


def test_terms_banner_and_acceptance(tmp_path):
    app, c, tok, rid = client(tmp_path)
    with app.state.db.session() as s:
        s.get(Realtor, rid).terms_version = "2020-01-01"
        s.commit()
    assert "updated our Terms" in c.get("/listings").text
    r = c.post("/account/legal/accept", data={"csrf_token": tok}, follow_redirects=False)
    assert "error" in r.headers["location"]
    r = c.post("/account/legal/accept", data={"csrf_token": tok, "agree": "1", "next": "/listings"},
               follow_redirects=False)
    assert r.headers["location"].startswith("/listings")
    a = get(app, rid)
    assert a.terms_version == acct.TERMS_VERSION and a.terms_accepted_at
    assert "updated our Terms" not in c.get("/listings").text


def test_export_has_listings_and_no_secrets(tmp_path):
    app, c, tok, rid = client(tmp_path)
    r = c.get("/account/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    data = json.loads(r.text)
    assert data["account"]["email"] == "alex@example.com"
    assert len(data["listings"]) == 4 and data["tasks"] and data["vendors"]
    assert "api_key_encrypted" not in r.text


def test_delete_account_stops_messages_and_can_be_undone(tmp_path):
    app, c, tok, rid = client(tmp_path)
    r = c.post("/account/delete", data={"csrf_token": tok, "confirm": "nope"}, follow_redirects=False)
    assert "error" in r.headers["location"]
    r = c.post("/account/delete", data={"csrf_token": tok, "confirm": "delete"}, follow_redirects=False)
    assert r.headers["location"].startswith("/login")
    assert c.get("/listings", follow_redirects=False).status_code == 303  # signed out
    svc = app.state.svc
    with app.state.db.session() as s:
        r = s.get(Realtor, rid)
        assert r.deletion_requested_at
        vendor_msg = svc.outbox.send(s, r, Outgoing("email", "v@example.com", "hi", subject="x"), purpose="quote_request")
        login_msg = svc.outbox.send(s, r, Outgoing("email", r.email, "link", subject="x"), purpose="login_link")
        assert vendor_msg.status == "failed" and login_msg.status != "failed"
        assert s.scalar(select(MessageOut).where(MessageOut.purpose == "account")) is not None
        s.commit()
    back = TestClient(app)
    back.post("/login/dev", data={"realtor_id": rid})
    assert "set to be deleted" in back.get("/listings").text
    tok2 = re.search(r'name="csrf_token" value="([0-9a-f]+)"', back.get("/account/legal").text).group(1)
    back.post("/account/delete/cancel", data={"csrf_token": tok2})
    assert get(app, rid).deletion_requested_at is None


def test_usage_counts_this_month(tmp_path):
    app, c, tok, rid = client(tmp_path)
    with app.state.db.session() as s:
        u = acct.usage(s, s.get(Realtor, rid), app.state.cfg)
    assert u["active_listings"] == 3 and set(u) >= {"emails", "texts", "auto_booked", "approved", "month"}
