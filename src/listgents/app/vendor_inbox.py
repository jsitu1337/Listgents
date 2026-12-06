"""Vendor replies: match an inbound email or text to the quote it answers, read it with Claude,
and apply it (record the quote, note a pass, confirm a booking) or hand it to the realtor.

Flow:
  webhook -> ingest.py stores the raw message and, when the sender is one of the realtor's vendors
  (or the address carries a quote tag), calls `store_reply` -> VendorMessage + job
  worker -> `process_vendor_reply`: match -> read -> apply or send to review

Matching, most reliable first:
  tag        the reply went to leads+<realtor>--q<quote-id-prefix>@..., set as Reply-To on our emails
  only_open  the vendor has exactly one open request or booking
  address    the message names one listing's street number and street
  model      Claude picked one of the vendor's open requests from the wording
  realtor    the realtor picked it in the review queue

Nothing is applied automatically unless the reading is confident and passes the guardrails below;
everything else goes to the realtor's "Vendor replies to check" queue.
"""

from __future__ import annotations

import json
import re
import secrets as _secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from listgents.app import coordinator as co
from listgents.app.db import (
    Action, Channel, CoordListing, CoordTask, Job, Nudge, Quote, RawMessage, Realtor, Vendor, VendorMessage,
    log_event, now,
)
from listgents.app.seed import e164
from listgents.prompts import load as load_prompt
from listgents.dates import fmt

TAG_SEP = "--q"
TAG_LEN = 10
MIN_AMOUNT, MAX_AMOUNT = 25, 100_000
OPEN_QUOTE = ("requested", "received", "accepted")
INTENTS = ["quote", "decline", "confirm", "reschedule", "question", "other"]

READ_TOOL = {
    "name": "record_vendor_reply",
    "description": "Record what a home-prep vendor's reply to a realtor says.",
    "input_schema": {
        "type": "object",
        "properties": {
            "quote_ref": {"type": ["string", "null"],
                          "description": "The ref of the open request this reply is about, or null if you can't tell."},
            "intent": {"type": "string", "enum": INTENTS,
                       "description": "quote = gives a price; decline = can't or won't do it; confirm = confirms a "
                                      "booked job; reschedule = asks to change a booked date; question = asks "
                                      "something before quoting; other = anything else."},
            "amount": {"type": ["integer", "null"],
                       "description": "Total price in whole US dollars for the requested scope. For a range, the "
                                      "top of the range. Null if no price is given."},
            "amount_is_range": {"type": "boolean"},
            "earliest_date": {"type": ["string", "null"],
                              "description": "YYYY-MM-DD: the earliest start date offered, or the new date asked "
                                           "for when rescheduling. Resolve weekdays and 'tomorrow' against today."},
            "duration_days": {"type": ["integer", "null"], "description": "Working days the job takes, if stated."},
            "includes": {"type": ["string", "null"], "description": "What the price covers or leaves out, briefly."},
            "question": {"type": ["string", "null"], "description": "The vendor's question, if any, in one line."},
            "summary": {"type": "string", "description": "One plain sentence for the realtor."},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"],
                           "description": "high only when the price, date and which request it answers are all "
                                          "unambiguous."},
        },
        "required": ["quote_ref", "intent", "amount", "amount_is_range", "earliest_date", "duration_days",
                     "includes", "question", "summary", "confidence"],
    },
}

SYSTEM = load_prompt("vendor_reply")


# --- addresses and routing -------------------------------------------------------------

def reply_tag(realtor_hash: str, quote_id: str) -> str:
    return f"{realtor_hash}{TAG_SEP}{quote_id[:TAG_LEN]}"


def split_hash(mailbox_hash: str | None) -> tuple[str | None, str | None]:
    if not mailbox_hash:
        return None, None
    if TAG_SEP in mailbox_hash:
        base, tag = mailbox_hash.split(TAG_SEP, 1)
        return base, (tag if re.fullmatch(r"[0-9a-f]{6,32}", tag) else None)
    return mailbox_hash, None


