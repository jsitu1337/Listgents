"""Vendor replies: routing from the webhooks, matching to quotes, reading, applying, review."""

import re
from urllib.parse import unquote
from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from real_agent.app import coordinator as co
from real_agent.app import vendor_inbox as vi
from real_agent.app.config import AppConfig
from real_agent.app.db import (
    Action, CoordListing, CoordTask, Database, InquiryRow, Job, Quote, Realtor, Vendor, VendorMessage,
)
from real_agent.app.ingest import ingest_postmark, ingest_twilio
from real_agent.app.seed import DEMO_INBOUND_HASH, DEMO_SMS_NUMBER, seed_demo
from real_agent.app.service import Services
from real_agent.app.web import create_app

TODAY = date.today()


def setup(**cfg):
    database = Database("sqlite://")
    database.create_all()
    s = database.session()
    alex = seed_demo(s)
    svc = Services.from_config(AppConfig(database_url="sqlite://", **cfg))
    return s, alex, svc


def vendor(s, company):
    return s.scalar(select(Vendor).where(Vendor.company == company))


def new_job(s, alex, svc, scope, target_days=40, key=None):
    l = co.create_listing(s, alex, address="12 Bay St", target_live=TODAY + timedelta(days=target_days),
                          prep_start=TODAY, scope=scope, today=TODAY, draft_requests=False)
    t = s.scalar(select(CoordTask).where(CoordTask.listing_id == l.id, CoordTask.key == (key or next(iter(scope)))))
    for a in co.draft_quote_requests(s, alex, t, TODAY):
        co.approve_action(s, svc, alex, a)
    s.commit()
    return l, t


def email_from(s, v, text, tag=None, subject="Re: Quote request"):
    q = s.scalar(select(Quote).where(Quote.vendor_id == v.id, Quote.status.in_(vi.OPEN_QUOTE)).order_by(Quote.requested_at.desc()))
    mailbox = vi.reply_tag(DEMO_INBOUND_HASH, q.id) if tag == "auto" else (tag or DEMO_INBOUND_HASH)
    return ingest_postmark(s, {"From": v.email, "FromFull": {"Email": v.email}, "Subject": subject,
                               "TextBody": text, "MailboxHash": mailbox, "MessageID": f"m-{text[:20]}-{v.id}"})


def run(s, svc, r):
    assert r.status == "vendor_reply", r.status
    return vi.process_vendor_reply(s, svc, r.vendor_message_id, TODAY)


def test_vendor_email_is_routed_as_reply_not_lead():
    s, alex, svc = setup()
    r = email_from(s, vendor(s, "Ortega Painting"), "Thanks, will send numbers soon.")
    assert r.status == "vendor_reply"
    assert s.scalars(select(InquiryRow)).all() == []
    assert s.scalar(select(Job).where(Job.kind == "process_vendor_reply")) is not None
    lead = ingest_postmark(s, {"From": "buyer@example.com", "Subject": "Tour?", "TextBody": "Can I see it?",
                               "MailboxHash": DEMO_INBOUND_HASH, "MessageID": "lead1"})
    assert lead.status == "created"


def test_quoted_history_is_stripped():
    body = "Sure, $400.\n\nOn Tue, Dec 1, 2026 at 9:00 AM Alex <alex@example.com> wrote:\n> Could you quote..."
    assert vi.strip_quoted(body) == "Sure, $400."


def test_clear_price_is_recorded_and_auto_book_runs():
    s, alex, svc = setup()
    l, t = new_job(s, alex, svc, {"landscaping"})  # Greenline is the only landscaper
    vm = run(s, svc, email_from(s, vendor(s, "Greenline Yards"),
                                f"Hi Alex, $650 for the yard. I can start {(TODAY + timedelta(days=2)):%b %-d}.", tag="auto"))
    assert vm.status == "applied" and vm.matched_by == "tag"
    assert t.status == "booked" and t.cost == 650  # under the demo's $800 rule
    assert "under your $800 rule" in vm.outcome


