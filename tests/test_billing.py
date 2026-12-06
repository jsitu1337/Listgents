"""Pay per listing: first listing free, Stripe Checkout for the next ones, webhook, refunds, comps, exemptions."""

import json
import re
import sys
from datetime import timedelta
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY  # noqa: E402

from listgents.app import account as acct  # noqa: E402
from listgents.app import billing as bl  # noqa: E402
from listgents.app import passwords as pw  # noqa: E402
from listgents.app.config import AppConfig  # noqa: E402
from listgents.app.db import CoordListing, ListingCredit, Realtor, now  # noqa: E402
from listgents.app.web import create_app  # noqa: E402

WHSEC = "whsec_test"


class FakeStripe:
    def __init__(self):
        self.sessions, self.created = {}, []
        self.customers = {"cus_1": {"id": "cus_1", "invoice_settings": {"default_payment_method": None}}}
        self.pms = {}  # pm id -> payment method
        self.intents = {}  # setup intents
        self.posts = []
        self.http = httpx.Client(transport=httpx.MockTransport(self.handle))

    def paid(self, sid, rid, pi="pi_1", status="paid"):
        self.sessions[sid] = {"id": sid, "object": "checkout.session", "mode": "payment", "client_reference_id": rid,
                              "metadata": {"realtor_id": rid}, "payment_status": status, "amount_total": 14900,
                              "currency": "usd", "customer": "cus_1",
                              "payment_intent": {"id": pi, "latest_charge": {"receipt_url": "https://pay.stripe.com/r/1"}},
                              "invoice": {"hosted_invoice_url": "https://invoice.stripe.com/i/1"}}
        return self.sessions[sid]

    def card(self, pm, customer="cus_1", last4="4242", brand="visa"):
        self.pms[pm] = {"id": pm, "customer": customer,
                        "card": {"brand": brand, "last4": last4, "exp_month": 4, "exp_year": 2031}}

    def handle(self, req):
        assert req.headers["authorization"].startswith("Basic ")
        path = req.url.path
        if path == "/v1/prices/price_listing":
            return httpx.Response(200, json={"id": "price_listing", "type": "one_time", "unit_amount": 14900,
                                             "currency": "usd"})
        if path == "/v1/checkout/sessions" and req.method == "POST":
            form = dict(httpx.QueryParams(req.content.decode()))
            self.created.append(form)
            if form.get("ui_mode") == "embedded_page":
                return httpx.Response(200, json={"id": "cs_pop", "client_secret": "cs_pop_secret_x", "url": None})
            return httpx.Response(200, json={"id": "cs_new", "url": "https://checkout.stripe.com/c/pay/cs_new"})
        m = re.match(r"/v1/checkout/sessions/(cs_\w+)", path)
        if m and m.group(1) in self.sessions:
            return httpx.Response(200, json=self.sessions[m.group(1)])
        form = dict(httpx.QueryParams(req.content.decode())) if req.method == "POST" else {}
        if req.method == "POST":
            self.posts.append((path, form))
        if path == "/v1/customers" and req.method == "POST":
            self.customers["cus_new"] = {"id": "cus_new", "email": form.get("email"),
                                         "invoice_settings": {"default_payment_method": None}}
            return httpx.Response(200, json=self.customers["cus_new"])
        m = re.match(r"/v1/customers/(cus_\w+)(/payment_methods)?$", path)
        if m and m.group(1) in self.customers:
            cust = self.customers[m.group(1)]
            if m.group(2):
                return httpx.Response(200, json={"data": [p for p in self.pms.values() if p["customer"] == cust["id"]]})
            if req.method == "POST" and "invoice_settings[default_payment_method]" in form:
                cust["invoice_settings"]["default_payment_method"] = form["invoice_settings[default_payment_method]"]
            return httpx.Response(200, json=cust)
        m = re.match(r"/v1/payment_methods/(pm_\w+)(/detach)?$", path)
        if m and m.group(1) in self.pms:
            if m.group(2):
                self.pms[m.group(1)]["customer"] = None
            return httpx.Response(200, json=self.pms[m.group(1)])
        if path == "/v1/setup_intents" and req.method == "POST":
            sid = f"seti_{len(self.intents) + 1}"
            self.intents[sid] = {"id": sid, "client_secret": f"{sid}_secret_x", "customer": form.get("customer"),
                                 "status": "requires_payment_method", "payment_method": None}
            return httpx.Response(200, json=self.intents[sid])
        m = re.match(r"/v1/setup_intents/(seti_\w+)$", path)
        if m and m.group(1) in self.intents:
            return httpx.Response(200, json=self.intents[m.group(1)])
        if path == "/v1/invoices":
            return httpx.Response(200, json={"data": [
                {"id": "in_1", "number": "LG-0001", "hosted_invoice_url": "https://invoice.stripe.com/i/1",
                 "invoice_pdf": "https://pay.stripe.com/invoice/in_1/pdf"}]})
        return httpx.Response(404, json={"error": {"message": "No such thing"}})