def reply_address(db: Session, cfg, realtor_id: str, quote_id: str | None) -> str | None:
    """Reply-To for a vendor email, so the answer comes back tagged with its quote."""
    if not quote_id or not cfg.inbound_address:
        return None
    return cfg.inbound_address_for(reply_tag(inbound_hash(db, realtor_id), quote_id))


def inbound_hash(db: Session, realtor_id: str) -> str:
    """The agent's private code in reply addresses (reply+<code>--q<quote>@...). Accounts get one the
    first time they email a vendor, so replies always route back to the right agent."""
    ch = db.scalar(select(Channel).where(Channel.realtor_id == realtor_id, Channel.kind == "email_inbound"))
    if ch is None:
        ch = Channel(realtor_id=realtor_id, kind="email_inbound", value=_secrets.token_hex(5))
        db.add(ch)
        db.flush()
    return ch.value


def vendor_by_email(db: Session, realtor_id: str, addr: str | None) -> Vendor | None:
    if not addr:
        return None
    return db.scalar(select(Vendor).where(Vendor.realtor_id == realtor_id, Vendor.email == addr.strip().lower()))


def vendor_by_phone(db: Session, realtor_id: str, phone: str | None) -> Vendor | None:
    p = e164(phone)
    if not p:
        return None
    return db.scalar(select(Vendor).where(Vendor.realtor_id == realtor_id, Vendor.phone == p))


def quote_by_tag(db: Session, realtor_id: str, tag: str | None) -> Quote | None:
    if not tag:
        return None
    return db.scalar(select(Quote).where(Quote.realtor_id == realtor_id, Quote.id.startswith(tag)).limit(1))


_QUOTED = re.compile(r"^\s*(On .{5,200}wrote:|-{2,}\s*Original Message|From:\s.+|Sent from my \w+)", re.I | re.M)


def strip_quoted(body: str) -> str:
    """Keep only the new text of a reply."""
    m = _QUOTED.search(body or "")
    text = body[:m.start()] if m else (body or "")
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(">"))
    return text.strip() or (body or "").strip()


def store_reply(db: Session, realtor: Realtor, raw: RawMessage | None, vendor: Vendor, channel: str,
                body: str, subject: str | None = None, tag: str | None = None) -> VendorMessage:
    vm = VendorMessage(realtor_id=realtor.id, vendor_id=vendor.id, raw_message_id=raw.id if raw else None,
                       channel=channel, subject=subject, body=body[:20000], ref_hint=tag)
    db.add(vm)
    db.flush()
    db.add(Job(kind="process_vendor_reply", ref_id=vm.id))
    log_event(db, "vendor_reply_received", "webhook", realtor.id, None, vendor_id=vendor.id,
              vendor_message_id=vm.id, channel=channel)
    return vm


# --- reading -------------------------------------------------------------------------------

@dataclass
class Candidate:
    quote: Quote
    task: CoordTask
    listing: CoordListing

    @property
    def ref(self) -> str:
        return self.quote.id[:TAG_LEN]

    def brief(self) -> dict:
        return {"ref": self.ref, "address": self.listing.address, "city": self.listing.city,
                "job": self.task.title, "scope": co.scope_text(self.task), "details": self.task.notes,
                "about_the_home": self.listing.context_summary,
                "status": "booked" if self.quote.status == "accepted" else "asked for a quote",
                "booked_start": self.task.start.isoformat() if self.quote.status == "accepted" and self.task.start else None,
                "booked_price": self.task.cost if self.quote.status == "accepted" else None}


def candidates(db: Session, vm: VendorMessage) -> list[Candidate]:
    out = []
    for q in db.scalars(select(Quote).where(Quote.vendor_id == vm.vendor_id, Quote.realtor_id == vm.realtor_id,
                                            Quote.status.in_(OPEN_QUOTE)).order_by(Quote.requested_at.desc())):
        t = db.get(CoordTask, q.task_id)
        if t.status in ("skipped", "done"):
            continue
        l = db.get(CoordListing, t.listing_id)
        if l.stage == "closed":
            continue
        out.append(Candidate(q, t, l))
    return out


