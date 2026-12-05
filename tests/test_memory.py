"""What Listgents learns from finished listings, and the page where agents see it."""

import re
import sys
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, make_client, task  # noqa: E402

from listgents.app import coordinator as co  # noqa: E402
from listgents.app import memory as mem  # noqa: E402
from listgents.app.db import Action, CoordListing, Job, PlaybookLesson, Realtor, Vendor, VendorMessage, now  # noqa: E402
from listgents.app.worker import run_once  # noqa: E402

DRAFT = ("Hi Luis,\n\nWe're getting 12 Oak St ready to list and would love a quote for interior paint. "
         "Could you take a look this week and send over a price and your earliest start date?\n\n"
         "Thanks so much,\nAlex Rivera")
SENT = "Hi Luis, can you quote interior paint at 12 Oak St this week?\n\n- Alex"


def finished_listing(s, alex, address, reply_hours=3):
    """A listing where the painter was asked, the agent shortened the draft, the painter replied and did it."""
    l = co.create_listing(s, alex, address=address, city="Alameda", target_live=TODAY + timedelta(days=30),
                          scope={"paint", "staging"}, today=TODAY)
    t = task(s, l, "paint")
    a = s.scalars(select(Action).where(Action.task_id == t.id, Action.kind == "quote_request")).first()
    asked = now() - timedelta(days=5)
    a.original_body, a.body, a.status, a.decided_at = DRAFT, SENT, "sent", asked
    s.add(VendorMessage(realtor_id=alex.id, vendor_id=a.vendor_id, channel="email", body="Sure, $2,400.",
                        listing_id=l.id, task_id=t.id, received_at=asked + timedelta(hours=reply_hours)))
    t.vendor_id, t.status = a.vendor_id, "done"
    co.complete_listing(s, alex, l)
    s.commit()
    return l, s.get(Vendor, a.vendor_id)


def alex_of(s):
    return s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))