def setup(tmp_path, billing=True):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/t.db", notify_email="jason@listgents.com",
                    app_base_url="http://testserver")
    if billing:
        cfg.stripe_secret_key, cfg.stripe_webhook_secret, cfg.stripe_price_id = "sk_test_1", WHSEC, "price_listing"
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    fake = FakeStripe()
    app.state.stripe.http = fake.http
    with app.state.db.session() as s:
        dana = Realtor(name="Dana Cole", email="dana@realty.test", onboarded_at=now())
        s.add(dana)
        s.flush()
        acct.accept_terms(s, dana, "test")
        pw.set_password(s, dana, "agent-password-1")
        s.commit()
        rid = dana.id
    c = TestClient(app)
    c.post("/login", data={"email": "dana@realty.test", "password": "agent-password-1"})
    return app, c, fake, rid


def tok(c, path):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get(path).text).group(1)


def new_listing(c, address, save="build_ok"):
    """Build a listing's plan. build_ok = the agent confirmed the charge in the dialog."""
    t = tok(c, "/account")
    return c.post("/listings/new", data={"csrf_token": t, "address": address, "city": "Alameda", "scope": ["paint"],
                                         "target_live": (TODAY + timedelta(days=30)).isoformat(), "save": save},
                  follow_redirects=False)


def count(app, rid, model=CoordListing):
    """Listings with a plan (drafts don't count), or rows of another model."""
    with app.state.db.session() as s:
        q = select(model).where(model.realtor_id == rid)
        if model is CoordListing:
            q = q.where(CoordListing.stage != "draft")
        return len(s.scalars(q).all())


def blocked(c) -> bool:
    """Building another plan needs a payment (the form still opens, for drafts)."""
    return "charged at checkout" in c.get("/listings/new").text


def hook(c, event, secret=WHSEC):
    body = json.dumps(event).encode()
    return c.post("/webhooks/stripe", content=body, headers={"stripe-signature": bl.sign_webhook(secret, body),
                                                              "content-type": "application/json"})


def test_billing_off_means_unlimited(tmp_path):
    app, c, _, rid = setup(tmp_path, billing=False)
    for a in ("1 A St", "2 B St", "3 C St"):
        assert "/listings/" in new_listing(c, a).headers["location"]
    assert count(app, rid) == 3 and "free pilot" in c.get("/account/billing").text


