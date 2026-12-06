"""What Listgents learns from each finished listing.

When an agent marks a listing complete, a background job reviews it once:
- plain counting works out how each vendor did (did they reply, how fast, did they finish the job) and which
  checklist items the agent added or took off compared with their usual checklist;
- one model call reads the drafts the agent edited before sending, plus their notes, for how they write.

Each finding becomes or strengthens a lesson in the agent's playbook. A lesson counts each listing once, so
reviewing again or reopening a listing never inflates it. A lesson the next listing goes against loses a
point and disappears at zero. Agents see every lesson on the "What Listgents learned" page and can turn one
off or forget it. For now lessons are a record only: nothing reads them to change what Listgents does.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from statistics import median

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from listgents.app import coordinator as co
from listgents.app.db import (Action, CoordListing, CoordTask, Job, PlaybookLesson, Realtor, Vendor, VendorMessage,
                              log_event, now)
from listgents.prompts import load as load_prompt

LEARNED_AT = 2  # listings that must agree before a lesson counts as learned
MAX_EDITS = 8
SYSTEM = load_prompt("listing_review")
KINDS = {"vendor": "Your vendors", "checklist": "Your checklist", "writing": "How you write",
         "habit": "How you run a listing"}
AI_KINDS = ("writing", "habit")

TOOL = {
    "name": "record_lessons",
    "description": "Record what this finished listing shows about how the agent works.",
    "input_schema": {
        "type": "object",
        "properties": {
            "lessons": {"type": "array", "items": {"type": "object", "properties": {
                "kind": {"type": "string", "enum": list(AI_KINDS)},
                "key": {"type": "string", "description": "Short kebab-case slug, like short-messages."},
                "text": {"type": "string", "description": "One sentence in second person."},
                "same_as": {"type": "string", "description": "Key of the matching known lesson, or empty."}},
                "required": ["kind", "key", "text"]}},
            "contradicted": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["lessons", "contradicted"],
    },
}


def queue_review(db: Session, listing: CoordListing) -> bool:
    """Queue the once-per-listing review. False if it's already reviewed or waiting."""
    if listing.reviewed_at is not None:
        return False
    waiting = db.scalar(select(func.count()).select_from(Job).where(
        Job.kind == "review_listing", Job.ref_id == listing.id, Job.status.in_(("queued", "running"))))
    if waiting:
        return False
    db.add(Job(kind="review_listing", ref_id=listing.id))
    return True


def learned(lesson: PlaybookLesson) -> bool:
    return lesson.evidence >= LEARNED_AT


def lessons_for(db: Session, realtor_id: str) -> dict[str, list[PlaybookLesson]]:
    """The agent's lessons grouped by kind, strongest first."""
    rows = db.scalars(select(PlaybookLesson).where(PlaybookLesson.realtor_id == realtor_id)
                      .order_by(PlaybookLesson.evidence.desc(), PlaybookLesson.last_seen.desc())).all()
    out: dict[str, list[PlaybookLesson]] = {k: [] for k in KINDS}
    for r in rows:
        out.setdefault(r.kind, []).append(r)
    return out


# --- the review ---------------------------------------------------------------------------------

def review_listing(db: Session, svc, listing_id: str) -> list[PlaybookLesson]:
    listing = db.get(CoordListing, listing_id)
    if listing is None or listing.stage != "closed" or listing.reviewed_at is not None:
        return []
    realtor = db.get(Realtor, listing.realtor_id)
    touched = _vendor_lessons(db, realtor, listing) + _checklist_lessons(db, realtor, listing)
    touched += _ai_lessons(db, svc, realtor, listing)
    listing.reviewed_at = now()
    log_event(db, "listing_reviewed", "worker", realtor.id, None, listing_id=listing.id,
              lessons=[f"{x.kind}:{x.key}" for x in touched])
    return touched