def _address_match(text: str, cands: list[Candidate]) -> list[Candidate]:
    t = text.lower()
    hits = []
    for c in cands:
        parts = c.listing.address.lower().split()
        if len(parts) >= 2 and parts[0] in re.findall(r"\b\d+\b", t) and parts[1] in t:
            hits.append(c)
    return hits


def read_reply(llm, settings, vm: VendorMessage, vendor: Vendor, cands: list[Candidate], today: date) -> dict:
    from listgents.inbox.llm import call_structured

    payload = {"today": today.isoformat(), "weekday": today.strftime("%A"),
               "vendor": {"name": vendor.name, "company": vendor.company, "trade": co.TRADES.get(vendor.trade)},
               "open_requests": [c.brief() for c in cands],
               "message": {"channel": vm.channel, "subject": vm.subject, "text": vm.body}}
    data, _ = call_structured(llm, settings, system=SYSTEM, user=json.dumps(payload), tool=READ_TOOL, max_tokens=800)
    return data


def _parse_date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


# --- applying --------------------------------------------------------------------------------

def _done(vm: VendorMessage, status: str, outcome: str) -> VendorMessage:
    vm.status, vm.outcome, vm.handled_at = status, outcome, now()
    return vm


def _quote_problems(reading: dict, quote: Quote, today: date) -> list[str]:
    probs = []
    amount = reading.get("amount")
    if amount is None:
        probs.append("no price given")
    elif not (MIN_AMOUNT <= amount <= MAX_AMOUNT):
        probs.append(f"${amount:,} looks wrong")
    if reading.get("amount_is_range"):
        probs.append("gave a price range")
    d = _parse_date(reading.get("earliest_date"))
    if d and d < today:
        probs.append(f"date {fmt(d, '%b %-d')} is in the past")
    if reading.get("confidence") != "high":
        probs.append("the wording was unclear")
    if quote.status == "accepted":
        probs.append("this vendor is already booked, so a new price needs your OK")
    return probs


def apply_reading(db: Session, svc, realtor: Realtor, vm: VendorMessage, c: Candidate | None,
                  reading: dict, today: date) -> VendorMessage:
    vendor = db.get(Vendor, vm.vendor_id)
    vname = vendor.company or vendor.name
    intent = reading.get("intent", "other")
    vm.reading = reading
    if c is None:
        return _done(vm, "review", "Couldn't tell which listing this is about." if candidates(db, vm)
                     else f"No open request or booking with {vname}.")
    vm.quote_id, vm.task_id, vm.listing_id = c.quote.id, c.task.id, c.listing.id
    where = f"{c.task.title} at {c.listing.address}"

    if intent == "quote":
        probs = _quote_problems(reading, c.quote, today)
        if c.quote.status == "accepted" and reading.get("amount"):
            _urgent(db, realtor, vm, c, "price_change",
                    f"{vname} now says ${reading['amount']:,} for {where} (booked at "
                    f"${c.task.cost or 0:,}).")
        if probs:
            return _done(vm, "review", f"Price for {where} to confirm: " + "; ".join(probs) + ".")
        earliest = _parse_date(reading.get("earliest_date"))
        result = co.receive_quote(db, svc, realtor, c.quote, reading["amount"], earliest,
                                  reading.get("duration_days"), reading.get("includes"), vm.body[:2000], today=today)
        msg = f"Quote recorded for {where}: ${reading['amount']:,}" + (f", earliest {fmt(earliest, '%a %b %-d')}" if earliest else "") + "."
        if result.booked:
            msg += " " + result.reason
        return _done(vm, "applied", msg)

    if intent == "decline":
        if c.quote.status == "accepted":
            day = fmt(c.task.start, "%a %b %-d") if c.task.start else "the booked date"
            _urgent(db, realtor, vm, c, "backed_out",
                    f"{vname} says they can't do {c.task.title.lower()} at {c.listing.address} ({day}).")
            return _done(vm, "review", f"{vname} is booked for {where} but says they can't do it.")
        c.quote.status = "passed"
        msg = f"{vname} passed on {where}."
        still_open = db.scalars(select(Quote).where(Quote.task_id == c.task.id,
                                                    Quote.status.in_(("draft", "requested", "received")))).first()
        if not still_open and c.task.status not in ("booked", "done"):
            try:
                acts = co.draft_quote_requests(db, realtor, c.task, today, svc=svc)
                names = ", ".join(a.to_name for a in acts)
                msg += f" Asked {names} instead." if any(a.auto for a in acts) else f" Drafted requests to {names}."
            except co.CoordError:
                msg += " No other vendors of that trade on your list."
        log_event(db, "vendor_passed", "worker", realtor.id, None, listing_id=c.listing.id, task=c.task.key,
                  vendor_id=vendor.id)
        return _done(vm, "applied", msg)

    if intent == "confirm":
        if c.quote.status == "accepted":
            log_event(db, "vendor_confirmed", "worker", realtor.id, None, listing_id=c.listing.id, task=c.task.key,
                      vendor_id=vendor.id)
            return _done(vm, "applied", f"{vname} confirmed {where} for {fmt(c.task.start, '%a %b %-d')}.")
        return _done(vm, "read", f"{vname}: {reading.get('summary') or 'noted'}")

    if intent == "reschedule":
        d = _parse_date(reading.get("earliest_date"))
        ask = f" to {fmt(d, '%a %b %-d')}" if d else ""
        return _done(vm, "review", f"{vname} wants to move {where}{ask}.")

    if intent == "question":
        q = reading.get("question") or reading.get("summary") or "a question"
        co._add_action(db, realtor, c.listing, "vendor_reply",
                       f"Hi {co.hi(vendor)},\n\n\n\n{co._sign(realtor)}",
                       why=f"Answer {vname}: {q}", task=c.task, vendor=vendor, quote=c.quote,
                       subject=f"Re: {c.task.title} at {c.listing.address}")
        return _done(vm, "applied", f"{vname} asked: {q} A reply is waiting for you to fill in.")

    return _done(vm, "review", f"{vname}: {reading.get('summary') or 'see message'}")


