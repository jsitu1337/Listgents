"""End-to-end tests for the service with every key blank (dummy mode), plus the live adapters
exercised against fake HTTP transports. No network calls."""

import base64
import hashlib
import hmac
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from listgents.app.config import AppConfig
from listgents.app.db import ActivityRow, Consent, InquiryRow, Job, MessageOut, Realtor
from listgents.app.ingest import html_to_text, unwrap_forward
from listgents.app.senders import Outbox, Outgoing, PostmarkClient, TwilioClient
from listgents.app.service import Services
from listgents.app.web import create_app, twilio_signature_ok
from listgents.app.worker import run_once
from listgents.connectors.followupboss import FollowUpBossConnector

SAMPLES = json.loads((Path(__file__).parents[1] / "data" / "sample_inquiries.json").read_text())


def make_app(tmp_path, **overrides):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/t.db", **overrides)
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    return app, TestClient(app)


def realtor(app, email):
    with app.state.db.session() as s:
        return s.scalar(select(Realtor).where(Realtor.email == email))


def sign_in(client, app, email="alex@example.com"):
    r = client.post("/login/dev", data={"realtor_id": realtor(app, email).id}, follow_redirects=False)
    assert r.status_code == 303


def csrf(client, path="/settings"):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', client.get(path).text).group(1)


def postmark_payload(e, i=0, mailbox="alex-demo"):
    return {"From": e["from_addr"], "FromFull": {"Email": e["from_addr"]}, "Subject": e["subject"],
            "TextBody": e["body"], "MailboxHash": mailbox, "MessageID": f"msg-{i}"}


def rows(app, **where):
    with app.state.db.session() as s:
        stmt = select(InquiryRow)
        for k, v in where.items():
            stmt = stmt.where(getattr(InquiryRow, k) == v)
        return s.scalars(stmt).all()


def outbox(app, purpose=None):
    with app.state.db.session() as s:
        stmt = select(MessageOut).order_by(MessageOut.created_at)
        if purpose:
            stmt = stmt.where(MessageOut.purpose == purpose)
        return s.scalars(stmt).all()


# --- config ---------------------------------------------------------------


def test_blank_config_is_all_dummy():
    cfg = AppConfig()
    cfg.validate()
    assert not any(i["live"] for i in cfg.integration_status())
    assert cfg.app_secret and cfg.warnings  # dev secret filled in, with a warning


def test_production_requires_secret():
    with pytest.raises(RuntimeError):
        AppConfig(dev_mode=False).validate()


def test_supabase_style_url_is_normalized():
    cfg = AppConfig(database_url="postgres://u:p@h:5432/db")
    cfg.validate()
    assert cfg.database_url.startswith("postgresql+psycopg://")
    cfg2 = AppConfig(database_url="postgresql+psycopg://u:p@h/db")
    cfg2.validate()
    assert cfg2.database_url == "postgresql+psycopg://u:p@h/db"


