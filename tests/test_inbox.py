"""Inquiry pipeline tests. No API calls: model responses are scripted."""

from datetime import date, datetime
from types import SimpleNamespace as NS

import pytest

from real_agent.config import Settings
from real_agent.connectors import JsonCRMConnector
from real_agent.inbox import load_inquiries
from real_agent.inbox.context import load_realtor_profile, match_contact, match_listing
from real_agent.inbox.parsers import RawEmail, RawSMS, detect_source, parse_email, parse_sms
from real_agent.inbox.pipeline import InquiryPipeline
from real_agent.inbox.policy import decide, scan
from real_agent.inbox.queue import ApprovalQueue, DryRunSender
from real_agent.inbox.replies import Draft
from real_agent.inbox.triage import Triage

NOW = datetime(2026, 12, 1, 9, 0)


@pytest.fixture
def inquiries():
    return {i.id: i for i in load_inquiries()}


def by_source(inquiries, source, needle=""):
    return next(i for i in inquiries.values() if i.source == source and needle in i.message)


# --- parsing --------------------------------------------------------------


def test_source_detection():
    assert detect_source(RawEmail("leads@premieragent.zillow.com", "", "", NOW)) == "zillow"
    assert detect_source(RawEmail("leads@email.realtor.com", "", "", NOW)) == "realtor_com"
    assert detect_source(RawEmail("someone@gmail.com", "", "", NOW)) == "email"


def test_zillow_email_fields(inquiries):
    z = by_source(inquiries, "zillow", "Saturday")
    assert z.name == "Jordan Ellis"
    assert z.email == "jordan.ellis@example.com"
    assert z.phone == "510-555-0190"
    assert z.property_address == "1418 Pacific Ave"
    assert "pre-approved" in z.message
    assert z.sms_consent is False


def test_realtor_com_comments_field(inquiries):
    r = by_source(inquiries, "realtor_com")
    assert r.message.startswith("Is this a legal duplex?")
    assert r.property_address == "3320 Market St"


def test_multiline_message_and_unlabeled_email():
    body = "Name: A B\nMessage: line one\nline two\n\nPhone: 510 555 0000"
    inq = parse_email(RawEmail("leads@email.realtor.com", "s", body, NOW))
    assert inq.message == "line one line two"
    assert inq.phone == "510-555-0000"

    direct = parse_email(RawEmail("me@example.com", "Question", "Do you list condos?", NOW))
    assert direct.email == "me@example.com"
    assert direct.message == "Do you list condos?"


def test_sms_parsing():
    s = parse_sms(RawSMS("+1 (510) 555-0101", "Can we see 1812 Grand St at 11?", NOW))
    assert s.phone == "510-555-0101"
    assert s.property_address == "1812 Grand St"
    assert s.channel == "sms" and s.sms_consent


# --- matching -------------------------------------------------------------


def test_contact_and_listing_matching(inquiries):
    crm = JsonCRMConnector()
    sms = by_source(inquiries, "sms")
    contact, how = match_contact(crm, sms)
    assert contact.name == "Maria Gonzalez" and how == "phone"

    zillow = by_source(inquiries, "zillow", "Saturday")
    assert match_contact(crm, zillow) == (None, None)
    assert match_listing(crm, zillow).id == "l1"
    assert match_listing(crm, by_source(inquiries, "zillow", "safe")).id == "l2"


# --- guardrails and policy ------------------------------------------------


def tri(**kw):
    base = dict(summary="s", intent="showing_request", urgency="high", lead_temperature="hot",
                needs_realtor=False, reply_recommended=True)
    return Triage(**{**base, **kw})


def draft(body, channel="email", to="x@example.com", **kw):
    return Draft(channel=channel, body=body, to=to, **kw)


def test_fair_housing_flags(inquiries):
    asked = by_source(inquiries, "zillow", "safe")
    flags = scan(asked, draft("Happy to set up a showing Saturday."))
    assert any(f.startswith("fair_housing_topic_in_inquiry") for f in flags)

    clean = by_source(inquiries, "zillow", "Saturday")
    flags = scan(clean, draft("It's a great area with good schools."))
    assert any(f.startswith("fair_housing_language_in_draft") for f in flags)


def test_price_talk_and_sms_consent_flags(inquiries):
    clean = by_source(inquiries, "zillow", "Saturday")
    assert any("price_or_terms" in f for f in scan(clean, draft("They might take $1.08M.")))
    assert "no_sms_consent" in scan(clean, draft("hi", channel="sms", to="510-555-0190"))


