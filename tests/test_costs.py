"""API cost per listing: every paid call is recorded, and one listing can't spend past its cap."""

import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, db_with_demo  # noqa: E402
from test_vendor_finder import FakeGoogle, bay_farm, finder  # noqa: E402

from listgents.app import costs  # noqa: E402
from listgents.app import vendor_finder as vf  # noqa: E402
from listgents.app.config import AppConfig  # noqa: E402
from listgents.app.db import ApiUsage, Event  # noqa: E402
from listgents.app.llm_guard import GuardedLLM  # noqa: E402
from listgents.app.mock_llm import MockAnthropic  # noqa: E402
from listgents.app.senders import Outbox, Outgoing  # noqa: E402

TOOL = {"name": "record_x", "description": "d", "input_schema": {"type": "object", "properties": {}}}


class Claude:
    def __init__(self):
        self.calls = 0
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        return NS(content=[NS(type="tool_use", name="record_x", input={"ok": True})], model=kw["model"],
                  usage=NS(input_tokens=2493, output_tokens=913, cache_read_input_tokens=0,
                           cache_creation_input_tokens=0))


class Svc:
    def __init__(self):
        self.sent = []
        self.outbox = self

    def send_system(self, to, subject, body):
        self.sent.append((to, subject, body))
        return "sent"


def test_claude_cost_matches_the_console():
    # the first live call: 2,493 in, 913 out on Sonnet 5.5 = $0.0141
    _, _, cost = costs.claude_cost("claude-sonnet-5-5", NS(input_tokens=2493, output_tokens=913))
    assert round(cost, 4) == 0.0141
    assert costs.claude_cost("claude-opus-5-5", NS(input_tokens=1_000_000, output_tokens=0))[2] == 4.0
    assert costs.sms_segments("hi") == 1 and costs.sms_segments("x" * 161) == 2 and costs.sms_segments("é" * 71) == 2


def test_claude_calls_are_recorded_and_stop_at_the_cap():
    s, alex = db_with_demo()
    listing = bay_farm(s, alex)
    cfg, svc, real = AppConfig(listing_api_cap_usd=40), Svc(), Claude()
    costs.attach(svc, cfg)
    llm = GuardedLLM(costs.MeteredLLM(real, cfg, svc), MockAnthropic())
    kw = dict(model="claude-sonnet-5-5", max_tokens=100, system="s", tools=[TOOL], tool_choice={"type": "auto"},
              messages=[{"role": "user", "content": "u"}])
    with costs.metered(s, alex.id, listing.id, "context_read"):
        llm.messages.create(**kw)
    row = s.scalar(select(ApiUsage))
    assert (row.provider, row.sku, row.listing_id, row.realtor_id, row.purpose) == (
        "anthropic", "claude-sonnet-5-5", listing.id, alex.id, "context_read")
    assert (row.input_tokens, row.output_tokens, float(row.cost_usd)) == (2493, 913, 0.01412)

    # spend the rest of the budget: the next call uses the free stand-in, and you hear about it once
    costs.record(s, "google", "places_text_search_enterprise", listing_id=listing.id, cost=39.99)
    with costs.metered(s, alex.id, listing.id, "draft_followup"):
        out = llm.messages.create(**kw)
        llm.messages.create(**kw)
    assert real.calls == 1 and out.content  # the stand-in answered
    assert costs.spent(s, listing.id) == pytest.approx(40.00412)
    assert len(svc.sent) == 1 and "passed its $40 API budget" in svc.sent[0][1]
    assert svc.sent[0][0] == "jason@listgents.com" and "Google: $39.99" in svc.sent[0][2]
    assert s.scalar(select(Event).where(Event.kind == "api_cap_reached")).detail["listing_id"] == listing.id

    # other listings and calls not tied to a listing aren't affected
    other = bay_farm(s, alex)
    with costs.metered(s, alex.id, other.id):
        llm.messages.create(**kw)
    with costs.metered(s, alex.id, None, "digest"):
        llm.messages.create(**kw)
    assert real.calls == 3


