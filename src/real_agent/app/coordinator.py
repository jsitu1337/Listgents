"""The listing coordinator: plans prep work, keeps the schedule, and drafts every vendor and
seller message for the realtor to approve.

The schedule is a small dependency graph. Each task starts once everything it depends on is
finished (or on the date a vendor booked, if that is later). The listing's projected go-live is
the start of the "live" task; reserve days are how many days of slack remain before the date
promised to the seller (negative means late).

Nothing here sends anything. Messages become `Action` rows with status "pending"; only
`approve_action` hands one to the outbox.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from real_agent.app.db import (
    Action, CoordListing, CoordTask, Quote, Realtor, Vendor, log_event, now,
)
from real_agent.app.senders import Outgoing

TRADES = {
    "handyman": "Handyman",
    "painter": "Painter",
    "landscaper": "Landscaper",
    "cleaner": "Cleaner",
    "stager": "Stager",
    "photographer": "Photographer",
    "sign_installer": "Sign installer",
    "inspector": "Inspector",
}

# key, title, trade, phase, duration, depends_on, scope flag (None = always included)
TEMPLATE: list[tuple] = [
    ("walkthrough", "Prep walkthrough with seller", None, "prep", 1, [], None),
    ("inspection", "Pre-listing inspection", "inspector", "prep", 1, ["walkthrough"], "inspection"),
    ("declutter", "Seller declutters and packs", None, "prep", 5, ["walkthrough"], None),
    ("repairs", "Handyman punch list", "handyman", "prep", 3, ["walkthrough", "inspection"], "repairs"),
    ("paint", "Interior paint touch-up", "painter", "prep", 4, ["repairs"], "paint"),
    ("landscaping", "Yard cleanup and fresh mulch", "landscaper", "prep", 2, ["walkthrough"], "landscaping"),
    ("clean", "Deep clean", "cleaner", "prep", 1, ["declutter", "repairs", "paint"], None),
    ("staging", "Staging install", "stager", "media", 1, ["clean"], "staging"),
    ("photos", "Photos, video and floor plan", "photographer", "media", 1, ["clean", "staging", "landscaping"], None),
    ("sign", "Sign post and lockbox", "sign_installer", "launch", 1, ["clean"], None),
    ("copy", "Listing copy and MLS input", None, "launch", 2, ["photos"], None),
    ("live", "Go live on MLS", None, "launch", 1, ["copy", "sign"], None),
]
SCOPE_OPTIONS = {
    "inspection": "Pre-listing inspection",
    "repairs": "Repairs / punch list",
    "paint": "Paint touch-up",
    "landscaping": "Yard cleanup",
    "staging": "Staging",
}
SCOPES = {
    "inspection": "a pre-listing home inspection with written report",
    "repairs": "a handyman punch list from our walkthrough (doors, fixtures, caulk, small drywall patches)",
    "paint": "interior paint touch-up in the main living areas, neutral colors",
    "landscaping": "front and back yard cleanup, trimming, and fresh mulch in the beds",
    "clean": "a move-out level deep clean of the whole home before photos",
    "staging": "staging the main living areas and primary bedroom",
    "photos": "listing photos, a short walkthrough video, and a floor plan",
    "sign": "installing a sign post and a lockbox",
}
PRICE_RANGE = {  # for the dev simulator only
    "handyman": (650, 1400), "painter": (1800, 4200), "landscaper": (450, 1200), "cleaner": (380, 750),
    "stager": (2800, 5500), "photographer": (395, 850), "sign_installer": (95, 175), "inspector": (450, 700),
}
MAX_VENDORS_PER_REQUEST = 3


class CoordError(Exception):
    pass


# --- schedule ------------------------------------------------------------------

@dataclass
class TaskView:
    task: CoordTask
    start: date
    end: date  # inclusive last day
    conflict: str | None = None  # e.g. vendor booked before a dependency finishes

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


@dataclass
class Schedule:
    listing: CoordListing
    tasks: list[TaskView]
    projected_live: date | None
    reserve_days: int | None
    first_day: date
    last_day: date
    done: int = 0
    total: int = 0
    by_key: dict[str, TaskView] = field(default_factory=dict)

    @property
    def health(self) -> str:
        if self.reserve_days is None:
            return "unset"
        if self.reserve_days < 0:
            return "late"
        if self.reserve_days <= 2:
            return "tight"
        return "on_track"

    @property
    def progress(self) -> int:
        return round(100 * self.done / self.total) if self.total else 0


def _order(tasks: list[CoordTask]) -> list[CoordTask]:
    by_key = {t.key: t for t in tasks}
    out, seen = [], set()

    def visit(t: CoordTask, stack: tuple = ()):
        if t.key in seen:
            return
        if t.key in stack:
            raise CoordError(f"Circular dependency at {t.key}")
        for d in t.depends_on or []:
            if d in by_key:
                visit(by_key[d], stack + (t.key,))
        seen.add(t.key)
        out.append(t)

    for t in sorted(tasks, key=lambda t: t.sort):
        visit(t)
    return out


def compute(db: Session, listing: CoordListing, today: date | None = None) -> Schedule:
    today = today or date.today()
    tasks = db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id)).all()
    base = listing.prep_start or today
    views: dict[str, TaskView] = {}
    for t in _order(list(tasks)):
        ready = base
        for d in t.depends_on or []:
            if d in views:
                ready = max(ready, views[d].end + timedelta(days=1))
        conflict = None
        if t.pinned and t.start:
            start = t.start
            if start < ready:
                conflict = f"Booked for {start:%b %-d}, but the work before it runs until {ready - timedelta(days=1):%b %-d}."
        else:
            start = ready
            if t.status != "done":
                start = max(start, today)
        views[t.key] = TaskView(t, start, start + timedelta(days=max(t.duration_days, 1) - 1), conflict)
    ordered = sorted(views.values(), key=lambda v: (v.start, v.task.sort))
    live = views.get("live")
    projected = live.start if live else None
    reserve = (listing.target_live - projected).days if projected and listing.target_live else None
    days = [v.start for v in ordered] + [v.end for v in ordered] + [today]
    if listing.target_live:
        days.append(listing.target_live)
    return Schedule(listing, ordered, projected, reserve, min(days), max(days),
                    done=sum(1 for t in tasks if t.status == "done"), total=len(tasks), by_key=views)


def _snapshot(db: Session, listing: CoordListing, today: date | None) -> dict[str, date]:
    s = compute(db, listing, today)
    return {k: v.start for k, v in s.by_key.items()}


# --- messages ------------------------------------------------------------------

def _sign(realtor: Realtor) -> str:
    parts = [realtor.signature or realtor.name]
    if realtor.ai_disclosure:
        parts.append(realtor.ai_disclosure)
    return "\n\n".join(parts)


def _first(name: str | None) -> str:
    return (name or "there").split()[0]


def _vendor_route(v: Vendor) -> tuple[str, str | None]:
    if v.prefers == "sms" and v.phone:
        return "sms", v.phone
    if v.email:
        return "email", v.email
    return ("sms", v.phone) if v.phone else ("email", None)


def _add_action(db: Session, realtor: Realtor, listing: CoordListing, kind: str, body: str, *,
                why: str, task: CoordTask | None = None, vendor: Vendor | None = None,
                quote: Quote | None = None, subject: str | None = None,
                to: str | None = None, to_name: str | None = None, channel: str = "email") -> Action:
    if vendor is not None:
        channel, to = _vendor_route(vendor)
        to_name = vendor.name
    a = Action(realtor_id=realtor.id, listing_id=listing.id, task_id=task.id if task else None,
               vendor_id=vendor.id if vendor else None, quote_id=quote.id if quote else None, kind=kind,
               why=why, channel=channel, to=to, to_name=to_name,
               subject=subject if channel == "email" else None, body=body)
    db.add(a)
    db.flush()
    return a


def _window(s: Schedule, task: CoordTask) -> str:
    v = s.by_key.get(task.key)
    if not v:
        return "in the next two weeks"
    if v.days == 1:
        return f"on {v.start:%a %b %-d}"
    return f"between {v.start:%a %b %-d} and {v.end + timedelta(days=3):%a %b %-d}"


def draft_quote_requests(db: Session, realtor: Realtor, task: CoordTask, today: date | None = None,
                         vendor_ids: list[str] | None = None) -> list[Action]:
    if not task.trade:
        raise CoordError("This task is done by your team, so there's no vendor to ask.")
    listing = db.get(CoordListing, task.listing_id)
    already = {q.vendor_id for q in db.scalars(select(Quote).where(Quote.task_id == task.id))}
    stmt = select(Vendor).where(Vendor.realtor_id == realtor.id, Vendor.trade == task.trade)
    vendors = [v for v in db.scalars(stmt).all() if v.id not in already]
    if vendor_ids is not None:
        vendors = [v for v in vendors if v.id in vendor_ids]
    vendors.sort(key=lambda v: (not v.preferred, v.name))
    vendors = vendors[:MAX_VENDORS_PER_REQUEST]
    if not vendors:
        raise CoordError(f"No {TRADES.get(task.trade, task.trade).lower()} on your vendor list yet. Add one first.")
    s = compute(db, listing, today)
    scope = SCOPES.get(task.key, task.title.lower())
    actions = []
    for v in vendors:
        q = Quote(realtor_id=realtor.id, task_id=task.id, vendor_id=v.id, status="draft")
        db.add(q)
        db.flush()
        body = (f"Hi {_first(v.name)},\n\nI'm getting {listing.address} ready to list and would love a quote "
                f"for {scope}. We're hoping to have it done {_window(s, task)}.\n\n"
                f"Could you send a price and your earliest available date? "
                f"{('Access: ' + listing.access_notes + chr(10) + chr(10)) if listing.access_notes else ''}"
                f"Thanks!\n\n{_sign(realtor)}")
        actions.append(_add_action(
            db, realtor, listing, "quote_request", body, task=task, vendor=v, quote=q,
            subject=f"Quote request: {task.title} at {listing.address}",
            why=f"Ask {v.company or v.name} for a price and date on {task.title.lower()}."))
    log_event(db, "quote_requests_drafted", "system", realtor.id, None, listing_id=listing.id,
              task=task.key, vendors=[v.id for v in vendors])
    return actions


def _seller_update(db: Session, realtor: Realtor, listing: CoordListing, before: date | None,
                   after: date | None, reason: str) -> Action | None:
    if not after or before == after or not listing.seller_name:
        return None
    later = before is not None and after > before
    body = (f"Hi {_first(listing.seller_name)},\n\nQuick schedule update on {listing.address}: {reason} "
            f"That moves our go-live to {after:%A, %B %-d}"
            f"{' (from ' + format(before, '%B %-d') + ')' if before else ''}. "
            f"{'Everything else stays on track, and I will keep you posted.' if later else 'Good news on timing.'}"
            f"\n\n{_sign(realtor)}")
    return _add_action(db, realtor, listing, "seller_update", body,
                       why=f"Go-live moved {'later' if later else 'earlier'}: let {listing.seller_name} know.",
                       to=listing.seller_email or listing.seller_phone, to_name=listing.seller_name,
                       channel="email" if listing.seller_email else "sms",
                       subject=f"{listing.address}: updated go-live date")


def _cascade(db: Session, realtor: Realtor, listing: CoordListing, before: dict[str, date],
             today: date | None, reason: str, skip: str | None = None) -> list[Action]:
    """After a change, move booked work that now overlaps a dependency and draft the notices."""
    actions: list[Action] = []
    for _ in range(len(before) + 1):  # each pass fixes one layer of the graph
        s = compute(db, listing, today)
        moved = False
        for v in s.tasks:
            t = v.task
            if v.conflict and t.pinned and t.status == "booked" and t.key != skip:
                ready = max((s.by_key[d].end + timedelta(days=1) for d in t.depends_on if d in s.by_key),
                            default=t.start)
                old = t.start
                t.start = ready
                moved = True
                vendor = db.get(Vendor, t.vendor_id) if t.vendor_id else None
                if vendor:
                    body = (f"Hi {_first(vendor.name)},\n\nThe work before yours at {listing.address} moved, so we "
                            f"need to shift {t.title.lower()} from {old:%a %b %-d} to {ready:%a %b %-d}. "
                            f"Does that still work for you?\n\n{_sign(realtor)}")
                    actions.append(_add_action(
                        db, realtor, listing, "reschedule", body, task=t, vendor=vendor,
                        subject=f"New date for {listing.address}: {ready:%b %-d}?",
                        why=f"{t.title} has to move {(ready - old).days} days because {reason.rstrip('.').lower()}."))
        db.flush()
        if not moved:
            break
    after = compute(db, listing, today).projected_live
    a = _seller_update(db, realtor, listing, before.get("live"), after, reason)
    if a:
        actions.append(a)
    return actions


def accept_quote(db: Session, realtor: Realtor, quote: Quote, today: date | None = None) -> list[Action]:
    if quote.status != "received":
        raise CoordError("Only a quote the vendor has replied to can be accepted.")
    task = db.get(CoordTask, quote.task_id)
    listing = db.get(CoordListing, task.listing_id)
    before = _snapshot(db, listing, today)
    s = compute(db, listing, today)
    planned = s.by_key[task.key].start
    vendor = db.get(Vendor, quote.vendor_id)
    quote.status = "accepted"
    task.vendor_id, task.cost, task.status = vendor.id, quote.amount, "booked"
    task.start, task.pinned = max(planned, quote.earliest or planned), True
    if quote.duration_days:
        task.duration_days = quote.duration_days
    actions = [_add_action(
        db, realtor, listing, "booking",
        f"Hi {_first(vendor.name)},\n\nThanks for the quote. Let's book it: {task.title.lower()} at "
        f"{listing.address} starting {task.start:%A, %B %-d}"
        f"{', for $' + format(quote.amount, ',') if quote.amount else ''}.\n\n"
        f"{('Access: ' + listing.access_notes + chr(10) + chr(10)) if listing.access_notes else ''}"
        f"I'll check in the day before.\n\n{_sign(realtor)}",
        task=task, vendor=vendor, quote=quote, subject=f"Booked: {task.title} at {listing.address}",
        why=f"Confirm {vendor.company or vendor.name} for {task.start:%b %-d}.")]
    for other in db.scalars(select(Quote).where(Quote.task_id == task.id, Quote.id != quote.id)):
        if other.status in ("requested", "received"):
            other.status = "declined"
            ov = db.get(Vendor, other.vendor_id)
            actions.append(_add_action(
                db, realtor, listing, "decline",
                f"Hi {_first(ov.name)},\n\nThank you for getting back to me on {listing.address}. We've gone "
                f"another way on this one, but I'll keep you in mind for the next listing.\n\n{_sign(realtor)}",
                task=task, vendor=ov, quote=other, subject=f"Re: {task.title} at {listing.address}",
                why=f"Close the loop with {ov.company or ov.name}."))
    if listing.stage in ("pitch", "signed"):
        listing.stage = "prep"
    db.flush()
    actions += _cascade(db, realtor, listing, before, today,
                        f"{vendor.company or vendor.name}'s first opening for {task.title.lower()} is "
                        f"{task.start:%b %-d}.", skip=task.key)
    log_event(db, "quote_accepted", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              task=task.key, quote_id=quote.id, amount=quote.amount)
    return actions


def move_task(db: Session, realtor: Realtor, task: CoordTask, new_start: date,
              today: date | None = None) -> list[Action]:
    listing = db.get(CoordListing, task.listing_id)
    before = _snapshot(db, listing, today)
    old = before.get(task.key)
    task.start, task.pinned = new_start, True
    db.flush()
    actions = []
    vendor = db.get(Vendor, task.vendor_id) if task.vendor_id else None
    if vendor and task.status == "booked" and old != new_start:
        actions.append(_add_action(
            db, realtor, listing, "reschedule",
            f"Hi {_first(vendor.name)},\n\nCould we move {task.title.lower()} at {listing.address} "
            f"from {old:%a %b %-d} to {new_start:%a %b %-d}? Let me know if that works.\n\n{_sign(realtor)}",
            task=task, vendor=vendor, subject=f"New date for {listing.address}: {new_start:%b %-d}?",
            why=f"You moved {task.title.lower()} to {new_start:%b %-d}."))
    actions += _cascade(db, realtor, listing, before, today,
                        f"{task.title} moved to {new_start:%b %-d}.", skip=task.key)
    log_event(db, "task_moved", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              task=task.key, to=new_start.isoformat())
    return actions


def complete_task(db: Session, realtor: Realtor, task: CoordTask, today: date | None = None) -> None:
    task.status = "done"
    listing = db.get(CoordListing, task.listing_id)
    if task.key == "live":
        listing.stage = "live"
    elif listing.stage in ("pitch", "signed"):
        listing.stage = "prep"
    log_event(db, "task_done", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id, task=task.key)


def approve_action(db: Session, svc, realtor: Realtor, action: Action, body: str | None = None,
                   subject: str | None = None) -> Action:
    if action.status != "pending":
        raise CoordError("This one was already handled.")
    if not action.to:
        raise CoordError(f"No email or phone on file for {action.to_name or 'this recipient'}.")
    edited = body is not None and body.strip() != action.body.strip()
    if body is not None:
        action.body = body.strip()
    if subject is not None and action.channel == "email":
        action.subject = subject.strip()
    msg = svc.outbox.send(db, realtor, Outgoing(action.channel, action.to, action.body, subject=action.subject),
                          purpose=f"coord_{action.kind}", edited=edited)
    action.message_id = msg.id
    action.status = "failed" if msg.status == "failed" else "sent"
    action.decided_at = now()
    if action.status == "sent":
        if action.kind == "quote_request" and action.quote_id:
            q = db.get(Quote, action.quote_id)
            if q.status == "draft":
                q.status, q.requested_at = "requested", now()
            task = db.get(CoordTask, action.task_id)
            if task.status == "todo":
                task.status = "requested"
    log_event(db, f"action_{action.status}", f"realtor:{realtor.id}", realtor.id, None,
              listing_id=action.listing_id, action_id=action.id, action_kind=action.kind, edited=edited)
    return action


def dismiss_action(db: Session, realtor: Realtor, action: Action) -> None:
    if action.status != "pending":
        raise CoordError("This one was already handled.")
    action.status, action.decided_at = "dismissed", now()
    if action.kind == "quote_request" and action.quote_id:
        q = db.get(Quote, action.quote_id)
        action.quote_id = None
        db.flush()
        if q.status == "draft":
            db.delete(q)
    log_event(db, "action_dismissed", f"realtor:{realtor.id}", realtor.id, None,
              listing_id=action.listing_id, action_id=action.id, action_kind=action.kind)


def record_quote(db: Session, quote: Quote, amount: int | None, earliest: date | None,
                 duration_days: int | None = None, includes: str | None = None, reply_text: str | None = None) -> Quote:
    quote.status, quote.amount, quote.earliest = "received", amount, earliest
    quote.duration_days, quote.includes, quote.reply_text, quote.received_at = (
        duration_days, includes, reply_text, now())
    task = db.get(CoordTask, quote.task_id)
    if task.status in ("todo", "requested"):
        task.status = "quoted"
    log_event(db, "quote_received", "webhook", quote.realtor_id, None, task_id=task.id, quote_id=quote.id)
    return quote


def simulate_replies(db: Session, task: CoordTask, today: date | None = None) -> int:
    """Dev only: every vendor who was asked replies with a plausible price and date."""
    today = today or date.today()
    listing = db.get(CoordListing, task.listing_id)
    s = compute(db, listing, today)
    planned = s.by_key[task.key].start
    n = 0
    for q in db.scalars(select(Quote).where(Quote.task_id == task.id, Quote.status == "requested")):
        h = int(hashlib.sha1(q.id.encode()).hexdigest(), 16)
        lo, hi = PRICE_RANGE.get(task.trade, (300, 900))
        amount = round((lo + h % (hi - lo + 1)) / 25) * 25
        earliest = planned + timedelta(days=(h >> 8) % 5)
        record_quote(db, q, amount, earliest, task.duration_days + ((h >> 4) % 2 if task.duration_days > 1 else 0),
                     includes="Materials and cleanup included." if h % 2 else "Labor only; materials billed at cost.",
                     reply_text=f"Hi! I can do it for ${amount:,}. Earliest start {earliest:%a %b %-d}.")
        n += 1
    return n


# --- creating a listing ------------------------------------------------------------

def create_listing(db: Session, realtor: Realtor, *, address: str, target_live: date | None,
                   scope: set[str], prep_start: date | None = None, today: date | None = None,
                   draft_requests: bool = True, **fields) -> CoordListing:
    today = today or date.today()
    listing = CoordListing(realtor_id=realtor.id, address=address.strip(), target_live=target_live,
                           prep_start=prep_start or today, stage=fields.pop("stage", "signed"), **fields)
    db.add(listing)
    db.flush()
    included = {k for k, *_rest, flag in TEMPLATE if flag is None or flag in scope}
    for i, (key, title, trade, phase, dur, deps, flag) in enumerate(TEMPLATE):
        if key not in included:
            continue
        db.add(CoordTask(realtor_id=realtor.id, listing_id=listing.id, key=key, title=title, trade=trade,
                         phase=phase, duration_days=dur, depends_on=[d for d in deps if d in included], sort=i))
    db.flush()
    log_event(db, "listing_created", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              scope=sorted(scope))
    if draft_requests:
        for t in db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id, CoordTask.trade.is_not(None))
                            .order_by(CoordTask.sort)):
            try:
                draft_quote_requests(db, realtor, t, today)
            except CoordError:
                pass  # no vendor of that trade yet; the task page says so
    return listing


def money(n: int | None) -> str:
    return "" if n is None else f"${n:,}"
