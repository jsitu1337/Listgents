"""The proactive loop: follow-ups, re-asks, check-ins, heads-ups, the digest, and the writer's guardrails."""

import re
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import select

from real_agent import prompts
from real_agent.app import coordinator as co
from real_agent.app import vendor_inbox as vi
from real_agent.app import writer
from real_agent.app.config import AppConfig
from real_agent.app.db import (
    Action, CoordListing, CoordSettings, CoordTask, Database, MessageOut, Nudge, Quote, Realtor, Vendor,
)
from real_agent.app.proactive import Prefs, sweep
from real_agent.app.seed import seed_demo
from real_agent.app.service import Services, llm_settings
from real_agent.app.web import create_app

TZ = ZoneInfo("America/Los_Angeles")


def at(day_offset: int, hour: int = 10) -> datetime:
    d = datetime.now(TZ).replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(days=day_offset)
    return d.astimezone(timezone.utc)


def setup():
    database = Database("sqlite://")
    database.create_all()
    s = database.session()
    alex = seed_demo(s)
    svc = Services.from_config(AppConfig(database_url="sqlite://"))
    st = co.settings_for(s, alex.id)
    st.digest_channel = "off"  # most tests don't want the digest
    s.commit()
    return s, alex, svc


def one_request(s, alex, svc, scope="junk", days=40):
    today = datetime.now(TZ).date()
    l = co.create_listing(s, alex, address="9 Loop Ln", target_live=today + timedelta(days=days), prep_start=today,
                          scope={scope}, today=today, draft_requests=False)
    t = s.scalar(select(CoordTask).where(CoordTask.listing_id == l.id, CoordTask.key == scope))
    for a in co.draft_quote_requests(s, alex, t, today):
        co.approve_action(s, svc, alex, a)
    asked = at(0, 9).replace(tzinfo=None)  # pin "asked at 9am today" so the windows below are exact
    for q in s.scalars(select(Quote).where(Quote.task_id == t.id)):
        q.requested_at = asked
    s.commit()
    return l, t, s.scalar(select(Quote).where(Quote.task_id == t.id))


def nudges(s, kind):
    return s.scalars(select(Nudge).where(Nudge.kind == kind)).all()


def test_quiet_hours():
    p = Prefs(False, 24, False, 7, "email", 19, 8)
    assert p.quiet(21) and p.quiet(6) and not p.quiet(8) and not p.quiet(18)
    assert not Prefs(False, 24, False, 7, "email", 0, 0).quiet(3)


def test_followup_once_after_window_then_last_nudge_and_reask():
    s, alex, svc = setup()
    l, t, q = one_request(s, alex, svc, scope="paint")  # three painters asked
    painter_q = q
    sweep(s, svc, at=at(0, 23))
    assert not nudges(s, "followup")  # quiet hours, and not 24h yet
    sweep(s, svc, at=at(1, 11))
    fu = s.scalars(select(Action).where(Action.kind == "followup", Action.task_id == t.id)).all()
    assert len(fu) == 3 and all(a.status == "pending" for a in fu)  # auto off: drafted
    sweep(s, svc, at=at(1, 12))
    assert len(s.scalars(select(Action).where(Action.kind == "followup", Action.task_id == t.id)).all()) == 3  # no repeats
    sweep(s, svc, at=at(3, 11))
    assert len(s.scalars(select(Action).where(Action.kind == "followup", Action.task_id == t.id)).all()) == 3  # first ones not sent yet
    for a in fu:
        co.approve_action(s, svc, alex, a)
    s.commit()
    sweep(s, svc, at=at(3, 11))
    second = [a for a in s.scalars(select(Action).where(Action.kind == "followup", Action.task_id == t.id)) if "one last time" in a.body]
    assert len(second) == 3
    assert nudges(s, "reask") and "nobody else" in nudges(s, "reask")[0].text  # all painters already asked