def _urgent(db: Session, realtor: Realtor, vm: VendorMessage, c: Candidate, kind: str, text: str) -> None:
    """A heads-up the agent gets by text right away (see alerts.py)."""
    key = f"{kind}:{vm.id}"
    if db.scalar(select(Nudge).where(Nudge.realtor_id == realtor.id, Nudge.key == key)) is None:
        db.add(Nudge(realtor_id=realtor.id, key=key, kind=kind, audience="realtor", text=text, status="open",
                     listing_id=c.listing.id, task_id=c.task.id, quote_id=c.quote.id))
        db.flush()


def local_today(cfg) -> date:
    try:
        return datetime.now(ZoneInfo(cfg.timezone)).date()
    except Exception:
        return date.today()


def process_vendor_reply(db: Session, svc, vm_id: str, today: date | None = None) -> VendorMessage:
    from listgents.app.service import llm_settings

    vm = db.get(VendorMessage, vm_id)
    if vm is None:
        raise LookupError(f"No vendor message {vm_id}")
    if vm.status not in ("received", "processing"):
        return vm
    today = today or local_today(svc.cfg)
    vm.status = "processing"
    db.flush()
    realtor = db.get(Realtor, vm.realtor_id)
    vendor = db.get(Vendor, vm.vendor_id)
    cands = candidates(db, vm)
    match: Candidate | None = None
    tagged = quote_by_tag(db, realtor.id, vm.ref_hint)
    if tagged:
        match = next((c for c in cands if c.quote.id == tagged.id), None)
        vm.matched_by = "tag" if match else None
    if match is None and len(cands) == 1:
        match, vm.matched_by = cands[0], "only_open"
    if match is None and len(cands) > 1:
        hits = _address_match(f"{vm.subject or ''} {vm.body}", cands)
        if len(hits) == 1:
            match, vm.matched_by = hits[0], "address"
    from listgents.app.costs import metered

    listings = {c.listing.id for c in ([match] if match else cands)}
    with metered(db, realtor.id, next(iter(listings)) if len(listings) == 1 else None, "vendor_reply") as meter:
        reading = read_reply(svc.llm, llm_settings(svc.cfg), vm, vendor, [match] if match else cands,
                             today) if cands else {
            "intent": "other", "summary": "No open request with this vendor.", "confidence": "low"}
    if match is None and cands:
        ref = reading.get("quote_ref")
        match = next((c for c in cands if ref and c.ref == ref), None)
        if match:
            vm.matched_by = "model"
            if reading.get("confidence") == "high" and reading.get("intent") == "quote":
                reading["confidence"] = "medium"  # a model-picked match always gets a human look
    apply_reading(db, svc, realtor, vm, match, reading, today)
    meter.assign(match.listing.id if match else vm.listing_id)
    log_event(db, f"vendor_reply_{vm.status}", "worker", realtor.id, None, listing_id=vm.listing_id,
              vendor_message_id=vm.id, intent=reading.get("intent"), matched_by=vm.matched_by)
    db.commit()
    from listgents.app.alerts import notify_pending

    if notify_pending(db, svc, realtor):
        db.commit()
    return vm


