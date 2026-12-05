"""Listing-coordinator pilot: lead response is switched off (LEADS_ENABLED unset)."""

import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_app import make_app, sign_in  # noqa: E402

from listgents.app.config import AppConfig  # noqa: E402
from listgents.app.db import Event, InquiryRow, MessageOut, Vendor, VendorMessage  # noqa: E402
from listgents.app.seed import DEMO_SMS_NUMBER  # noqa: E402


def pilot(tmp_path):
    return make_app(tmp_path, leads_enabled=False)


def test_switch_reads_env(monkeypatch):
    monkeypatch.delenv("LEADS_ENABLED", raising=False)
    assert AppConfig.from_env().leads_enabled is False
    monkeypatch.setenv("LEADS_ENABLED", "true")
    assert AppConfig.from_env().leads_enabled is True


def test_lead_pages_hidden_and_parked(tmp_path):
    app, c = pilot(tmp_path)
    sign_in(c, app)
    page = c.get("/listings").text
    assert ">Leads" not in page and 'href="/briefing"' not in page
    for path in ("/inbox", "/briefing", "/i/anything"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/listings", path
    settings = c.get("/settings").text
    assert "Follow Up Boss" not in settings and "Forward lead emails" not in settings
    assert "How Listgents reaches your vendors" in settings and "Your Listgents text number" in settings


def test_unknown_texter_is_passed_on_not_made_a_lead(tmp_path):
    app, c = pilot(tmp_path)
    r = c.post("/webhooks/twilio/sms", data={"From": "+15105551234", "To": DEMO_SMS_NUMBER,
                                             "Body": "Hi, is the house on Pacific still available?",
                                             "MessageSid": "SM-unknown-1"})
    assert r.status_code == 200
    with app.state.db.session() as s:
        assert s.scalar(select(InquiryRow).where(InquiryRow.source == "sms")) is None
        note = s.scalar(select(MessageOut).where(MessageOut.purpose == "unmatched_alert"))
        assert note is not None and note.channel == "email"
        assert "(510) 555-1234" in note.subject and "still available" in note.body
        assert s.scalar(select(Event).where(Event.kind == "inbound_unmatched")) is not None


def test_vendor_texts_still_read_as_replies(tmp_path):
    app, c = pilot(tmp_path)
    with app.state.db.session() as s:
        v = s.scalar(select(Vendor).where(Vendor.phone.is_not(None)))
        phone, vid = v.phone, v.id
    c.post("/webhooks/twilio/sms", data={"From": phone, "To": DEMO_SMS_NUMBER, "Body": "Sure, $900, Tuesday works",
                                         "MessageSid": "SM-vendor-1"})
    with app.state.db.session() as s:
        assert s.scalar(select(VendorMessage).where(VendorMessage.vendor_id == vid,
                                                    VendorMessage.body.contains("$900"))) is not None
        assert s.scalar(select(MessageOut).where(MessageOut.purpose == "unmatched_alert")) is None


def test_saving_connections_keeps_lead_settings_untouched(tmp_path):
    app, c = pilot(tmp_path)
    sign_in(c, app)
    import re
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/settings").text).group(1)
    r = c.post("/settings", data={"csrf_token": token, "sms_number": "(510) 462-7878", "email_from": ""},
               follow_redirects=False)
    assert r.status_code == 303
    assert "+15104627878" in c.get("/settings").text
