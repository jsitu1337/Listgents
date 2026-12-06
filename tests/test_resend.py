"""Resend: sending, verified From, signed inbound webhook, vendor replies, founder notifications."""

import base64
import json
import time

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from listgents.app import resend_email as rs
from listgents.app import vendor_inbox as vi
from listgents.app.config import AppConfig
from listgents.app.db import MessageOut, PilotRequest, Quote, Realtor, Vendor, VendorMessage
from listgents.app.seed import DEMO_INBOUND_HASH
from listgents.app.senders import Outbox, Outgoing
from listgents.app.web import create_app

SECRET = "whsec_" + base64.b64encode(b"listgents-test-secret-0123456789").decode()
INBOUND = "reply@in.listgents.com"


class FakeResend:
    """Records sends; serves received emails by id."""

    def __init__(self, received=None):
        self.sent, self.received = [], received or {}
        self.http = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer re_test"
        if req.method == "POST" and req.url.path == "/emails":
            body = json.loads(req.content)
            if body["from"].endswith("@unverified.example>") or "unverified.example" in body["from"]:
                return httpx.Response(403, json={"name": "validation_error", "message": "domain not verified"})
            self.sent.append(body)
            return httpx.Response(200, json={"id": f"em_{len(self.sent)}"})
        if req.method == "GET" and req.url.path.startswith("/emails/receiving/"):
            eid = req.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json=self.received[eid]) if eid in self.received else \
                httpx.Response(404, json={"name": "not_found", "message": "no such email"})
        return httpx.Response(404)

    def client(self):
        return rs.ResendClient("re_test", self.http)


def make(tmp_path, fake=None, **over):
    opts = dict(database_url=f"sqlite:///{tmp_path}/r.db", resend_api_key="re_test",
                resend_webhook_secret=SECRET, resend_inbound_address=INBOUND,
                default_from_email="hello@listgents.com")
    cfg = AppConfig(**{**opts, **over})
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    fake = fake or FakeResend()
    app.state.svc.outbox.resend = fake.client()
    return app, TestClient(app), fake


def signed(body: dict, secret=SECRET, ts=None):
    raw = json.dumps(body).encode()
    ts = ts or int(time.time())
    return raw, {"svix-id": "msg_1", "svix-timestamp": str(ts),
                 "svix-signature": rs.sign_webhook(secret, "msg_1", ts, raw), "content-type": "application/json"}


# --- sending --------------------------------------------------------------------------------

def test_client_sends_text_with_reply_to():
    fake = FakeResend()
    eid = fake.client().send(Outgoing("email", "v@x.com", "Hello", "Quote", "hello@listgents.com", "r+1@in.x"))
    assert eid == "em_1"
    assert fake.sent[0] == {"from": "hello@listgents.com", "to": ["v@x.com"], "subject": "Quote",
                            "text": "Hello", "reply_to": "r+1@in.x"}


REAL = "alex@riverahomes.co"  # the seeded demo agent is on example.com, which is never sent to


def real_agent(s):
    alex = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
    alex.email = REAL
    s.flush()
    return alex


def test_outbox_uses_resend_and_sends_from_verified_domain(tmp_path):
    app, c, fake = make(tmp_path)
    ob = app.state.svc.outbox
    with app.state.db.session() as s:
        alex = real_agent(s)
        row = ob.send(s, alex, Outgoing("email", "v@x.com", "hi", "s", from_="alex@gmail.com"), purpose="quote_request")
        assert row.provider == "resend" and row.status == "sent" and row.provider_id == "em_1"
        assert fake.sent[-1]["from"] == "Alex Rivera via Listgents <hello@listgents.com>"
        assert fake.sent[-1]["reply_to"] == REAL
        ob.send(s, alex, Outgoing("email", "v@x.com", "hi", "s", from_="Alex <alex@listgents.com>"), purpose="x")
        assert fake.sent[-1]["from"] == "Alex <alex@listgents.com>"
        # the usual case: no sending address set, so the bare default gets the agent's name
        ob.send(s, alex, Outgoing("email", "v@x.com", "hi", "s"), purpose="quote_request")
        assert fake.sent[-1]["from"] == "Alex Rivera via Listgents <hello@listgents.com>"
        # mail to the agent themself is from Listgents
        ob.send(s, alex, Outgoing("email", REAL, "hi", "s"), purpose="alert")
        assert fake.sent[-1]["from"] == "Listgents <hello@listgents.com>"