def _upsert(db: Session, realtor: Realtor, listing: CoordListing, kind: str, key: str, text: str,
            data: dict | None = None, source: str = "stats") -> PlaybookLesson:
    row = db.scalar(select(PlaybookLesson).where(PlaybookLesson.realtor_id == realtor.id,
                                                 PlaybookLesson.kind == kind, PlaybookLesson.key == key))
    if row is None:
        row = PlaybookLesson(realtor_id=realtor.id, kind=kind, key=key, text=text, evidence=1, data=data,
                             listing_ids=[listing.id], source=source, first_seen=now(), last_seen=now())
        db.add(row)
        db.flush()
        return row
    ids = list(row.listing_ids or [])
    if listing.id not in ids:
        ids.append(listing.id)
        row.evidence += 1
    row.listing_ids, row.text, row.last_seen = ids, text, now()
    if data is not None:
        row.data = data
    return row


def _weaken(db: Session, realtor: Realtor, listing: CoordListing, kind: str, key: str) -> PlaybookLesson | None:
    """This listing went the other way: one point off, gone at zero."""
    row = db.scalar(select(PlaybookLesson).where(PlaybookLesson.realtor_id == realtor.id,
                                                 PlaybookLesson.kind == kind, PlaybookLesson.key == key))
    if row is None or listing.id in (row.listing_ids or []):
        return None
    row.evidence -= 1
    if row.evidence <= 0:
        db.delete(row)
        return None
    row.listing_ids = [*(row.listing_ids or []), f"-{listing.id}"]
    return row


# vendors: who replies, how fast, who finishes the job

def _hours(h: float) -> str:
    if h < 1:
        return "within the hour"
    if h < 36:
        return f"in about {round(h)} hour{'s' if round(h) != 1 else ''}"
    return f"in about {round(h / 24)} days"


def vendor_text(v: Vendor, d: dict) -> str:
    who = v.company or v.name
    trade = co.TRADES.get(v.trade, v.trade).lower() if v.trade else ""
    head = f"{who}{f' ({trade})' if trade else ''}"
    if not d["replied"]:
        return f"{head} didn't reply to {d['asked']} of {d['asked']} requests."
    s = f"{head} replied to {d['replied']} of {d['asked']} requests"
    if d.get("hours"):
        s += f", usually {_hours(median(d['hours']))}"
    if d.get("done"):
        s += f", and finished {d['done']} job{'s' if d['done'] != 1 else ''}"
    elif d.get("booked"):
        s += f", and was booked {d['booked']} time{'s' if d['booked'] != 1 else ''}"
    return s + "."


def _vendor_lessons(db: Session, realtor: Realtor, listing: CoordListing) -> list[PlaybookLesson]:
    sent = db.scalars(select(Action).where(Action.listing_id == listing.id, Action.vendor_id.is_not(None),
                                           Action.kind == "quote_request", Action.status == "sent")).all()
    first_ask: dict[str, datetime] = {}
    for a in sent:
        at = a.decided_at or a.created_at
        if a.vendor_id not in first_ask or at < first_ask[a.vendor_id]:
            first_ask[a.vendor_id] = at
    tasks = db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id)).all()
    out = []
    for vid, asked_at in first_ask.items():
        v = db.get(Vendor, vid)
        if v is None:
            continue
        first_reply = db.scalar(select(func.min(VendorMessage.received_at)).where(
            VendorMessage.vendor_id == vid, VendorMessage.listing_id == listing.id,
            VendorMessage.received_at >= asked_at))
        mine = [t for t in tasks if t.vendor_id == vid]
        old = db.scalar(select(PlaybookLesson).where(PlaybookLesson.realtor_id == realtor.id,
                                                     PlaybookLesson.kind == "vendor", PlaybookLesson.key == vid))
        if old is not None and listing.id in (old.listing_ids or []):
            out.append(old)
            continue
        d = dict((old.data if old else None) or {"asked": 0, "replied": 0, "hours": [], "booked": 0, "done": 0})
        d["asked"] += 1
        if first_reply is not None:
            d["replied"] += 1
            d["hours"] = [*d.get("hours", []), round((first_reply - asked_at).total_seconds() / 3600, 1)][-10:]
        d["booked"] += sum(t.status in ("booked", "done") for t in mine)
        d["done"] += sum(t.status == "done" for t in mine)
        out.append(_upsert(db, realtor, listing, "vendor", vid, vendor_text(v, d), d))
    return out


# checklist: what the agent adds or takes off compared with their usual checklist