def test_decide_paths(inquiries):
    clean = by_source(inquiries, "zillow", "Saturday")
    ok = draft("Yes, it's available. Saturday between 9 and noon works. Which time suits you?")

    assert decide(clean, tri(), ok, "draft_only").action == "needs_approval"
    assert decide(clean, tri(), ok, "auto_safe").action == "auto_send"
    assert decide(clean, tri(intent="offer_or_negotiation"), ok, "auto_safe").action == "needs_approval"
    assert decide(clean, tri(needs_realtor=True), ok, "auto_safe").action == "needs_approval"
    deferred = draft(ok.body, deferred_questions=["HOA negotiable?"])
    assert decide(clean, tri(), deferred, "auto_safe").action == "needs_approval"
    assert decide(clean, tri(intent="spam_or_vendor", lead_temperature="not_a_lead"), None).action == "no_reply"
    with pytest.raises(ValueError):
        decide(clean, tri(), ok, "yolo")


# --- full pipeline with a scripted model ----------------------------------


class ScriptedClient:
    """Answers each forced tool call from a function of (tool_name, prompt)."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []
        self.messages = self

    def create(self, **kw):
        name = kw["tool_choice"]["name"]
        prompt = kw["messages"][0]["content"]
        self.calls.append((name, prompt))
        block = NS(type="tool_use", id="t", name=name, input=self.answer(name, prompt))
        return NS(content=[block], stop_reason="tool_use", usage=NS(input_tokens=100, output_tokens=20))


def scripted(name, prompt):
    if name == "record_triage":
        if "rankfaster" in prompt:
            return dict(summary="SEO pitch", intent="spam_or_vendor", urgency="low",
                        lead_temperature="not_a_lead", questions=[], key_facts=[],
                        needs_realtor=False, reply_recommended=False)
        if "Jordan Ellis" in prompt:
            return dict(summary="New buyer wants to see 1418 Pacific Sat AM.", intent="showing_request",
                        urgency="high", lead_temperature="hot", questions=["Available?", "Saturday?"],
                        key_facts=["pre-approved"], needs_realtor=False, reply_recommended=True)
        return dict(summary="Other", intent="property_question", urgency="medium", lead_temperature="warm",
                    questions=["?"], key_facts=[], needs_realtor=True,
                    needs_realtor_reason="Can't answer from CRM", reply_recommended=True)
    return dict(subject="Re: 1418 Pacific Ave", body="Hi Jordan, yes it's available. Saturday 10am?",
                answered_questions=["Available (listing status: active)"], deferred_questions=[])


def test_pipeline_end_to_end(tmp_path):
    sender = DryRunSender()
    queue = ApprovalQueue(tmp_path / "q.json")
    pipeline = InquiryPipeline(
        JsonCRMConnector(),
        client=ScriptedClient(scripted),
        settings=Settings(api_key="test"),
        realtor=load_realtor_profile(),
        mode="auto_safe",
        queue=queue,
        sender=sender,
        today=date(2026, 12, 1),
    )
    results = [pipeline.process(i) for i in load_inquiries()]
    status = {r.inquiry.name or r.inquiry.email or r.inquiry.phone: r.status for r in results}

    assert status["Jordan Ellis"] == "sent"
    assert status["growth@rankfaster-seo.example"] == "ignored"
    assert sum(s == "pending" for s in status.values()) == 4

    # auto-sent message carries the disclosure and went to the lead's email
    assert len(sender.sent) == 1
    assert sender.sent[0]["to"] == "jordan.ellis@example.com"
    assert "assistant" in sender.sent[0]["body"]

    # the model saw CRM history for the existing client
    sms_prompt = next(p for n, p in pipeline.client.calls if n == "record_triage" and "1812 Grand" in p)
    assert "Maria Gonzalez" in sms_prompt and "jumbo" in sms_prompt

    # queue persisted, ordered by urgency, approve sends
    reloaded = ApprovalQueue(tmp_path / "q.json")
    assert len(reloaded.pending()) == 4
    item_id = reloaded.pending()[0]["id"]
    out = DryRunSender()
    reloaded.approve(item_id, out, edited_body="Edited reply")
    assert out.sent[0]["body"] == "Edited reply"
    assert reloaded.get(item_id)["status"] == "sent"
    with pytest.raises(ValueError):
        reloaded.approve(item_id, out)