def test_text_reply_from_vendor_phone():
    s, alex, svc = setup()
    l, t = new_job(s, alex, svc, {"windows"})
    v = vendor(s, "ClearView Windows")
    r = ingest_twilio(s, {"To": DEMO_SMS_NUMBER, "From": v.phone, "Body": "325 for inside and out", "MessageSid": "SMv1"})
    vm = run(s, svc, r)
    assert vm.status == "review" and vm.task_id == t.id  # "325" with no $ isn't read as a price


def test_price_range_goes_to_review_then_realtor_records_it():
    s, alex, svc = setup()
    l, t = new_job(s, alex, svc, {"paint"}, key="paint")
    v = vendor(s, "Brightwall Painters")
    vm = run(s, svc, email_from(s, v, "Somewhere between $2,600 - $3,000 depending on prep.", tag="auto"))
    assert vm.status == "review" and "price range" in vm.outcome
    q = s.get(Quote, vm.quote_id)
    vi.resolve_as_quote(s, svc, alex, vm, q, 2800, TODAY + timedelta(days=5), 3, TODAY)
    assert vm.status == "applied" and q.status == "received" and q.amount == 2800


def test_decline_marks_passed_and_asks_others_when_none_left():
    s, alex, svc = setup()
    l, t = new_job(s, alex, svc, {"junk"})  # Haul Easy is the only junk hauler
    vm = run(s, svc, email_from(s, vendor(s, "Haul Easy"), "Sorry, we're booked up through January."))
    assert vm.status == "applied" and "passed" in vm.outcome and "No other vendors" in vm.outcome
    assert s.get(Quote, vm.quote_id).status == "passed"


def test_booked_vendor_confirm_and_reschedule():
    s, alex, svc = setup()
    l, t = new_job(s, alex, svc, {"landscaping"})
    v = vendor(s, "Greenline Yards")
    q = s.scalar(select(Quote).where(Quote.task_id == t.id))
    co.record_quote(s, q, 900, TODAY + timedelta(days=1))
    co.accept_quote(s, alex, q, TODAY)
    vm = run(s, svc, email_from(s, v, "Confirmed, see you then!", tag="auto"))
    assert vm.status == "applied" and "confirmed" in vm.outcome
    vm2 = run(s, svc, email_from(s, v, "Rain coming, can we move to Friday instead?", tag="auto"))
    assert vm2.status == "review" and "move" in vm2.outcome
    new = date.fromisoformat(vm2.reading["earliest_date"])
    vi.resolve_move(s, alex, vm2, new, TODAY)
    assert t.start == new and vm2.status == "applied"


def test_booked_vendor_backing_out_needs_realtor():
    s, alex, svc = setup()
    l, t = new_job(s, alex, svc, {"landscaping"})
    q = s.scalar(select(Quote).where(Quote.task_id == t.id))
    co.record_quote(s, q, 900, TODAY + timedelta(days=1))
    co.accept_quote(s, alex, q, TODAY)
    vm = run(s, svc, email_from(s, vendor(s, "Greenline Yards"), "So sorry, I can't make it after all.", tag="auto"))
    assert vm.status == "review" and "can't do it" in vm.outcome and t.status == "booked"


def test_new_price_from_booked_vendor_is_never_applied_silently():
    s, alex, svc = setup()
    l, t = new_job(s, alex, svc, {"landscaping"})
    q = s.scalar(select(Quote).where(Quote.task_id == t.id))
    co.record_quote(s, q, 700, TODAY + timedelta(days=1))
    co.accept_quote(s, alex, q, TODAY)
    vm = run(s, svc, email_from(s, vendor(s, "Greenline Yards"), "Turns out it's $1,200, more debris than expected.", tag="auto"))
    assert vm.status == "review" and t.cost == 700


def test_question_drafts_a_reply_for_the_realtor():
    s, alex, svc = setup()
    l, t = new_job(s, alex, svc, {"paint"}, key="paint")
    vm = run(s, svc, email_from(s, vendor(s, "Ortega Painting"), "Do you want the ceilings done too?", tag="auto"))
    a = s.scalar(select(Action).where(Action.kind == "vendor_reply", Action.task_id == t.id))
    assert vm.status == "applied" and a and "ceilings" in a.why and a.status == "pending"