def test_vendor_search_is_recorded_and_refused_past_the_cap():
    costs.attach(Svc(), AppConfig())
    s, alex = db_with_demo()
    listing = bay_farm(s, alex)
    fake = FakeGoogle()
    finder(fake).suggest(s, alex.id, listing, "painter")
    row = s.scalar(select(ApiUsage).where(ApiUsage.provider == "google"))
    assert row.listing_id == listing.id and float(row.cost_usd) == 0.035 and row.purpose == "find_painter"
    costs.record(s, "anthropic", "claude-sonnet-5-5", listing_id=listing.id, cost=40)
    with pytest.raises(vf.FinderUnavailable, match="paused for this listing"):
        finder(fake).search(s, alex.id, listing, "cleaner")
    assert fake.calls == 1


def test_messages_count_toward_their_listing_and_still_go_out():
    svc = Svc()
    costs.attach(svc, AppConfig(notify_email="ops@listgents.com"))
    s, alex = db_with_demo()
    listing = bay_farm(s, alex)
    alex.email = "alex@riverahomes.co"
    costs.record(s, "anthropic", "claude-sonnet-5-5", listing_id=listing.id, cost=39.99)  # just under
    assert svc.sent == []

    class Sms:
        def send(self, msg):
            return "SM1"

    ob = Outbox(AppConfig(), twilio=Sms())
    m = ob.send(s, alex, Outgoing("sms", "+15105550100", "x" * 200), purpose="coord_quote_request",
                listing_id=listing.id)
    assert m.status == "sent"
    row = s.scalar(select(ApiUsage).where(ApiUsage.provider == "twilio"))
    assert row.listing_id == listing.id and row.units == 2 and float(row.cost_usd) == 0.0226
    # the text pushed it past $40: Jason (and NOTIFY_EMAIL, when it's someone else) hear about it, once
    assert [to for to, _, _ in svc.sent] == ["jason@listgents.com", "ops@listgents.com"]
    assert "401 Kitty Hawk Rd, Alameda passed its $40 API budget" in svc.sent[0][1]
    assert "Alex Rivera" in svc.sent[0][2] and "Claude: $39.99" in svc.sent[0][2] and "Texts: $0.02" in svc.sent[0][2]
    ob.send(s, alex, Outgoing("sms", "+15105550100", "again"), purpose="coord_followup", listing_id=listing.id)
    assert len(svc.sent) == 2


def test_form_lookups_join_the_new_listing_and_admin_shows_averages():
    costs.attach(Svc(), AppConfig())
    s, alex = db_with_demo()
    costs.record(s, "google", "place_details_essentials", realtor_id=alex.id, purpose="address_pick")
    costs.record(s, "rentcast", "property_lookup", realtor_id=alex.id, purpose="home_lookup")
    listing = bay_farm(s, alex)
    rows = s.scalars(select(ApiUsage)).all()
    assert {r.listing_id for r in rows} == {listing.id}
    assert costs.spent(s, listing.id) == pytest.approx(0.205)
    costs.record(s, "anthropic", "claude-sonnet-5-5", listing_id=bay_farm(s, alex).id, cost=0.795)
    costs.record(s, "anthropic", "claude-sonnet-5-5", realtor_id=alex.id, purpose="digest", cost=0.01)
    got = costs.summary(s)
    assert got["listings"] == 2 and got["avg"] == pytest.approx(0.5) and got["max"] == pytest.approx(0.795)
    assert got["other"] == pytest.approx(0.01)


def test_admin_page_shows_api_costs(tmp_path):
    from test_app import make_app, sign_in

    app, c = make_app(tmp_path, admin_emails="alex@example.com")
    sign_in(c, app)
    html = c.get("/admin").text
    assert "API costs" in html and "Average per listing" in html and "listing_api_costs" in html and "cap $40" in html