def test_editing_a_draft_keeps_what_the_coordinator_wrote(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = alex_of(s)
        l = co.create_listing(s, alex, address="3 Edit St", city="Alameda", target_live=TODAY + timedelta(days=30),
                              scope={"paint"}, today=TODAY)
        a = s.scalars(select(Action).where(Action.listing_id == l.id, Action.kind == "quote_request")).first()
        drafted = a.body
        co.approve_action(s, app.state.svc, alex, a, body="Short and sweet.\n\n- Alex")
        assert (a.original_body, a.body) == (drafted, "Short and sweet.\n\n- Alex")
        b = s.scalars(select(Action).where(Action.listing_id == l.id, Action.kind == "quote_request",
                                           Action.status == "pending")).first()
        if b is not None:  # sent as drafted: nothing to keep
            co.approve_action(s, app.state.svc, alex, b, body=b.body)
            assert b.original_body is None


def test_completing_queues_one_review_and_the_worker_learns(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = alex_of(s)
        l, painter = finished_listing(s, alex, "12 Oak St")
        lid = l.id
        assert s.scalar(select(func.count()).select_from(Job).where(Job.kind == "review_listing",
                                                                    Job.ref_id == lid)) == 1
        assert mem.queue_review(s, l) is False  # already waiting
    assert run_once(app.state.db, app.state.svc) >= 1
    with app.state.db.session() as s:
        assert s.get(CoordListing, lid).reviewed_at is not None
        rows = {(x.kind, x.key): x for x in s.scalars(select(PlaybookLesson))}
        v = rows[("vendor", painter.id)]
        assert "replied to 1 of 1 requests, usually in about 3 hours, and finished 1 job." in v.text
        assert rows[("writing", "shorter-messages")].source == "ai"
        assert rows[("writing", "sign-off")].text == "You sign off with “- Alex”."
        assert all(x.evidence == 1 for x in rows.values())
        usual = co.default_items(co.settings_for(s, alex.id))
        if "staging" not in usual:
            assert ("checklist", "adds:staging") in rows
        for key in usual - {"paint", "staging"}:
            assert ("checklist", f"skips:{key}") in rows
        mem.review_listing(s, app.state.svc, lid)  # a second run changes nothing
        assert all(x.evidence == 1 for x in s.scalars(select(PlaybookLesson)))


def test_second_listing_strengthens_and_a_contrary_one_weakens(tmp_path):
    app, c, token = make_client(tmp_path)
    with app.state.db.session() as s:
        alex = alex_of(s)
        for addr, hrs in (("1 A St", 2), ("2 B St", 4)):
            l, painter = finished_listing(s, alex, addr, hrs)
            mem.review_listing(s, app.state.svc, l.id)
            s.commit()
        v = s.scalar(select(PlaybookLesson).where(PlaybookLesson.key == painter.id))
        assert v.evidence == 2 and mem.learned(v)
        assert "replied to 2 of 2 requests, usually in about 3 hours, and finished 2 jobs." in v.text
        assert s.scalar(select(PlaybookLesson).where(PlaybookLesson.key == "sign-off")).evidence == 2
        # A listing with the usual checklist takes a point off each checklist habit; one point left = gone.
        usual = co.default_items(co.settings_for(s, alex.id))
        l3 = co.create_listing(s, alex, address="3 C St", city="Alameda", target_live=TODAY + timedelta(days=30),
                               scope=set(usual), today=TODAY)
        co.complete_listing(s, alex, l3)
        mem.review_listing(s, app.state.svc, l3.id)
        s.commit()
        for x in s.scalars(select(PlaybookLesson).where(PlaybookLesson.kind == "checklist")):
            assert x.evidence == 1, x.key


def test_nothing_to_read_means_no_model_call(tmp_path):
    app, c, token = make_client(tmp_path)
    llm = app.state.svc.llm
    with app.state.db.session() as s:
        alex = alex_of(s)
        l = co.create_listing(s, alex, address="5 Quiet St", city="Alameda", target_live=TODAY + timedelta(days=30),
                              scope={"paint"}, today=TODAY)
        co.complete_listing(s, alex, l)
        before = getattr(llm, "calls", None)
        mem.review_listing(s, app.state.svc, l.id)
        if before is not None:
            assert llm.calls == before
        assert s.get(CoordListing, l.id).reviewed_at is not None


def test_memory_page_turn_off_and_forget(tmp_path):
    app, c, token = make_client(tmp_path)
    page = c.get("/account/memory").text
    assert "What Listgents learned" in page and "Lessons start after your first finished listing" in page
    assert 'href="/account/memory"' in c.get("/listings").text  # in the profile menu
    with app.state.db.session() as s:
        alex = alex_of(s)
        l, painter = finished_listing(s, alex, "12 Oak St")
        mem.review_listing(s, app.state.svc, l.id)
        s.commit()
        lesson = s.scalar(select(PlaybookLesson).where(PlaybookLesson.key == "sign-off"))
        lid = lesson.id
        other = Realtor(name="Other Agent", email="other@example.com")
        s.add(other)
        s.flush()
        theirs = PlaybookLesson(realtor_id=other.id, kind="writing", key="x", text="Not yours to change.")
        s.add(theirs)
        s.commit()
        theirs_id = theirs.id
    page = c.get("/account/memory").text
    assert "You sign off with" in page and "Noticed once" in page and "Your vendors" in page
    assert "Not yours to change" not in page
    r = c.post(f"/account/memory/{lid}", data={"csrf_token": token, "do": "off"})
    assert "Turned off" in r.text and "Turn on" in r.text
    r = c.post(f"/account/memory/{theirs_id}", data={"csrf_token": token, "do": "forget"})
    r = c.post(f"/account/memory/{lid}", data={"csrf_token": token, "do": "forget"})
    assert "Forgotten." in r.text and "You sign off with" not in r.text
    with app.state.db.session() as s:
        assert s.get(PlaybookLesson, lid) is None and s.get(PlaybookLesson, theirs_id) is not None
    assert re.search(r'"lessons": \[', c.get("/account/export").text)