def test_send_failure_is_recorded_not_raised(tmp_path):
    app, c, fake = make(tmp_path, default_from_email="hello@unverified.example")
    with app.state.db.session() as s:
        alex = real_agent(s)
        row = app.state.svc.outbox.send(s, alex, Outgoing("email", "v@x.com", "hi", "s"), purpose="x")
    assert row.status == "failed" and "403" in row.error and "not verified" in row.error


def test_password_reset_goes_out_through_resend(tmp_path):
    app, c, fake = make(tmp_path)
    with app.state.db.session() as s:
        real_agent(s)
        s.commit()
    c.post("/forgot", data={"email": REAL})
    assert fake.sent and fake.sent[-1]["to"] == [REAL] and "/set-password?token=" in fake.sent[-1]["text"]
    assert fake.sent[-1]["from"] == "Listgents <hello@listgents.com>"


# --- webhook signature ----------------------------------------------------------------------

def test_verify_webhook_accepts_good_and_rejects_bad():
    raw = b'{"type":"email.received"}'
    ts = int(time.time())
    good = rs.sign_webhook(SECRET, "msg_9", ts, raw)
    h = {"svix-id": "msg_9", "svix-timestamp": str(ts), "svix-signature": f"v1,bogus {good}"}
    assert rs.verify_webhook(SECRET, h, raw)
    assert not rs.verify_webhook(SECRET, h, raw + b" ")  # body changed
    assert not rs.verify_webhook(SECRET, {**h, "svix-id": "msg_10"}, raw)  # id changed
    assert not rs.verify_webhook(SECRET, h, raw, now=ts + 600)  # too old
    assert not rs.verify_webhook("whsec_" + base64.b64encode(b"other").decode(), h, raw)
    assert not rs.verify_webhook(SECRET, {}, raw)


def test_mailbox_hash_from_recipient():
    e = {"to": ["Alex <reply+abc123--q0123456789@in.listgents.com>", "someone@else.com"]}
    assert rs.mailbox_hash(e, INBOUND) == "abc123--q0123456789"
    assert rs.mailbox_hash({"to": ["reply@in.listgents.com"]}, INBOUND) is None
    assert rs.mailbox_hash({"to": ["x@y.com"], "received_for": ["reply+zz@in.listgents.com"]}, INBOUND) == "zz"


# --- inbound ----------------------------------------------------------------------------------

def _vendor_and_quote(app):
    with app.state.db.session() as s:
        q = s.scalar(select(Quote).where(Quote.status.in_(vi.OPEN_QUOTE)))
        v = s.get(Vendor, q.vendor_id)
        return v.email, v.id, q.id


