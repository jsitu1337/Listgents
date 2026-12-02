"""A rule-based stand-in for the Claude API, used while ANTHROPIC_API_KEY is blank.

It answers the same calls the real model gets (forced `record_triage` and
`draft_reply` tool calls, and the agent's tool loop) with the same shapes, so
the whole system can be exercised end to end. Its judgment is crude keyword
matching: good enough to move test leads through every path, not a preview of
what Claude will write.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace as NS
from typing import Any

SPAM_WORDS = ["seo", "rank #1", "rank higher", "free audit", "backlink", "marketing package",
              "lead gen", "boost your", "unsubscribe", "web design"]
SHOWING_WORDS = ["see it", "see the", "see this", "showing", "tour", "walk through", "visit", "look at it",
                 "come by", "view it", "viewing"]
FOLLOW_UP_WORDS = ["haven't received", "have not received", "still waiting", "checking in", "following up",
                   "any update", "did you get", "just checking"]
SELLER_WORDS = ["sell my", "selling my", "list my", "worth", "cma", "valuation", "listing my"]
FINANCE_WORDS = ["pre-approv", "preapprov", "lender", "mortgage", "loan", "down payment"]
FAIR_HOUSING = ["safe", "crime", "school", "families", "demographic", "church", "diverse"]
OFFER_RE = re.compile(r"\b(take|accept|offer|counter|lowball|best price)\b|\$\s?\d|\b\d+(\.\d+)?\s?(k|m|million)\b|\b1\.\d{1,2}\b", re.I)


def _has(text: str, words: list[str]) -> bool:
    t = text.lower()
    return any(w in t for w in words)


def _questions(text: str) -> list[str]:
    parts = re.split(r"(?<=[.?!])\s+", text.strip())
    return [p.strip() for p in parts if p.strip().endswith("?")]


def _first_name(payload: dict) -> str:
    inq = payload["inquiry"]
    contact = payload.get("existing_contact")
    name = inq.get("name") or (contact.get("contact", {}).get("name") if isinstance(contact, dict) else None)
    if not name:
        return "there"
    return name.split()[0]


def mock_triage(payload: dict) -> dict:
    inq = payload["inquiry"]
    msg = inq.get("message", "")
    contact = payload.get("existing_contact")
    known = isinstance(contact, dict) and "contact" in contact
    listing = payload.get("own_listing")
    own = isinstance(listing, dict)
    who = inq.get("name") or (contact["contact"]["name"] if known else None) or inq.get("email") or inq.get("phone") or "Unknown sender"
    questions = _questions(msg)
    facts: list[str] = []
    if known:
        c = contact["contact"]
        facts.append(f"Existing {c.get('type', 'contact')}, stage {c.get('stage', '?')}")
    if own:
        facts.append(f"Your listing, status {listing.get('status')}")
    if _has(msg, ["pre-approved", "preapproved", "pre approved"]):
        facts.append("Says they are pre-approved")
    m = re.search(r"\b(by|in|before) (spring|summer|fall|winter|january|february|march|april|may|june|july|august|september|october|november|december|\d+ (weeks|months))\b", msg, re.I)
    if m:
        facts.append(f"Timeline: {m.group(0)}")

    sentences = [s for s in re.split(r"(?<=[.?!])\s+", msg.strip()) if len(s) > 12] or [msg.strip()]
    first = sentences[0][:140]
    src = {"zillow": "Zillow", "realtor_com": "Realtor.com", "sms": "text", "email": "email"}.get(inq.get("source"), inq.get("source"))
    summary_who = f"{'Existing client' if known else 'New lead'} via {src}"

    def out(intent, urgency, temp, needs, reason=None, reply=True):
        return {
            "summary": f"{summary_who}: {first}",
            "intent": intent, "urgency": urgency, "lead_temperature": temp,
            "questions": questions, "key_facts": facts,
            "needs_realtor": needs, "needs_realtor_reason": reason, "reply_recommended": reply,
        }

    if not known and _has(msg + " " + (inq.get("subject") or ""), SPAM_WORDS):
        return out("spam_or_vendor", "low", "not_a_lead", False, reply=False)
    if known and _has(msg, FOLLOW_UP_WORDS):
        return out("follow_up_existing", "high", "warm", True, "They are following up on something; check what was promised.")
    if OFFER_RE.search(msg):
        return out("offer_or_negotiation", "high", "hot", True, "Price or terms question; that is your call.")
    fair = _has(msg, FAIR_HOUSING)
    if _has(msg, SHOWING_WORDS):
        needs = fair or not own or len(questions) > 2
        reason = "Asks about neighborhood or schools (fair housing area)." if fair else (
            "Not your listing; availability must be confirmed with the listing agent." if not own else
            "Several questions beyond scheduling." if needs else None)
        return out("showing_request", "high", "hot", needs, reason)
    if _has(msg, SELLER_WORDS):
        return out("seller_inquiry", "medium", "warm", True, "Seller conversation; needs you.")
    if _has(msg, FINANCE_WORDS) and questions:
        return out("financing_question", "medium", "warm", True, "Financing question; refer to a lender.")
    reason = "Asks about neighborhood or schools (fair housing area)." if fair else "Question the CRM can't answer."
    return out("property_question", "medium", "warm", True, reason)


def mock_draft(payload: dict) -> dict:
    inq, tri, realtor = payload["inquiry"], payload["triage"], payload["realtor"]
    listing = payload.get("own_listing")
    own = isinstance(listing, dict)
    sms = payload.get("reply_channel") == "sms"
    hi = f"Hi {_first_name(payload)}{'!' if sms else ','}"
    addr = inq.get("property_address") or (listing.get("address") if own else None)
    about = f" about {addr}" if addr else ""
    answered: list[str] = []
    deferred = list(tri.get("questions") or [])
    intent = tri.get("intent")
    avail = realtor.get("showing_availability") or "this week"

    if intent == "showing_request":
        if own and listing.get("status") in ("active", "coming_soon"):
            body = f"Thanks for reaching out{about}. It's still available, and I'd be glad to show it to you. My openings are {avail[:1].lower() + avail[1:]}. What time works best?"
            answered = [f"Availability (listing status: {listing.get('status')})", "Showing times (from your availability)"]
            deferred = [q for q in deferred if not re.search(r"available|see|show|tour|visit", q, re.I)]
        else:
            body = f"Thanks for reaching out{about}. I'd be glad to set up a showing. I'll confirm availability with the listing agent and get back to you with times shortly."
    elif intent == "offer_or_negotiation":
        body = f"Thanks for the message{about}. Let's talk through the numbers together; I'll call you shortly."
    elif intent == "follow_up_existing":
        body = "Thanks for the nudge, and sorry for the wait. I'm on it and will get back to you shortly."
    elif intent == "seller_inquiry":
        body = "Thanks for reaching out about selling. I'd be glad to put together a market analysis for you. I'll be in touch shortly to set up a time to talk."
    elif intent == "financing_question":
        body = "Good question. Financing depends on your situation, so I'll connect you with a lender I trust who can walk you through it."
    else:
        body = f"Thanks for reaching out{about}. I'll look into your question{'s' if len(deferred) > 1 else ''} and get back to you shortly."

    if any(w in inq.get("message", "").lower() for w in FAIR_HOUSING):
        body += " I can't characterize neighborhoods or schools, but the local police department publishes crime data and the school district's website has information on its schools."
        answered.append("Neighborhood and schools: pointed to objective sources")
        deferred = [q for q in deferred if not any(w in q.lower() for w in FAIR_HOUSING)]

    if sms:
        text = f"{hi} {body}"
        if len(text) > 300:
            text = text[:297].rsplit(" ", 1)[0] + "..."
        subject = None
    else:
        text = f"{hi}\n\n{body}\n\n{realtor.get('signature') or realtor.get('name')}"
        subject = "Re: " + (inq.get("subject") or (addr or "your inquiry"))
    return {"subject": subject, "body": text, "answered_questions": answered, "deferred_questions": deferred}


def _block(**kw):
    return NS(**kw)


def _response(content, stop_reason, prompt_chars: int):
    return NS(content=content, stop_reason=stop_reason,
              usage=NS(input_tokens=prompt_chars // 4, output_tokens=60))


class MockAnthropic:
    """Drop-in for `anthropic.Anthropic()` covering the calls this project makes."""

    def __init__(self):
        self.messages = self
        self.calls = 0

    def create(self, **kw: Any):
        self.calls += 1
        messages = kw["messages"]
        forced = (kw.get("tool_choice") or {}).get("name")
        first = messages[0]["content"]
        chars = len(json.dumps(messages, default=str))
        if forced == "record_triage":
            data = mock_triage(json.loads(first))
            return _response([_block(type="tool_use", id="mock_t", name=forced, input=data)], "tool_use", chars)
        if forced == "draft_reply":
            data = mock_draft(json.loads(first))
            return _response([_block(type="tool_use", id="mock_d", name=forced, input=data)], "tool_use", chars)
        return self._agent_turn(messages, chars)

    def _agent_turn(self, messages, chars):
        """The agent loop: ask for a few tools once, then summarize what came back."""
        last = messages[-1]
        if last["role"] == "user" and isinstance(last["content"], str):
            calls = [("list_deals", {}), ("search_contacts", {"not_contacted_in_days": 14}),
                     ("list_recent_activity", {"days": 7}), ("list_listings", {"status": "active"})]
            blocks = [_block(type="tool_use", id=f"mock_{i}", name=n, input=a) for i, (n, a) in enumerate(calls)]
            return _response(blocks, "tool_use", chars)
        results = {}
        for r in last["content"]:
            try:
                results[r["tool_use_id"]] = json.loads(r["content"])
            except Exception:
                pass
        deals = results.get("mock_0", {}).get("deals", [])
        stale = results.get("mock_1", {}).get("contacts", [])
        recent = results.get("mock_2", {}).get("activities", [])
        listings = results.get("mock_3", {}).get("listings", [])
        lines = ["(Mock briefing: built from your data by rules, not by Claude. Add an API key for the real thing.)", ""]
        open_deals = [d for d in deals if d.get("stage") not in ("closed", "lost")]
        lines.append(f"Deals: {len(open_deals)} open.")
        for d in sorted(open_deals, key=lambda d: d.get("expected_close_on") or "9999")[:5]:
            lines.append(f"- {d.get('contact_name')}: {d.get('stage')}, close {d.get('expected_close_on') or 'n/a'}. Next: {d.get('next_step') or 'n/a'}")
        lines.append("")
        lines.append(f"Gone quiet (14+ days): {len(stale)}.")
        for c in stale[:6]:
            days = c.get("days_since_contact")
            lines.append(f"- {c['name']} ({c['stage']}): {'never contacted' if days is None else f'{days} days'}")
        lines.append("")
        lines.append(f"Activity in the last 7 days: {len(recent)} items.")
        for a in recent[:5]:
            lines.append(f"- {a.get('occurred_on')} {a.get('contact_name')}: {a.get('summary')}")
        lines.append("")
        lines.append(f"Active listings: {len(listings)}.")
        for l in listings:
            lines.append(f"- {l.get('address')}: {l.get('days_on_market')} days on market")
        return _response([_block(type="text", text="\n".join(lines))], "end_turn", chars)