def test_first_free_then_pay_then_credit_used(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    page = c.get("/listings/new").text
    assert "Building the plan for this one is free" in page and not blocked(c)
    assert new_listing(c, "1 First St").headers["location"].startswith("/listings/")
    # second: paywall, and a direct POST can't get around it: what they typed is kept as a draft
    assert blocked(c)
    page = c.get("/billing/new-listing").text
    assert "$149" in page and "Pay $149 and add the listing" in page
    r = new_listing(c, "2 Second St")
    draft = r.headers["location"].split("draft=")[1]
    assert r.headers["location"] == f"/billing/new-listing?draft={draft}" and count(app, rid) == 1
    assert "Build the plan for 2 Second St" in c.get(r.headers["location"]).text
    # checkout, carrying the draft through Stripe
    r = c.post("/billing/checkout", data={"csrf_token": tok(c, "/billing/new-listing"), "draft": draft},
               follow_redirects=False)
    assert r.headers["location"] == "https://checkout.stripe.com/c/pay/cs_new"
    sent = fake.created[0]
    assert sent["client_reference_id"] == rid and sent["line_items[0][price]"] == "price_listing"
    assert sent["customer_email"] == "dana@realty.test" and sent["mode"] == "payment"
    assert "{CHECKOUT_SESSION_ID}" in sent["success_url"] and f"draft={draft}" in sent["success_url"]
    # back from Stripe, to the draft
    fake.paid("cs_one", rid)
    r = c.get(f"/billing/done?session_id=cs_one&draft={draft}", follow_redirects=False)
    assert r.headers["location"] == f"/listings/new?draft={draft}&paid=1"
    page = c.get(r.headers["location"]).text
    assert "Payment received" in page and "Building the plan uses your paid listing credit ($149)" in page
    assert "Build the plan below" in page and '"address": "2 Second St"' in page
    assert 'value="build_ok" id="build-btn"' in page and "id=\"charge-dlg\"" not in page  # just paid: no second prompt
    # the webhook for the same payment doesn't add a second credit
    assert hook(c, {"type": "checkout.session.completed", "data": {"object": fake.sessions["cs_one"]}}).status_code == 200
    assert count(app, rid, ListingCredit) == 1
    with app.state.db.session() as s:
        assert s.get(Realtor, rid).stripe_customer_id == "cus_1"
    r = c.post("/listings/new", data={"csrf_token": tok(c, "/account"), "draft_id": draft, "address": "2 Second St",
                                      "city": "Alameda", "scope": ["paint"], "save": "build_ok"}, follow_redirects=False)
    assert r.headers["location"] == f"/listings/{draft}?created=1" and count(app, rid) == 2
    assert blocked(c)
    billing = c.get("/account/billing").text
    assert "$149.00" in billing and "used" in billing and "https://pay.stripe.com/invoice/in_1/pdf" in billing
    # next checkout reuses the Stripe customer
    c.post("/billing/checkout", data={"csrf_token": tok(c, "/account")}, follow_redirects=False)
    assert fake.created[-1]["customer"] == "cus_1" and "customer_email" not in fake.created[-1]


def test_webhook_signature_refund_and_pending(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    new_listing(c, "1 First St")
    ev = {"type": "checkout.session.completed", "data": {"object": fake.paid("cs_two", rid, pi="pi_2")}}
    assert hook(c, ev, secret="whsec_wrong").status_code == 400
    assert hook(c, ev).status_code == 200
    assert not blocked(c)  # credit from the webhook alone
    hook(c, {"type": "charge.refunded", "data": {"object": {"payment_intent": "pi_2", "refunded": True}}})
    assert blocked(c)
    assert "Refunded" in c.get("/account/billing").text
    # a bank payment still processing
    fake.paid("cs_slow", rid, pi="pi_3", status="unpaid")
    r = c.get("/billing/done?session_id=cs_slow")
    assert "processing" in r.text and blocked(c)
    hook(c, {"type": "checkout.session.async_payment_succeeded",
             "data": {"object": fake.paid("cs_slow", rid, pi="pi_3")}})
    assert not blocked(c)


def test_someone_elses_session_and_terms_gate(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    new_listing(c, "1 First St")
    fake.paid("cs_other", "someone-else")
    assert c.get("/billing/done?session_id=cs_other", follow_redirects=False).status_code == 404
    with app.state.db.session() as s:
        s.get(Realtor, rid).terms_version = "2026-12-03"
        s.commit()
    assert "Accept the updated terms" in c.get("/billing/new-listing").text
    r = c.post("/billing/checkout", data={"csrf_token": tok(c, "/account")}, follow_redirects=False)
    assert r.headers["location"].startswith("/account/legal")


def test_no_comping_and_exemptions(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    new_listing(c, "1 First St")
    with app.state.db.session() as s:
        boss = Realtor(name="Jason Situ", email="jason@listgents.com", onboarded_at=now())
        s.add(boss)
        s.flush()
        acct.accept_terms(s, boss, "test")
        pw.set_password(s, boss, "boss-password-1")
        s.commit()
    b = TestClient(app)
    b.post("/login", data={"email": "jason@listgents.com", "password": "boss-password-1"})
    page = b.get("/admin").text
    assert "All accounts" in page and "Comp a listing" not in page  # comping listings is gone
    assert 'class="acts"' in page, page[page.find('All accounts'):page.find('All accounts') + 1500]
    assert b.post(f"/admin/agents/{rid}/comp", data={"csrf_token": tok(b, "/admin")}).status_code in (404, 405)
    # admins and demo accounts never hit the paywall
    for addr in ("A1 St", "A2 St"):
        assert new_listing(b, addr).headers["location"].startswith("/listings/")
    with app.state.db.session() as s:
        alex = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
        assert bl.allowance(s, app.state.cfg, app.state.stripe, alex).can_create


def test_signature_helper():
    body = b'{"a":1}'
    h = bl.sign_webhook("s", body, at=1000)
    assert bl.verify_webhook("s", h, body, at=1100)
    assert not bl.verify_webhook("s", h, body, at=2000)  # too old
    assert not bl.verify_webhook("s", h, b'{"a":2}', at=1100)
    assert bl.Price(14900, "usd").label == "$149" and bl.Price(9950, "usd").label == "$99.50"


def test_refund_request_and_admin_refund(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    refunds = []
    orig = fake.handle

    def handle(req):
        if req.url.path == "/v1/refunds":
            refunds.append(dict(httpx.QueryParams(req.content.decode())))
            return httpx.Response(200, json={"id": "re_1", "status": "succeeded"})
        return orig(req)

    fake.http = httpx.Client(transport=httpx.MockTransport(handle))
    app.state.stripe.http = fake.http
    new_listing(c, "1 First St")
    fake.paid("cs_one", rid, pi="pi_9")
    c.get("/billing/done?session_id=cs_one")
    r = new_listing(c, "2 Paid St")
    lid = r.headers["location"].split("/")[2].split("?")[0]
    page = c.get("/account/billing").text
    assert "Request a refund" in page
    with app.state.db.session() as s:
        cid = s.scalar(select(ListingCredit).where(ListingCredit.realtor_id == rid)).id
    r = c.post(f"/account/billing/{cid}/refund", data={"csrf_token": tok(c, "/account"), "reason": "Seller backed out"})
    assert "Refund requested" in r.text and "Request a refund" not in r.text
    # a second request isn't allowed
    r = c.post(f"/account/billing/{cid}/refund", data={"csrf_token": tok(c, "/account")})
    assert "can&#39;t be refunded" in r.text or "can't be refunded" in r.text
    # admin sees it and refunds through Stripe
    with app.state.db.session() as s:
        boss = Realtor(name="Jason Situ", email="jason@listgents.com", onboarded_at=now())
        s.add(boss)
        s.flush()
        acct.accept_terms(s, boss, "t")
        pw.set_password(s, boss, "boss-password-1")
        s.commit()
    b = TestClient(app)
    b.post("/login", data={"email": "jason@listgents.com", "password": "boss-password-1"})
    adm = b.get("/admin").text
    assert "Refund requests" in adm and "Seller backed out" in adm and "2 Paid St" in adm
    r = b.post(f"/admin/refunds/{cid}/refund", data={"csrf_token": tok(b, "/admin")})
    assert "Refunded $149.00 to Dana Cole" in r.text and "Refund requests" not in r.text
    assert refunds == [{"payment_intent": "pi_9", "reason": "requested_by_customer", "metadata[credit_id]": cid}]
    with app.state.db.session() as s:
        cr = s.get(ListingCredit, cid)
        assert cr.status == "refunded" and s.get(CoordListing, lid).paused_at is not None
    # Stripe's own webhook for that refund changes nothing more
    hook(c, {"type": "charge.refunded", "data": {"object": {"payment_intent": "pi_9", "refunded": True}}})
    assert "Refunded" in c.get("/account/billing").text


def test_refund_window_and_decline(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    new_listing(c, "1 First St")
    fake.paid("cs_one", rid, pi="pi_8")
    c.get("/billing/done?session_id=cs_one")
    lid = new_listing(c, "2 Paid St").headers["location"].split("/")[2].split("?")[0]
    with app.state.db.session() as s:
        cr = s.scalar(select(ListingCredit).where(ListingCredit.realtor_id == rid))
        cid = cr.paid_at, cr.id
        cr.paid_at = now() - timedelta(days=7, minutes=1)  # 7 days after paying: the offer is gone
        s.commit()
    page = c.get("/account/billing").text
    assert "Request a refund" not in page and f"/account/billing/{cid[1]}/refund" not in page
    r = c.post(f"/account/billing/{cid[1]}/refund", data={"csrf_token": tok(c, "/account")})
    with app.state.db.session() as s:
        assert s.get(ListingCredit, cid[1]).refund_status is None  # a direct POST is refused too
        s.get(ListingCredit, cid[1]).paid_at = now() - timedelta(days=6, hours=23)
        s.get(CoordListing, lid).created_at = now() - timedelta(days=1)
        s.commit()
    assert "Request a refund" in c.get("/account/billing").text
    cid = cid[1]
    c.post(f"/account/billing/{cid}/refund", data={"csrf_token": tok(c, "/account")})
    with app.state.db.session() as s:
        boss = Realtor(name="Jason Situ", email="jason@listgents.com", onboarded_at=now())
        s.add(boss)
        s.flush()
        acct.accept_terms(s, boss, "t")
        pw.set_password(s, boss, "boss-password-1")
        s.commit()
    b = TestClient(app)
    b.post("/login", data={"email": "jason@listgents.com", "password": "boss-password-1"})
    r = b.post(f"/admin/refunds/{cid}/decline", data={"csrf_token": tok(b, "/admin")})
    assert "Declined" in r.text
    with app.state.db.session() as s:
        assert s.get(ListingCredit, cid).status == "paid"


def test_a_paid_listing_asks_before_building(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    page = c.get("/listings/new").text
    assert "id=\"charge-dlg\"" not in page and "This is a paid listing" not in page  # the free one: no prompt
    new_listing(c, "1 First St", save="build")
    page = c.get("/listings/new").text
    assert "This is a paid listing" in page and "one-time $149 payment, charged at checkout" in page
    assert "Build the plan · $149" in page and "This listing is $149" in page and "Continue to payment" in page
    assert "Request a refund from Plan and billing within 7 days" in page
    # clicking Build without confirming (no JS, or a direct POST): kept as a draft, asked to confirm
    r = new_listing(c, "2 Ask St", save="build")
    did = r.headers["location"].split("draft=")[1].split("&")[0]
    assert r.headers["location"] == f"/listings/new?draft={did}&confirm=1" and count(app, rid) == 1
    page = c.get(r.headers["location"]).text
    assert '<dialog id="charge-dlg" class="charge-dlg" aria-labelledby="charge-title" open>' in page
    # confirmed: on to payment, nothing built yet
    r = c.post("/listings/new", data={"csrf_token": tok(c, "/account"), "draft_id": did, "address": "2 Ask St",
                                      "scope": ["paint"], "save": "build_ok"}, follow_redirects=False)
    assert r.headers["location"] == f"/billing/new-listing?draft={did}" and count(app, rid) == 1
    # with a paid credit on hand the prompt says it uses the credit
    fake.paid("cs_c", rid)
    c.get("/billing/done?session_id=cs_c")
    page = c.get(f"/listings/new?draft={did}").text
    assert "Use a paid listing credit?" in page and "Use a credit and build the plan" in page
    r = c.post("/listings/new", data={"csrf_token": tok(c, "/account"), "draft_id": did, "address": "2 Ask St",
                                      "scope": ["paint"], "save": "build"}, follow_redirects=False)
    assert "confirm=1" in r.headers["location"] and count(app, rid) == 1
    r = c.post("/listings/new", data={"csrf_token": tok(c, "/account"), "draft_id": did, "address": "2 Ask St",
                                      "scope": ["paint"], "save": "build_ok"}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/listings/{did}?created=1") and count(app, rid) == 2


def test_cards_on_file_and_invoices(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    page = c.get("/account/billing").text
    assert "Payment method" in page and "No card on file" in page and "No invoices yet" in page
    # add a card: a customer is created, then Stripe's setup page
    r = c.post("/account/billing/cards/add", data={"csrf_token": tok(c, "/account/billing")}, follow_redirects=False)
    assert r.headers["location"] == "https://checkout.stripe.com/c/pay/cs_new"
    sent = fake.created[-1]
    assert sent["mode"] == "setup" and sent["customer"] == "cus_new" and "cards/done" in sent["success_url"]
    assert sent["allowed_payment_method_types[0]"] == "card" and "payment_method_types[0]" not in sent
    assert sent["managed_payments[enabled]"] == "false"
    with app.state.db.session() as s:
        assert s.get(Realtor, rid).stripe_customer_id == "cus_new"
    # back from Stripe: the card becomes the default
    fake.card("pm_a", "cus_new", "0611")
    fake.sessions["cs_setup"] = {"id": "cs_setup", "mode": "setup", "customer": "cus_new",
                                 "setup_intent": {"status": "succeeded", "payment_method": "pm_a"}}
    r = c.get("/account/billing/cards/done?session_id=cs_setup")
    assert "Card saved and set as your default." in r.text
    assert fake.customers["cus_new"]["invoice_settings"]["default_payment_method"] == "pm_a"
    assert ("/v1/payment_methods/pm_a", {"allow_redisplay": "always"}) in fake.posts
    page = c.get("/account/billing").text
    assert "Visa" in page and "•••• 0611" in page and "Expires 04/2031" in page and ">Default<" in page
    # a backup card: make it the default, then remove the old one
    fake.card("pm_b", "cus_new", "4444", "mastercard")
    t = tok(c, "/account/billing")
    assert "Default card updated." in c.post("/account/billing/cards/pm_b/default", data={"csrf_token": t}).text
    assert fake.customers["cus_new"]["invoice_settings"]["default_payment_method"] == "pm_b"
    assert "Card removed." in c.post("/account/billing/cards/pm_a/remove", data={"csrf_token": t}).text
    assert fake.pms["pm_a"]["customer"] is None
    # someone else's card can't be touched
    fake.card("pm_x", "cus_other")
    r = c.post("/account/billing/cards/pm_x/remove", data={"csrf_token": t})
    assert "isn&#39;t on your account" in r.text and fake.pms["pm_x"]["customer"] == "cus_other"
    assert c.post("/account/billing/cards/bad id/remove", data={"csrf_token": t}).status_code == 404
    # checkout offers to save the card once there's a customer
    c.post("/billing/checkout", data={"csrf_token": t}, follow_redirects=False)
    assert fake.created[-1]["saved_payment_method_options[payment_method_save]"] == "enabled"


def test_invoices_table_links_the_pdf(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    fake.paid("cs_one", rid)
    c.get("/billing/done?session_id=cs_one")
    page = c.get("/account/billing").text
    assert "LG-0001" in page and "https://pay.stripe.com/invoice/in_1/pdf" in page and "Download PDF" in page
    assert "$149.00" in page and ">Paid<" in page and "not used yet" in page


def test_a_stripe_error_on_add_card_shows_in_the_cards_section(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    real = fake.handle

    def refuse(req):
        if req.url.path == "/v1/checkout/sessions":
            return httpx.Response(400, json={"error": {"message": "The parameter is no longer supported."}})
        return real(req)
    fake.http._transport = httpx.MockTransport(refuse)
    r = c.post("/account/billing/cards/add", data={"csrf_token": tok(c, "/account/billing")}, follow_redirects=False)
    assert r.headers["location"].startswith("/account/billing?card_error=") and r.headers["location"].endswith("#cards")
    page = c.get(r.headers["location"]).text
    cards = page[page.index('id="cards"'):page.index('id="invoices"')]
    assert "The parameter is no longer supported." in cards


def test_add_card_in_our_own_form(tmp_path):
    app, c, fake, rid = setup(tmp_path)
    assert 'id="card-dlg"' not in c.get("/account/billing").text  # no publishable key: Stripe's own page instead
    app.state.cfg.stripe_publishable_key = "pk_test_123"
    page = c.get("/account/billing").text
    assert 'id="card-dlg"' in page and '"pk_test_123"' in page and "js.stripe.com/v3" in page
    assert "Add payment method" in page and "Set as default payment method" in page
    assert "wallets: {link: 'never', applePay: 'never', googlePay: 'never'}" in page
    assert 'id="card-default" checked' in page  # no cards yet: the first one is the default
    t = tok(c, "/account/billing")
    r = c.post("/account/billing/cards/setup", data={"csrf_token": t}).json()
    assert r["ok"] and r["client_secret"] == "seti_1_secret_x" and r["return_url"].endswith("/account/billing/cards/return")
    path, sent = [p for p in fake.posts if p[0] == "/v1/setup_intents"][-1]
    assert sent["customer"] == "cus_new" and sent["allowed_payment_method_types[0]"] == "card"
    assert "automatic_payment_methods[enabled]" not in sent
    assert "payment_method_types[0]" not in sent
    # confirmed in the browser: the first card becomes the default even unticked
    fake.card("pm_f", "cus_new", "0611")
    fake.intents["seti_1"].update(status="succeeded", payment_method="pm_f")
    r = c.post("/account/billing/cards/setup/done", data={"csrf_token": t, "setup_intent": "seti_1"}).json()
    assert r["ok"] and fake.customers["cus_new"]["invoice_settings"]["default_payment_method"] == "pm_f"
    assert "Card added." in c.get(r["go"]).text
    assert 'id="card-default" checked' not in c.get("/account/billing").text  # a card on file: unticked
    # a second card, not the default
    fake.card("pm_g", "cus_new", "4444", "mastercard")
    fake.intents["seti_2"] = {"id": "seti_2", "customer": "cus_new", "status": "succeeded", "payment_method": "pm_g"}
    assert c.post("/account/billing/cards/setup/done", data={"csrf_token": t, "setup_intent": "seti_2"}).json()["ok"]
    assert fake.customers["cus_new"]["invoice_settings"]["default_payment_method"] == "pm_f"
    # ...and one that asked to be the default, coming back from a redirect
    fake.card("pm_h", "cus_new", "1111")
    fake.intents["seti_3"] = {"id": "seti_3", "customer": "cus_new", "status": "succeeded", "payment_method": "pm_h"}
    r = c.get("/account/billing/cards/return?setup_intent=seti_3&make_default=1")
    assert "It&#39;s your default now." in r.text
    assert fake.customers["cus_new"]["invoice_settings"]["default_payment_method"] == "pm_h"
    # someone else's, or unfinished, is refused
    fake.intents["seti_x"] = {"id": "seti_x", "customer": "cus_other", "status": "succeeded", "payment_method": "pm_x"}
    fake.intents["seti_y"] = {"id": "seti_y", "customer": "cus_new", "status": "requires_payment_method",
                              "payment_method": None}
    for sid in ("seti_x", "seti_y", "bad id"):
        r = c.post("/account/billing/cards/setup/done", data={"csrf_token": t, "setup_intent": sid})
        assert r.status_code == 400 and not r.json()["ok"]
    assert c.post("/account/billing/cards/setup", data={"csrf_token": "bad"}).status_code in (400, 403)


def test_unused_credit_is_refundable_for_7_days_after_paying(tmp_path):
    from listgents.app import billing as bl

    app, c, fake, rid = setup(tmp_path)
    new_listing(c, "1 First St")
    fake.paid("cs_two", rid, pi="pi_9")
    c.get("/billing/done?session_id=cs_two")  # paid, not used for a listing yet
    with app.state.db.session() as s:
        cr = s.scalar(select(ListingCredit).where(ListingCredit.realtor_id == rid))
        assert cr.listing_id is None and bl.refund_deadline(s, cr) == cr.paid_at + timedelta(days=7)
        assert bl.can_request_refund(s, cr)
        cr.paid_at = now() - timedelta(days=8)
        assert not bl.can_request_refund(s, cr)