def test_webhook_fetches_email_and_routes_vendor_reply(tmp_path):
    fake = FakeResend()
    app, c, _ = make(tmp_path, fake)
    v_email, v_id, q_id = _vendor_and_quote(app)
    tagged = f"reply+{vi.reply_tag(DEMO_INBOUND_HASH, q_id)}@in.listgents.com"
    fake.received["em_in_1"] = {
        "object": "email", "id": "em_in_1", "to": [tagged], "from": v_email,
        "created_at": "2026-12-04T19:00:00.000Z", "subject": "Re: Quote request",
        "text": "Sure, $1,450 and I can start Monday.\n\nOn Tue, Alex wrote:\n> Could you quote...",
        "html": None, "headers": {"from": f"Vendor <{v_email}>"}, "reply_to": [],
        "message_id": "<abc@mail.vendor>", "attachments": []}
    raw, h = signed({"type": "email.received", "created_at": "2026-12-04T19:00:01Z",
                     "data": {"email_id": "em_in_1", "from": v_email, "to": [tagged], "subject": "Re: Quote request"}})
    r = c.post("/webhooks/resend", content=raw, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "vendor_reply"
    with app.state.db.session() as s:
        vm = s.scalar(select(VendorMessage).where(VendorMessage.vendor_id == v_id, VendorMessage.body.contains("1,450")))
        assert vm is not None and "Alex wrote" not in vm.body and vm.ref_hint == q_id[:10]  # quoted history stripped
    # Resend retries the same event: stored once
    raw2, h2 = signed({"type": "email.received", "data": {"email_id": "em_in_1"}})
    assert c.post("/webhooks/resend", content=raw2, headers=h2).json()["status"] == "duplicate"


def test_webhook_rejects_unsigned_and_ignores_other_events(tmp_path):
    app, c, fake = make(tmp_path)
    raw, h = signed({"type": "email.received", "data": {"email_id": "x"}})
    assert c.post("/webhooks/resend", content=raw, headers={**h, "svix-signature": "v1,AAAA"}).status_code == 401
    raw, h = signed({"type": "email.delivered", "data": {}})
    assert c.post("/webhooks/resend", content=raw, headers=h).json()["status"] == "ignored"


def test_webhook_fetch_failure_asks_resend_to_retry(tmp_path):
    app, c, fake = make(tmp_path)
    raw, h = signed({"type": "email.received", "data": {"email_id": "missing"}})
    assert c.post("/webhooks/resend", content=raw, headers=h).status_code == 502


def test_webhook_requires_secret_in_production(tmp_path):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/p.db", dev_mode=False, app_secret="x" * 40,
                    resend_api_key="re_test", default_from_email="hello@listgents.com")
    app = create_app(cfg, start_worker=False)
    raw = json.dumps({"type": "email.received", "data": {"email_id": "x"}}).encode()
    assert TestClient(app).post("/webhooks/resend", content=raw).status_code == 401


def test_reply_address_uses_resend_inbound(tmp_path):
    app, c, fake = make(tmp_path)
    v_email, v_id, q_id = _vendor_and_quote(app)
    with app.state.db.session() as s:
        alex = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
        addr = vi.reply_address(s, app.state.cfg, alex.id, q_id)
    assert addr == f"reply+{DEMO_INBOUND_HASH}--q{q_id[:10]}@in.listgents.com"


# --- founder notifications ----------------------------------------------------------------------

def test_pilot_request_emails_the_founder_once(tmp_path):
    app, c, fake = make(tmp_path, notify_email="jason@listgents.com")
    c.post("/pilot", data={"name": "Pat Agent", "email": "pat@example.com", "brokerage": "Bayside"})
    c.post("/pilot", data={"name": "Pat Agent", "email": "pat@example.com", "city": "Fremont"})  # update, no 2nd email
    notes = [m for m in fake.sent if m["to"] == ["jason@listgents.com"]]
    assert len(notes) == 1 and "Pat Agent" in notes[0]["subject"] and "Bayside" in notes[0]["text"]
    assert notes[0]["from"] == "Listgents <hello@listgents.com>"


def test_new_account_gets_a_reply_code_so_vendor_emails_route_back(tmp_path):
    """Accounts created outside the demo seed had no email_inbound code, so vendor replies went to the
    agent's own inbox instead of Listgents."""
    from listgents.app.db import Channel
    app, c, fake = make(tmp_path)
    v_email, v_id, q_id = _vendor_and_quote(app)
    with app.state.db.session() as s:
        alex = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
        for ch in s.scalars(select(Channel).where(Channel.realtor_id == alex.id, Channel.kind == "email_inbound")):
            s.delete(ch)
        s.commit()
        addr = vi.reply_address(s, app.state.cfg, alex.id, q_id)
        s.commit()
        code = s.scalar(select(Channel.value).where(Channel.realtor_id == alex.id, Channel.kind == "email_inbound"))
        assert code and addr == f"reply+{code}--q{q_id[:10]}@in.listgents.com"
        assert vi.reply_address(s, app.state.cfg, alex.id, q_id) == addr  # stable
    # and a vendor reply to that address lands on Alex's account
    fake.received["em_in_new"] = {"id": "em_in_new", "to": [addr], "from": v_email, "subject": "Re: quote",
                                  "text": "$700, Friday works", "headers": {}, "reply_to": [],
                                  "message_id": "<new@vendor>", "created_at": "2026-12-05T01:00:00Z"}
    raw, h = signed({"type": "email.received", "data": {"email_id": "em_in_new"}})
    assert c.post("/webhooks/resend", content=raw, headers=h).json()["status"] == "vendor_reply"