def test_auto_followups_send_and_vendor_reply_stops_them():
    s, alex, svc = setup()
    co.settings_for(s, alex.id).auto_followups = True
    l, t, q = one_request(s, alex, svc, scope="junk")
    v = s.get(Vendor, q.vendor_id)
    sweep(s, svc, at=at(1, 11))
    a = s.scalar(select(Action).where(Action.kind == "followup", Action.task_id == t.id))
    assert a.status == "sent" and a.auto
    vi.store_reply(s, alex, None, v, "sms", "Will get back to you Monday")  # any reply stops the nudges
    s.commit()
    sweep(s, svc, at=at(3, 11))
    assert len(s.scalars(select(Action).where(Action.kind == "followup", Action.task_id == t.id)).all()) == 1


def test_checkin_day_before_skipped_once_confirmed():
    s, alex, svc = setup()
    l, t, q = one_request(s, alex, svc, scope="landscaping")
    tomorrow = datetime.now(TZ).date() + timedelta(days=1)
    co.record_quote(s, q, 500, tomorrow)
    co.accept_quote(s, alex, q, datetime.now(TZ).date())
    s.commit()
    sweep(s, svc, at=at(0, 15))
    c = s.scalar(select(Action).where(Action.kind == "checkin", Action.task_id == t.id))
    assert c and "tomorrow" in c.body and c.status == "pending"
    sweep(s, svc, at=at(0, 16))
    assert len(s.scalars(select(Action).where(Action.kind == "checkin", Action.task_id == t.id)).all()) == 1


def test_heads_ups_open_update_resolve_and_stay_dismissed():
    s, alex, svc = setup()
    sweep(s, svc, at=at(0, 10))
    har = s.scalar(select(CoordListing).where(CoordListing.address == "88 Harbor Rd"))
    late = s.scalar(select(Nudge).where(Nudge.key == f"late:{har.id}"))
    assert late.status == "open" and "after the" in late.text
    har.target_live = date(2099, 1, 1)  # no longer late
    s.commit()
    sweep(s, svc, at=at(0, 11))
    assert late.status == "done"
    har.target_live = datetime.now(TZ).date()  # late again: same heads-up reopens
    s.commit()
    sweep(s, svc, at=at(0, 12))
    assert late.status == "open" and len(s.scalars(select(Nudge).where(Nudge.kind == "late")).all()) == 1
    late.status = "dismissed"
    s.commit()
    sweep(s, svc, at=at(1, 12))
    assert late.status == "dismissed"


def test_overdue_and_unbooked():
    s, alex, svc = setup()
    sweep(s, svc, at=at(3, 10))
    kinds = {n.kind for n in s.scalars(select(Nudge).where(Nudge.audience == "realtor"))}
    assert {"overdue", "unbooked", "late"} <= kinds
    pac = s.scalar(select(CoordListing).where(CoordListing.address == "1418 Pacific Ave"))
    rep = s.scalar(select(CoordTask).where(CoordTask.listing_id == pac.id, CoordTask.key == "repairs"))
    co.complete_task(s, alex, rep)
    s.commit()
    sweep(s, svc, at=at(3, 11))
    assert s.scalar(select(Nudge).where(Nudge.key == f"overdue:{rep.id}")).status == "done"


def test_digest_once_a_day_at_the_hour():
    s, alex, svc = setup()
    st = co.settings_for(s, alex.id)
    st.digest_channel, st.digest_hour = "email", 7
    s.commit()
    sweep(s, svc, at=at(1, 6))
    assert not s.scalars(select(MessageOut).where(MessageOut.purpose == "digest")).all()
    sweep(s, svc, at=at(1, 7))
    sweep(s, svc, at=at(1, 9))
    msgs = s.scalars(select(MessageOut).where(MessageOut.purpose == "digest")).all()
    assert len(msgs) == 1 and msgs[0].to == alex.email and "Heads-up" in msgs[0].body
    st.digest_channel = "sms"
    s.commit()
    sweep(s, svc, at=at(2, 8))
    txt = s.scalars(select(MessageOut).where(MessageOut.purpose == "digest")).all()[-1]
    assert txt.channel == "sms" and len(txt.body) < 480


def test_sweep_is_idempotent():
    s, alex, svc = setup()
    first = sweep(s, svc, at=at(2, 10))
    again = sweep(s, svc, at=at(2, 10))
    assert first.created and not again.created