def test_untagged_reply_matched_by_address():
    s, alex, svc = setup()
    l1, t1 = new_job(s, alex, svc, {"windows"})
    l2 = co.create_listing(s, alex, address="77 Ocean Ave", target_live=TODAY + timedelta(days=40),
                           prep_start=TODAY, scope={"windows"}, today=TODAY, draft_requests=False)
    t2 = s.scalar(select(CoordTask).where(CoordTask.listing_id == l2.id, CoordTask.key == "windows"))
    for a in co.draft_quote_requests(s, alex, t2, TODAY):
        co.approve_action(s, svc, alex, a)
    v = vendor(s, "ClearView Windows")
    vm = run(s, svc, email_from(s, v, "For 77 Ocean Ave it's $300, I can come Monday."))
    assert vm.matched_by == "address" and vm.task_id == t2.id
    assert vm.status == "applied" and s.get(CoordTask, t2.id).status in ("quoted", "booked")


def test_reply_with_no_open_request_goes_to_review():
    s, alex, svc = setup()
    v = vendor(s, "Plank & Co. Floors")
    vm = run(s, svc, ingest_postmark(s, {"From": v.email, "Subject": "Hi", "TextBody": "Any work coming up?",
                                         "MailboxHash": DEMO_INBOUND_HASH, "MessageID": "x1"}))
    assert vm.status == "review" and "No open request" in vm.outcome


def test_reply_address_tags_quote():
    s, alex, svc = setup(postmark_inbound_address="abc@inbound.postmarkapp.com")
    q = s.scalars(select(Quote)).first()
    addr = vi.reply_address(s, svc.cfg, alex.id, q.id)
    assert addr == f"abc+{DEMO_INBOUND_HASH}--q{q.id[:10]}@inbound.postmarkapp.com"
    base, tag = vi.split_hash(f"{DEMO_INBOUND_HASH}--q{q.id[:10]}")
    assert base == DEMO_INBOUND_HASH and vi.quote_by_tag(s, alex.id, tag).id == q.id


def test_unreadable_reply_lands_in_review_after_retries(monkeypatch):
    database = Database("sqlite://")
    database.create_all()
    with database.session() as s:
        alex = seed_demo(s)
        svc = Services.from_config(AppConfig(database_url="sqlite://"))
        r = email_from(s, vendor(s, "Ortega Painting"), "$3,000", tag="auto")
    from real_agent.app import worker
    monkeypatch.setattr(vi, "read_reply", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("model down")))
    for _ in range(3):
        with database.session() as s:
            s.execute(Job.__table__.update().values(run_after=Job.created_at))
            s.commit()
        worker.run_once(database, svc)
    with database.session() as s:
        vm = s.get(VendorMessage, r.vendor_message_id)
        assert vm.status == "review" and "model down" in vm.error


def test_dev_simulator_and_review_pages(tmp_path):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/t.db")
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    c = TestClient(app)
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).id
        pac = s.scalar(select(CoordListing).where(CoordListing.address == "1418 Pacific Ave"))
        paint = s.scalar(select(CoordTask).where(CoordTask.listing_id == pac.id, CoordTask.key == "paint"))
        patel = vendor(s, "Patel Pro Paint")
    c.post("/login/dev", data={"realtor_id": rid})
    tok = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/rules").text).group(1)
    nxt = f"/listings/{pac.id}/t/{paint.id}"
    r = c.post("/dev/simulate/vendor-reply", data={"csrf_token": tok, "vendor_id": patel.id, "next": nxt,
                                                   "text": "Between $2,500-$2,900, can start Monday."},
               follow_redirects=False)
    assert "To check" in unquote(r.headers["location"])
    page = c.get(nxt).text
    assert "Vendor replies to check" in page and "Conversation" in page
    assert "Vendor replies to check" in c.get("/actions").text
    with app.state.db.session() as s:
        vm = s.scalar(select(VendorMessage).where(VendorMessage.status == "review"))
        qid = vm.quote_id
    r = c.post(f"/replies/{vm.id}/quote", data={"csrf_token": tok, "quote_id": qid, "amount": "$2,700",
                                                "earliest": "", "next": nxt}, follow_redirects=False)
    assert "Quote recorded by you" in unquote(r.headers["location"])
    with app.state.db.session() as s:
        assert s.get(Quote, qid).amount == 2700