def test_blank_env_values_fall_back_to_defaults(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("DEV_MODE", "")
    monkeypatch.setattr("listgents.app.config.Path.mkdir", lambda *a, **k: None)
    cfg = AppConfig.from_env()
    assert cfg.database_url.startswith("sqlite:///") and cfg.dev_mode


# --- email helpers --------------------------------------------------------


def test_unwrap_gmail_forward():
    body = ("FYI\n\n---------- Forwarded message ---------\nFrom: Zillow <leads@premieragent.zillow.com>\n"
            "Date: Tue, Dec 1, 2026\nSubject: New Zillow lead\nTo: Alex <alex@example.com>\n\nName: Pat\nMessage: Hi")
    sender, subject, inner = unwrap_forward(body)
    assert sender == "leads@premieragent.zillow.com" and subject == "New Zillow lead"
    assert inner.startswith("Name: Pat")


def test_html_to_text():
    assert html_to_text("<p>Name: Pat<br>Phone: 1</p><script>x</script>") == "Name: Pat\nPhone: 1"


# --- webhooks ---------------------------------------------------------------


def test_postmark_webhook_dev_mode_and_dedupe(tmp_path):
    app, c = make_app(tmp_path)
    p = postmark_payload(SAMPLES["emails"][0])
    assert c.post("/webhooks/postmark/inbound", json=p).json()["status"] == "created"
    assert c.post("/webhooks/postmark/inbound", json=p).json()["status"] == "duplicate"
    unknown = {**p, "MessageID": "other", "MailboxHash": "nobody"}
    assert c.post("/webhooks/postmark/inbound", json=unknown).json()["status"] == "unknown_realtor"
    assert len(rows(app)) == 1


def test_postmark_webhook_basic_auth(tmp_path):
    app, c = make_app(tmp_path, postmark_inbound_user="pm", postmark_inbound_password="secret")
    p = postmark_payload(SAMPLES["emails"][0])
    assert c.post("/webhooks/postmark/inbound", json=p).status_code == 401
    good = "Basic " + base64.b64encode(b"pm:secret").decode()
    assert c.post("/webhooks/postmark/inbound", json=p, headers={"Authorization": good}).status_code == 200


def test_webhooks_refuse_without_auth_outside_dev(tmp_path):
    app, c = make_app(tmp_path, dev_mode=False, app_secret="x" * 32)
    assert c.post("/webhooks/postmark/inbound", json={}).status_code == 401
    assert c.post("/webhooks/twilio/sms", data={"Body": "hi"}).status_code == 403
    assert c.get("/dev").status_code == 404


def test_forwarded_lead_from_realtor_is_unwrapped(tmp_path):
    app, c = make_app(tmp_path)
    body = ("---------- Forwarded message ---------\nFrom: realtor.com <leads@email.realtor.com>\n"
            "Subject: New lead\n\nName: Kim Lee\nEmail: kim@example.com\nComments: Is it still available?")
    p = {"From": "alex@example.com", "FromFull": {"Email": "alex@example.com"}, "Subject": "Fwd: New lead",
         "TextBody": body, "MailboxHash": "alex-demo", "MessageID": "fwd-1"}
    assert c.post("/webhooks/postmark/inbound", json=p).json()["status"] == "created"
    (row,) = rows(app)
    assert row.source == "realtor_com" and row.email == "kim@example.com" and row.name == "Kim Lee"


def twilio_sig(token, url, params):
    data = url + "".join(k + params[k] for k in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()


def test_twilio_signature(tmp_path):
    app, c = make_app(tmp_path, twilio_auth_token="tok", app_base_url="https://listgents.example")
    form = {"To": "+15105550199", "From": "+15105550101", "Body": "Hello there, can I tour it?", "MessageSid": "SM1"}
    assert c.post("/webhooks/twilio/sms", data=form, headers={"X-Twilio-Signature": "nope"}).status_code == 403
    sig = twilio_sig("tok", "https://listgents.example/webhooks/twilio/sms", form)
    r = c.post("/webhooks/twilio/sms", data=form, headers={"X-Twilio-Signature": sig})
    assert r.status_code == 200 and "<Response>" in r.text
    assert twilio_signature_ok("tok", "https://listgents.example/webhooks/twilio/sms", form, sig)


def test_stop_blocks_text_replies(tmp_path):
    app, c = make_app(tmp_path)
    sign_in(c, app)
    base = {"To": "+15105550199", "From": "+15105550123"}
    c.post("/webhooks/twilio/sms", data={**base, "Body": "Can I see 1418 Pacific Ave Saturday?", "MessageSid": "a"})
    run_once(app.state.db, app.state.svc)
    c.post("/webhooks/twilio/sms", data={**base, "Body": "STOP", "MessageSid": "b"})
    (row,) = rows(app)
    r = c.post(f"/i/{row.id}/approve", data={"csrf_token": csrf(c), "body": "Sure!"}, follow_redirects=False)
    assert "agreed+to+texts" in r.headers["location"] or "agreed%20to%20texts" in r.headers["location"]
    assert rows(app)[0].status == "pending" and not outbox(app, "reply")
    with app.state.db.session() as s:
        assert [x.status for x in s.scalars(select(Consent).order_by(Consent.id))] == ["granted", "revoked"]


# --- full flow ------------------------------------------------------------------


def test_samples_end_to_end_draft_only(tmp_path):
    app, c = make_app(tmp_path)
    c.post("/dev/simulate/samples")
    assert run_once(app.state.db, app.state.svc) == 6
    statuses = sorted(r.status for r in rows(app))
    assert statuses == ["ignored", "pending", "pending", "pending", "pending", "pending"]
    assert len(outbox(app, "review_alert")) == 5  # one alert text per pending lead
    assert all(m.provider == "dry_run" for m in outbox(app))

    sign_in(c, app)
    maria = next(r for r in rows(app) if r.contact_name == "Maria Gonzalez")
    assert maria.triage["intent"] == "offer_or_negotiation" and maria.llm_mode == "mock"
    r = c.post(f"/i/{maria.id}/approve", data={"csrf_token": csrf(c), "body": "Hi Maria! Saturday at 11 works."},
               follow_redirects=False)
    assert r.headers["location"] == "/inbox?done=sent"
    (reply,) = outbox(app, "reply")
    assert reply.channel == "sms" and reply.to == "510-555-0101" and reply.edited
    assert reply.from_ == "+15105550199"
    with app.state.db.session() as s:  # the reply is logged against Maria in the CRM
        acts = s.scalars(select(ActivityRow).where(ActivityRow.contact_ext_id == "c1")).all()
        assert any("Saturday at 11" in a.data["summary"] for a in acts)


def test_auto_safe_sends_showing_request(tmp_path):
    app, c = make_app(tmp_path)
    with app.state.db.session() as s:
        s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).mode = "auto_safe"
        s.commit()
    c.post("/webhooks/postmark/inbound", json=postmark_payload(SAMPLES["emails"][0]))
    run_once(app.state.db, app.state.svc)
    (row,) = rows(app)
    assert row.status == "sent" and row.decision["action"] == "auto_send"
    (reply,) = outbox(app, "reply")
    assert reply.to == "jordan.ellis@example.com" and "assistant" in reply.body and "still available" in reply.body
    assert not outbox(app, "review_alert")


def test_realtors_cannot_see_each_other(tmp_path):
    app, c = make_app(tmp_path)
    c.post("/webhooks/postmark/inbound", json=postmark_payload(SAMPLES["emails"][0]))
    run_once(app.state.db, app.state.svc)
    (row,) = rows(app)
    sign_in(c, app, "sam@example.com")
    assert c.get(f"/i/{row.id}").status_code == 404
    r = c.post(f"/i/{row.id}/approve", data={"csrf_token": csrf(c), "body": "x"}, follow_redirects=False)
    assert "Not+found" in r.headers["location"] or "Not%20found" in r.headers["location"]
    assert "waiting for you" in c.get("/inbox").text and row.id not in c.get("/inbox").text


def test_old_sign_in_links_land_on_the_login_page(tmp_path):
    app, c = make_app(tmp_path)
    assert c.get("/inbox", follow_redirects=False).headers["location"].startswith("/login")
    assert c.get("/auth?token=anything", follow_redirects=False).headers["location"].startswith("/login")


def test_csrf_and_settings_roundtrip(tmp_path):
    app, c = make_app(tmp_path)
    sign_in(c, app)
    assert c.post("/settings", data={"csrf_token": "bad", "name": "X"}).status_code == 403
    form = {"csrf_token": csrf(c), "name": "Alex R", "mode": "auto_safe", "phone": "(510) 555-0100",
            "crm_kind": "followupboss", "crm_api_key": "fub_secret_1234", "sms_number": "510-555-0199"}
    assert c.post("/settings", data=form, follow_redirects=False).status_code == 303
    page = c.get("/settings").text
    assert "fub_secret_1234" not in page and "1234" in page  # stored encrypted, shown masked
    r = realtor(app, "alex@example.com")
    assert r.mode == "auto_safe" and r.phone == "+15105550100"


def test_briefing_runs_on_mock(tmp_path):
    app, c = make_app(tmp_path)
    sign_in(c, app)
    page = c.post("/briefing", data={"csrf_token": csrf(c, "/briefing"), "preset": "brief"}).text
    assert "Mock briefing" in page and "Linda Park" in page


def test_worker_retries_then_marks_error(tmp_path, monkeypatch):
    app, c = make_app(tmp_path)
    c.post("/webhooks/postmark/inbound", json=postmark_payload(SAMPLES["emails"][0]))

    def boom(*a, **k):
        raise RuntimeError("model down")

    monkeypatch.setattr("listgents.app.service.triage", boom)
    for _ in range(3):
        run_once(app.state.db, app.state.svc)
        with app.state.db.session() as s:  # make the retry due now
            for j in s.scalars(select(Job)):
                j.run_after = j.created_at
            s.commit()
    (row,) = rows(app)
    assert row.status == "error" and "model down" in row.error


# --- live adapters against fake transports ----------------------------------------


def test_postmark_and_twilio_clients(tmp_path):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        if "postmark" in str(req.url):
            return httpx.Response(200, json={"MessageID": "pm-1", "ErrorCode": 0})
        return httpx.Response(201, json={"sid": "SM-1"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert PostmarkClient("tok", http).send(Outgoing("email", "a@b.c", "hi", "s", "me@x.y")) == "pm-1"
    assert TwilioClient("AC1", "tok", http=http).send(Outgoing("sms", "+1510", "hi", from_="+1999")) == "SM-1"
    assert seen[0].headers["X-Postmark-Server-Token"] == "tok"
    assert json.loads(seen[0].content)["To"] == "a@b.c"
    assert "Accounts/AC1/Messages.json" in str(seen[1].url) and b"From=%2B1999" in seen[1].content


def test_outbox_records_provider_failure(tmp_path):
    app, _ = make_app(tmp_path)
    failing = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(422, json={"ErrorCode": 300, "Message": "Invalid From"})))
    ob = Outbox(app.state.cfg, postmark=PostmarkClient("tok", failing))
    with app.state.db.session() as s:
        r = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
        r.email = "alex@riverahomes.co"  # example.com is a demo domain and never reaches a provider
        m = ob.send(s, r, Outgoing("email", "x@vendor.co", "hi"), purpose="reply")
        assert m.status == "failed" and "Invalid From" in m.error and m.provider == "postmark"


def test_followupboss_mapping():
    def handler(req: httpx.Request):
        assert req.headers["X-System"] == "Listgents" and req.headers["Authorization"].startswith("Basic ")
        p = req.url.path
        if p == "/v1/people":
            return httpx.Response(200, json={"people": [{"id": 7, "firstName": "Ann", "lastName": "Ho", "stage": "Active Client",
                                                         "emails": [{"value": "ann@x.com", "isPrimary": True}],
                                                         "phones": [{"value": "510-555-0000"}], "tags": ["Seller"],
                                                         "lastActivity": "2026-11-20T10:00:00Z"}]})
        if p == "/v1/notes":
            return httpx.Response(200, json={"notes": [{"id": 1, "subject": "Call", "body": "Wants a CMA", "created": "2026-11-21T09:00:00Z"}]})
        if p == "/v1/calls":
            return httpx.Response(200, json={"calls": []})
        if p == "/v1/deals":
            return httpx.Response(200, json={"deals": [{"id": 3, "stageName": "Under Contract", "price": 900000, "people": [{"id": 7}]}]})
        return httpx.Response(404)

    fub = FollowUpBossConnector("key", "Listgents", "k", http=httpx.Client(base_url="https://api.followupboss.com/v1",
                                                                         transport=httpx.MockTransport(handler)))
    (ann,) = fub.list_contacts(query="ann")
    assert (ann.name, ann.type, ann.stage, ann.email) == ("Ann Ho", "seller", "active", "ann@x.com")
    assert fub.list_activities(contact_id="7")[0].summary == "Call: Wants a CMA"
    assert fub.list_deals()[0].stage == "under_contract"
    assert fub.list_listings() == []


def test_test_mode_banner_only_in_dev_or_when_email_is_off(tmp_path):
    def page(**over):
        cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/{len(over)}{over.get('resend_api_key','')}.db", **over)
        app = create_app(cfg, start_worker=False)
        return TestClient(app).get("/login").text
    prod = dict(dev_mode=False, app_secret="x" * 40)
    assert "Test mode." in page()  # dev mode: full status for you
    live = page(**prod, resend_api_key="re_x", default_from_email="hello@listgents.com")
    assert "Test mode." not in live and "Email isn't connected" not in live  # texting/FUB off is fine
    assert "Email isn't connected" in page(**prod)


def test_demo_accounts_and_example_addresses_are_never_sent(tmp_path):
    from listgents.app.senders import is_demo_address
    assert is_demo_address("alex@example.com") and is_demo_address("Pat <pat@mail.example.org>")
    assert is_demo_address("v@shop.test") and not is_demo_address("jason@listgents.com")
    assert not is_demo_address("+15105550100") and not is_demo_address("")
    app, _ = make_app(tmp_path)
    calls = []
    ok = httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200, json={"MessageID": "m"})))
    ob = Outbox(app.state.cfg, postmark=PostmarkClient("tok", ok))
    with app.state.db.session() as s:
        alex = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
        # the demo account: nothing it does reaches a provider, to anyone, by email or text
        m = ob.send(s, alex, Outgoing("email", "vendor@realshop.co", "hi"), purpose="quote_request")
        assert m.status == "logged" and m.provider == "dry_run" and "Demo" in m.error
        assert ob.send(s, alex, Outgoing("sms", "+15105550100", "hi"), purpose="alert").status == "logged"
        # a real agent writing to an example address: logged too
        alex.email = "alex@riverahomes.co"
        assert ob.send(s, alex, Outgoing("email", "x@example.com", "hi"), purpose="reply").status == "logged"
        assert ob.send(s, alex, Outgoing("email", "x@vendor.co", "hi"), purpose="reply").status == "sent"
    assert len(calls) == 1
    assert ob.send_system("founder@example.com", "s", "b") == "logged" and len(calls) == 1


def test_new_agents_start_with_every_message_needing_approval(tmp_path):
    from listgents.app import coordinator as co
    from listgents.app.proactive import Prefs
    app, _ = make_app(tmp_path)
    with app.state.db.session() as s:
        r = Realtor(name="New Agent", email="new@agentco.com")
        s.add(r)
        s.flush()
        st = co.settings_for(s, r.id)
        assert not st.auto_send_requests and not st.auto_book
        p = Prefs.of(st)
        assert not p.auto_followups and not p.auto_checkins