# --- writer -----------------------------------------------------------------------------------

class FakeLLM:
    def __init__(self, body, subject="Hi"):
        self.messages, self.body, self.subject, self.last = self, body, subject, None

    def create(self, **kw):
        self.last = kw
        return NS(usage=NS(input_tokens=1, output_tokens=1),
                  content=[NS(type="tool_use", name="write_message", input={"subject": self.subject, "body": self.body})])


CTX = {"facts": {"vendor_first": "Luis", "address": "1418 Pacific Ave", "job": "Interior paint",
                 "job_lower": "interior paint", "asked_on": "Thu Dec 3", "hoping_for": "between Sat Dec 5 and Fri Dec 11",
                 "nth": 1, "original_subject": "Quote request: Interior paint at 1418 Pacific Ave"},
       "realtor": {"name": "Alex Rivera", "signature": "Alex Rivera\nBayside", "ai_disclosure": "(assistant)"},
       "channel": "email", "audience": "vendor"}
SETTINGS = llm_settings(AppConfig(database_url="sqlite://"))


def test_writer_uses_prompt_files_and_adds_signature():
    llm = FakeLLM("Hi Luis, any update on the paint at 1418 Pacific Ave? Hoping for Sat Dec 5.")
    d = writer.draft(llm, SETTINGS, "followup", CTX)
    assert d.source == "model" and d.body.endswith("Alex Rivera\nBayside\n\n(assistant)")
    assert "Never state or imply a price" in llm.last["system"] and "Follow-up 1" in llm.last["system"]
    assert d.prompt_version == prompts.version("followup")


def test_writer_rejects_invented_price_or_date():
    for bad in ["Could you do it for $1,500?", "Can you come Dec 20 instead?"]:
        d = writer.draft(FakeLLM(bad), SETTINGS, "followup", CTX)
        assert d.source == "template_after_guardrail" and d.problems
        assert "$1,500" not in d.body and "Dec 20" not in d.body


def test_writer_survives_a_failed_call():
    class Boom:
        messages = None

        def __init__(self):
            self.messages = self

        def create(self, **kw):
            raise RuntimeError("overloaded")
    d = writer.draft(Boom(), SETTINGS, "checkin", {**CTX, "facts": {**CTX["facts"], "visit_day": "Saturday, Dec 5"}})
    assert d.source == "template_after_guardrail" and "tomorrow" in d.body


def test_every_prompt_loads():
    for name in ["coordinator", "followup", "checkin", "digest", "vendor_reply", "playbook"]:
        assert len(prompts.load(name)) > 100


# --- pages -------------------------------------------------------------------------------------

def test_pages_heads_up_dismiss_dev_sweep_and_settings(tmp_path):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/p.db")
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    c = TestClient(app)
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).id
    c.post("/login/dev", data={"realtor_id": rid})
    tok = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/rules").text).group(1)
    r = c.post("/dev/sweep", data={"csrf_token": tok, "hours": "72"}, follow_redirects=False)
    assert "Ran the proactive check" in unquote(r.headers["location"])
    page = c.get("/actions").text
    assert "Heads-up" in page and "Dev: run the proactive check" in page
    with app.state.db.session() as s:
        n = s.scalar(select(Nudge).where(Nudge.audience == "realtor", Nudge.status == "open"))
        lid = n.listing_id
    assert "Heads-up" in c.get(f"/listings/{lid}").text
    c.post(f"/nudges/{n.id}/dismiss", data={"csrf_token": tok})
    with app.state.db.session() as s:
        assert s.get(Nudge, n.id).status == "dismissed"
    c.post("/rules", data={"csrf_token": tok, "auto_book_max": "800", "auto_followups": "1", "followup_hours": "48",
                           "digest_channel": "sms", "digest_hour": "8", "quiet_start": "20", "quiet_end": "7"})
    with app.state.db.session() as s:
        st = s.get(CoordSettings, rid)
        assert (st.auto_followups, st.followup_hours, st.digest_channel, st.digest_hour, st.quiet_start,
                st.quiet_end) == (True, 48, "sms", 8, 20, 7)
    assert "Keeping things moving" in c.get("/rules").text