def _checklist_lessons(db: Session, realtor: Realtor, listing: CoordListing) -> list[PlaybookLesson]:
    usual = co.default_items(co.settings_for(db, realtor.id))
    tasks = {t.key: t for t in db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id))}
    if not tasks:
        return []
    out = []
    for item in co.OPTIONAL:
        t = tasks.get(item.key)
        on = t is not None and t.status != "skipped"
        title = item.title.lower()
        if on and item.key not in usual:
            out.append(_upsert(db, realtor, listing, "checklist", f"adds:{item.key}",
                               f"You add {title} even though it isn't on your usual checklist."))
            _weaken(db, realtor, listing, "checklist", f"skips:{item.key}")
        elif not on and item.key in usual:
            out.append(_upsert(db, realtor, listing, "checklist", f"skips:{item.key}",
                               f"You take {title} off the checklist."))
            _weaken(db, realtor, listing, "checklist", f"adds:{item.key}")
        else:
            for k in (f"adds:{item.key}", f"skips:{item.key}"):
                _weaken(db, realtor, listing, "checklist", k)
    return out


# writing and habits: one model call on the drafts the agent changed, plus their notes

def payload(db: Session, realtor: Realtor, listing: CoordListing) -> dict:
    edits = db.scalars(select(Action).where(Action.listing_id == listing.id, Action.status == "sent",
                                            Action.original_body.is_not(None))
                       .order_by(Action.decided_at).limit(MAX_EDITS)).all()
    known = db.scalars(select(PlaybookLesson).where(PlaybookLesson.realtor_id == realtor.id,
                                                    PlaybookLesson.kind.in_(AI_KINDS))).all()
    return {
        "edits": [{"kind": a.kind, "channel": a.channel, "ai_draft": a.original_body[:1500],
                   "sent": a.body[:1500]} for a in edits],
        "notes": (listing.context or "")[:3000],
        "known": [{"key": k.key, "kind": k.kind, "text": k.text, "listings": k.evidence} for k in known],
    }


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:60]


def _ai_lessons(db: Session, svc, realtor: Realtor, listing: CoordListing) -> list[PlaybookLesson]:
    p = payload(db, realtor, listing)
    if not p["edits"] and not p["notes"].strip():
        return []  # nothing to read: no model call
    from listgents.app.service import llm_settings
    from listgents.inbox.llm import call_structured

    from listgents.app.costs import metered

    with metered(db, realtor.id, listing.id, "listing_review"):
        data, _ = call_structured(svc.llm, llm_settings(svc.cfg), system=SYSTEM, user=json.dumps(p),
                                  tool=TOOL, max_tokens=1200)
    known = {k["key"]: k["kind"] for k in p["known"]}
    out = []
    for item in (data.get("lessons") or [])[:5]:
        kind, text = item.get("kind"), " ".join(str(item.get("text") or "").split())
        if kind not in AI_KINDS or not 8 <= len(text) <= 240:
            continue
        key = item.get("same_as") if item.get("same_as") in known else _slug(item.get("key") or text)
        if not key:
            continue
        kind = known.get(key, kind)
        out.append(_upsert(db, realtor, listing, kind, key, text, source="ai"))
    hit = {x.key for x in out}
    for key in data.get("contradicted") or []:
        if key in known and key not in hit:
            _weaken(db, realtor, listing, known[key], key)
    return out


def mock_lessons(p: dict) -> dict:
    """The stand-in model: notices shorter messages and a changed sign-off."""
    lessons = []
    edits = p.get("edits") or []
    if edits and sum(len(e["sent"]) < 0.8 * len(e["ai_draft"]) for e in edits) * 2 >= len(edits):
        lessons.append({"kind": "writing", "key": "shorter-messages",
                        "text": "You keep messages shorter than the drafts.", "same_as": ""})
    ends = {e["sent"].strip().splitlines()[-1].strip() for e in edits if e["sent"].strip()}
    drafted = {e["ai_draft"].strip().splitlines()[-1].strip() for e in edits if e["ai_draft"].strip()}
    if len(ends) == 1 and ends != drafted and len(next(iter(ends))) <= 40:
        lessons.append({"kind": "writing", "key": "sign-off",
                        "text": f"You sign off with “{next(iter(ends))}”.", "same_as": ""})
    known = {k["key"] for k in p.get("known") or []}
    for x in lessons:
        if x["key"] in known:
            x["same_as"] = x["key"]
    return {"lessons": lessons, "contradicted": []}