# --- the realtor's review actions ---------------------------------------------------------------

def resolve_as_quote(db: Session, svc, realtor: Realtor, vm: VendorMessage, quote: Quote, amount: int,
                     earliest: date | None, duration_days: int | None, today: date) -> co.AutoResult:
    if quote.vendor_id != vm.vendor_id:
        raise co.CoordError("That request went to a different vendor.")
    if quote.status == "accepted":
        task = db.get(CoordTask, quote.task_id)
        task.cost = amount
        _done(vm, "applied", f"Booked price updated to ${amount:,} by you.")
        result = co.AutoResult(False, "Price updated.")
    elif quote.status in ("requested", "received", "passed"):
        result = co.receive_quote(db, svc, realtor, quote, amount, earliest, duration_days,
                                  (vm.reading or {}).get("includes"), vm.body[:2000], today=today)
        _done(vm, "applied", f"Quote recorded by you: ${amount:,}." + (f" {result.reason}" if result.booked else ""))
    else:
        raise co.CoordError("That request is no longer open.")
    task = db.get(CoordTask, quote.task_id)
    vm.quote_id, vm.task_id, vm.listing_id, vm.matched_by = quote.id, task.id, task.listing_id, vm.matched_by or "realtor"
    log_event(db, "vendor_reply_resolved", f"realtor:{realtor.id}", realtor.id, None, listing_id=task.listing_id,
              vendor_message_id=vm.id, amount=amount)
    return result


def resolve_move(db: Session, realtor: Realtor, vm: VendorMessage, new_start: date, today: date) -> list[Action]:
    if not vm.task_id:
        raise co.CoordError("Pick which job this is about first.")
    task = db.get(CoordTask, vm.task_id)
    acts = co.move_task(db, realtor, task, new_start, today)
    # The vendor asked for this date, so their own "can we move" note isn't needed.
    for a in acts:
        if a.kind == "reschedule" and a.vendor_id == vm.vendor_id and a.task_id == task.id:
            a.status, a.decided_at = "dismissed", now()
    _done(vm, "applied", f"Moved {task.title.lower()} to {fmt(new_start, '%a %b %-d')} as the vendor asked.")
    return acts


def resolve_read(db: Session, realtor: Realtor, vm: VendorMessage) -> None:
    _done(vm, "read", vm.outcome or "Marked read.")


def thread_for_task(db: Session, task: CoordTask) -> list[dict]:
    """Messages to and from vendors about one task, oldest first."""
    items = []
    for a in db.scalars(select(Action).where(Action.task_id == task.id, Action.status == "sent")):
        items.append({"at": a.decided_at or a.created_at, "dir": "out", "who": a.to_name, "kind": a.kind,
                      "body": a.body, "auto": a.auto, "channel": a.channel})
    for vm in db.scalars(select(VendorMessage).where(VendorMessage.task_id == task.id)):
        v = db.get(Vendor, vm.vendor_id)
        items.append({"at": vm.received_at, "dir": "in", "who": v.company or v.name, "kind": vm.status,
                      "body": vm.body, "outcome": vm.outcome, "channel": vm.channel})
    return sorted(items, key=lambda i: i["at"])
