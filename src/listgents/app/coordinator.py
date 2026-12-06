"""The listing coordinator: plans prep work, keeps the schedule, gets quotes, books vendors
(by hand or under the realtor's approval rules), and keeps the cost summary.

The schedule is a small dependency graph. Each task starts once everything it depends on is
finished (or on the date a vendor booked, if that is later). Dependencies name catalog keys; a
dependency that isn't on this listing's checklist is ignored, so items can be added or taken off
at any time. The listing's projected go-live is the start of the "live" task; reserve days are
the slack left before the date promised to the seller (negative means late).

Messages become `Action` rows with status "pending"; `approve_action` hands one to the outbox.
The only things sent without a click are what the realtor's rules allow: quote requests (if
turned on) and, when a quote fits the auto-book rule, the booking and the declines that go
with it. Seller updates and reschedules always wait for the realtor.
"""

from __future__ import annotations

import re

import hashlib
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from listgents.app.db import (
    Action, CoordListing, CoordSettings, CoordTask, Quote, Realtor, Vendor, VendorSuggestion, log_event, now,
)
from listgents.app.senders import Outgoing
from listgents.dates import fmt

TRADES = {
    "inspector": "Home inspector",
    "pest_inspector": "Pest inspector",
    "roofer": "Roofer",
    "plumber": "Plumber",
    "electrician": "Electrician",
    "handyman": "Handyman",
    "painter": "Painter",
    "flooring": "Flooring installer",
    "landscaper": "Landscaper",
    "pressure_washer": "Pressure washer",
    "junk_removal": "Junk hauler",
    "window_washer": "Window washer",
    "carpet_cleaner": "Carpet cleaner",
    "cleaner": "Cleaner",
    "stager": "Stager",
    "photographer": "Photographer",
    "sign_installer": "Sign installer",
}


@dataclass(frozen=True)
class Item:
    key: str
    title: str
    trade: str | None  # None = done by the realtor's team
    group: str  # "core" items are on every listing
    days: int
    deps: tuple[str, ...]
    scope: str = ""  # what the vendor is asked to quote
    default: bool = False  # pre-checked on the new-listing checklist
    phase: str = "prep"


CATALOG: list[Item] = [
    Item("walkthrough", "Prep walkthrough with seller", None, "core", 1, ()),
    Item("declutter", "Seller declutters and packs", None, "core", 5, ("walkthrough",)),
    Item("inspection", "Pre-listing home inspection", "inspector", "Inspections", 1, ("walkthrough",),
         "a pre-listing home inspection with a written report", True),
    Item("pest", "Termite and pest inspection", "pest_inspector", "Inspections", 1, ("walkthrough",),
         "a termite and pest inspection with a written report and priced repair items", True),
    Item("roof_insp", "Roof inspection", "roofer", "Inspections", 1, ("walkthrough",),
         "a roof inspection, with a certification if it passes"),
    Item("sewer", "Sewer lateral inspection", "plumber", "Inspections", 1, ("walkthrough",),
         "a sewer lateral video inspection, plus the compliance certificate if the city requires one"),
    Item("repairs", "Handyman punch list", "handyman", "Repairs", 3, ("walkthrough", "inspection", "pest"),
         "a handyman punch list from our walkthrough (doors, fixtures, caulk, small drywall patches)", True),
    Item("plumbing", "Plumbing repairs", "plumber", "Repairs", 2, ("inspection", "sewer"),
         "plumbing repairs from the inspection report"),
    Item("electrical", "Electrical repairs", "electrician", "Repairs", 2, ("inspection",),
         "electrical repairs from the inspection report"),
    Item("roof_repair", "Roof repairs", "roofer", "Repairs", 3, ("roof_insp",),
         "roof repairs from the roof inspection"),
    Item("paint", "Interior paint", "painter", "Paint and floors", 4, ("repairs", "plumbing", "electrical"),
         "interior paint touch-up in the main living areas, neutral colors", True),
    Item("ext_paint", "Exterior paint touch-up", "painter", "Paint and floors", 4, ("repairs", "roof_repair"),
         "exterior paint touch-up on the front of the house and trim"),
    Item("floors", "Flooring repair or replacement", "flooring", "Paint and floors", 3, ("paint",),
         "flooring repair or replacement"),
    Item("junk", "Junk haul-away", "junk_removal", "Cleaning", 1, ("declutter",),
         "hauling away furniture and debris the sellers are leaving behind"),
    Item("carpet_clean", "Carpet cleaning", "carpet_cleaner", "Cleaning", 1, ("paint", "floors"),
         "steam cleaning the carpets"),
    Item("windows", "Window washing", "window_washer", "Cleaning", 1, ("paint", "ext_paint", "power_wash"),
         "washing all windows inside and out, plus screens"),
    Item("landscaping", "Yard cleanup and fresh mulch", "landscaper", "Outside", 2, ("walkthrough",),
         "front and back yard cleanup, trimming, and fresh mulch in the beds", True),
    Item("power_wash", "Pressure washing", "pressure_washer", "Outside", 1, ("ext_paint", "landscaping"),
         "pressure washing the driveway, walkways and front steps"),
    Item("clean", "Deep clean", "cleaner", "core", 1,
         ("declutter", "junk", "repairs", "plumbing", "electrical", "paint", "floors", "carpet_clean", "windows"),
         "a move-out level deep clean of the whole home before photos"),
    Item("staging", "Staging install", "stager", "Staging and media", 1, ("clean",),
         "staging the main living areas and primary bedroom", True, "media"),
    Item("photos", "Photos, video and floor plan", "photographer", "core", 1,
         ("clean", "staging", "landscaping", "power_wash", "windows"),
         "listing photos, a short walkthrough video, and a floor plan", phase="media"),
    Item("tour3d", "3D tour", "photographer", "Staging and media", 1, ("clean", "staging"),
         "a 3D walkthrough tour of the home", phase="media"),
    Item("sign", "Sign post and lockbox", "sign_installer", "core", 1, ("clean",),
         "installing a sign post and a lockbox", phase="launch"),
    Item("copy", "Listing copy and MLS input", None, "core", 2, ("photos", "tour3d"), phase="launch"),
    Item("live", "Go live on MLS", None, "core", 1, ("copy", "sign"), phase="launch"),
]
ITEMS = {i.key: i for i in CATALOG}
ORDER = {i.key: n for n, i in enumerate(CATALOG)}
OPTIONAL = [i for i in CATALOG if i.group != "core"]
GROUPS: dict[str, list[Item]] = {}
for _i in OPTIONAL:
    GROUPS.setdefault(_i.group, []).append(_i)
SCOPE_OPTIONS = {i.key: i.title for i in OPTIONAL}
PRICE_RANGE = {  # for the dev simulator only, never shown as an estimate
    "inspector": (450, 700), "pest_inspector": (150, 350), "roofer": (250, 2500), "plumber": (300, 1800),
    "electrician": (300, 1500), "handyman": (650, 1400), "painter": (1800, 4200), "flooring": (1200, 4500),
    "landscaper": (450, 1200), "pressure_washer": (200, 450), "junk_removal": (300, 900),
    "window_washer": (200, 450), "carpet_cleaner": (150, 400), "cleaner": (380, 750),
    "stager": (2800, 5500), "photographer": (395, 850), "sign_installer": (95, 175),
}
MAX_VENDORS_PER_REQUEST = 3


class CoordError(Exception):
    pass


# --- rules -----------------------------------------------------------------------

def settings_for(db: Session, realtor_id: str) -> CoordSettings:
    s = db.get(CoordSettings, realtor_id)
    if s is None:
        s = CoordSettings(realtor_id=realtor_id, auto_book=False, auto_book_max=500, on_time_only=True,
                          preferred_only=False, auto_send_requests=False)
        db.add(s)
        db.flush()
    return s


def cap_for(settings: CoordSettings, listing: CoordListing | None = None, trade: str | None = None) -> int | None:
    """The auto-book limit, or None when auto-booking is off.

    Most specific wins: the listing's own limit, then the trade's limit, then the overall limit.
    A limit of 0 means always ask.
    """
    if not settings.auto_book:
        return None
    if listing is not None and listing.auto_cap is not None:
        cap = listing.auto_cap
    elif trade and trade in (settings.trade_caps or {}):
        cap = settings.trade_caps[trade]
    else:
        cap = settings.auto_book_max
    return cap if cap and cap > 0 else None


DEFAULT_DAYS_TO_LIVE = 21


def default_items(settings: CoordSettings) -> set[str]:
    if settings.default_items is not None:
        return {k for k in settings.default_items if k in ITEMS}
    return {i.key for i in OPTIONAL if i.default}


def days_to_live(settings: CoordSettings) -> int:
    return settings.days_to_live or DEFAULT_DAYS_TO_LIVE


def describe_rule(settings: CoordSettings, listing: CoordListing | None = None) -> str:
    cap = cap_for(settings, listing) if listing else (settings.auto_book_max if settings.auto_book else None)
    if not cap:
        return "Off: every booking waits for you."
    parts = [f"quotes up to ${cap:,}"]
    if listing is None and settings.trade_caps:
        parts.append(f"(own limits for {len(settings.trade_caps)} trade{'s' if len(settings.trade_caps) != 1 else ''})")
    if settings.preferred_only:
        parts.append("from preferred vendors")
    if settings.on_time_only:
        parts.append("that keep go-live on or before the promised date")
    return "On: books " + " ".join(parts) + "."


# --- schedule ------------------------------------------------------------------

@dataclass
class TaskView:
    task: CoordTask
    start: date
    end: date  # inclusive last day
    conflict: str | None = None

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


def active_tasks(db: Session, listing_id: str) -> list[CoordTask]:
    return list(db.scalars(select(CoordTask).where(CoordTask.listing_id == listing_id,
                                                   CoordTask.status != "skipped")))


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
    tasks = active_tasks(db, listing.id)
    base = listing.prep_start or today
    views: dict[str, TaskView] = {}
    for t in _order(tasks):
        ready = base
        for d in t.depends_on or []:
            if d in views:
                ready = max(ready, views[d].end + timedelta(days=1))
        conflict = None
        if t.pinned and t.start:
            start = t.start
            if start < ready and t.status != "done":
                conflict = f"Booked for {fmt(start, '%b %-d')}, but the work before it runs until {fmt(ready - timedelta(days=1), '%b %-d')}."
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


STATES = {"ca", "california", "usa", "us"}


def parse_areas(raw: str | list | None) -> list[str]:
    """'Alameda, Oakland; San Leandro' -> ['Alameda', 'Oakland', 'San Leandro']. Commas, semicolons and new
    lines all separate; a state ('CA') on its own is dropped, so 'Alameda, CA' stays one city."""
    parts = raw if isinstance(raw, list) else re.split(r"[,;\n]+", raw or "")
    out, seen = [], set()
    for p in parts:
        p = re.sub(r"\s+", " ", str(p)).strip(" .")
        k = area_key(p)
        if not k or k in STATES or k in seen:
            continue
        seen.add(k)
        out.append(p if any(c.isupper() for c in p) else p.title())
    return out


def area_key(s: str | None) -> str:
    s = re.sub(r"\s+", " ", (s or "").lower()).strip(" .,")
    return re.sub(r",? (ca|california)$", "", s)


def serves(v: Vendor, listing: CoordListing) -> bool:
    """Does this vendor work where the listing is? A vendor with no areas set, or a listing with no city or
    ZIP, counts as covered."""
    if not v.service_areas or not (listing.city or listing.zip):
        return True
    keys = {area_key(a) for a in v.service_areas}
    return area_key(listing.city) in keys or (listing.zip or "").strip() in keys


def place_of(listing: CoordListing) -> str:
    return listing.city or listing.zip or "this area"


def hi(v: Vendor) -> str:
    """How to greet a vendor: their first name, or "there" when all we have is a business name."""
    if v.company and v.name.strip().lower() == v.company.strip().lower():
        return "there"
    return _first(v.name)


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
        return f"on {fmt(v.start, '%a %b %-d')}"
    return f"between {fmt(v.start, '%a %b %-d')} and {fmt(v.end + timedelta(days=3), '%a %b %-d')}"


def scope_text(task: CoordTask) -> str:
    item = ITEMS.get(task.key)
    return item.scope if item and item.scope else task.title.lower()


def draft_quote_requests(db: Session, realtor: Realtor, task: CoordTask, today: date | None = None,
                         vendor_ids: list[str] | None = None, svc=None) -> list[Action]:
    if not task.trade:
        raise CoordError("This task is done by your team, so there's no vendor to ask.")
    listing = db.get(CoordListing, task.listing_id)
    already = {q.vendor_id for q in db.scalars(select(Quote).where(Quote.task_id == task.id,
                                                                   Quote.status != "withdrawn"))}
    stmt = select(Vendor).where(Vendor.realtor_id == realtor.id, Vendor.trade == task.trade,
                                Vendor.removed_at.is_(None))
    vendors = [v for v in db.scalars(stmt).all() if v.id not in already]
    if vendor_ids is not None:
        vendors = [v for v in vendors if v.id in vendor_ids]  # picked by hand: asked even outside their area
    else:
        away = [v for v in vendors if not serves(v, listing)]
        vendors = [v for v in vendors if serves(v, listing)]
    vendors.sort(key=lambda v: (not v.preferred, v.name))
    vendors = vendors[:MAX_VENDORS_PER_REQUEST]
    if not vendors:
        label = TRADES.get(task.trade, task.trade).lower()
        if vendor_ids is None and away:
            raise CoordError(f"None of your {label}s work in {place_of(listing)}. Find one nearby or add one.")
        raise CoordError(f"No {label} on your vendor list yet. Add one first.")
    s = compute(db, listing, today)
    from listgents.app.property_data import details_for_trade

    about = details_for_trade(listing, task.trade)  # only what this kind of vendor needs to price it
    home = f"About the home: {about[0].upper() + about[1:]}.\n\n" if about else ""
    actions = []
    for v in vendors:
        q = Quote(realtor_id=realtor.id, task_id=task.id, vendor_id=v.id, status="draft")
        db.add(q)
        db.flush()
        details = f"Details: {task.notes.strip()}\n\n" if task.notes and task.notes.strip() else ""
        access = f"Access: {listing.access_notes}\n\n" if listing.access_notes else ""
        body = (f"Hi {hi(v)},\n\nI'm getting {listing.address} ready to list and would love a quote "
                f"for {scope_text(task)}. We're hoping to have it done {_window(s, task)}.\n\n{home}{details}"
                f"Could you send a price and your earliest available date? {access}"
                f"Thanks!\n\n{_sign(realtor)}")
        if _vendor_route(v)[0] == "sms" and db.scalar(select(func.count()).select_from(VendorSuggestion).where(
                VendorSuggestion.vendor_id == v.id)):
            body += "\n\nReply STOP to opt out."  # a business we found, texted for the first time
        actions.append(_add_action(
            db, realtor, listing, "quote_request", body, task=task, vendor=v, quote=q,
            subject=f"Quote request: {task.title} at {listing.address}",
            why=f"Ask {v.company or v.name} for a price and date on {task.title.lower()}."))
    log_event(db, "quote_requests_drafted", "system", realtor.id, None, listing_id=listing.id,
              task=task.key, vendors=[v.id for v in vendors])
    if svc is not None and settings_for(db, realtor.id).auto_send_requests and not listing.paused_at:
        for a in actions:
            if a.to:
                approve_action(db, svc, realtor, a, auto=True)
    return actions


def _seller_update(db: Session, realtor: Realtor, listing: CoordListing, before: date | None,
                   after: date | None, reason: str) -> Action | None:
    if not after or before == after or not listing.seller_name:
        return None
    later = before is not None and after > before
    body = (f"Hi {_first(listing.seller_name)},\n\nQuick schedule update on {listing.address}: {reason} "
            f"That moves our go-live to {fmt(after, '%A, %B %-d')}"
            f"{' (from ' + fmt(before, '%B %-d') + ')' if before else ''}. "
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
    for _ in range(len(before) + 1):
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
                    body = (f"Hi {hi(vendor)},\n\nThe work before yours at {listing.address} moved, so we "
                            f"need to shift {t.title.lower()} from {fmt(old, '%a %b %-d')} to {fmt(ready, '%a %b %-d')}. "
                            f"Does that still work for you?\n\n{_sign(realtor)}")
                    actions.append(_add_action(
                        db, realtor, listing, "reschedule", body, task=t, vendor=vendor,
                        subject=f"New date for {listing.address}: {fmt(ready, '%b %-d')}?",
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
    if task.status in ("booked", "done"):
        raise CoordError("This task is already booked.")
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
    access = f"Access: {listing.access_notes}\n\n" if listing.access_notes else ""
    actions = [_add_action(
        db, realtor, listing, "booking",
        f"Hi {hi(vendor)},\n\nThanks for the quote. Let's book it: {task.title.lower()} at "
        f"{listing.address} starting {fmt(task.start, '%A, %B %-d')}"
        f"{', for $' + format(quote.amount, ',') if quote.amount else ''}.\n\n{access}"
        f"I'll check in the day before.\n\n{_sign(realtor)}",
        task=task, vendor=vendor, quote=quote, subject=f"Booked: {task.title} at {listing.address}",
        why=f"Confirm {vendor.company or vendor.name} for {fmt(task.start, '%b %-d')}.")]
    for other in list(db.scalars(select(Quote).where(Quote.task_id == task.id, Quote.id != quote.id))):
        if other.status in ("requested", "received"):
            other.status = "declined"
            ov = db.get(Vendor, other.vendor_id)
            actions.append(_add_action(
                db, realtor, listing, "decline",
                f"Hi {hi(ov)},\n\nThank you for getting back to me on {listing.address}. We've gone "
                f"another way on this one, but I'll keep you in mind for the next listing.\n\n{_sign(realtor)}",
                task=task, vendor=ov, quote=other, subject=f"Re: {task.title} at {listing.address}",
                why=f"Close the loop with {ov.company or ov.name}."))
        elif other.status == "draft":  # the request never went out: drop it
            for a in db.scalars(select(Action).where(Action.quote_id == other.id, Action.status == "pending")):
                a.status, a.decided_at, a.quote_id = "dismissed", now(), None
            db.flush()
            db.delete(other)
    if listing.stage in ("pitch", "signed"):
        listing.stage = "prep"
    db.flush()
    actions += _cascade(db, realtor, listing, before, today,
                        f"{vendor.company or vendor.name}'s first opening for {task.title.lower()} is "
                        f"{fmt(task.start, '%b %-d')}.", skip=task.key)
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
            f"Hi {hi(vendor)},\n\nCould we move {task.title.lower()} at {listing.address} "
            f"from {fmt(old, '%a %b %-d')} to {fmt(new_start, '%a %b %-d')}? Let me know if that works.\n\n{_sign(realtor)}",
            task=task, vendor=vendor, subject=f"New date for {listing.address}: {fmt(new_start, '%b %-d')}?",
            why=f"You moved {task.title.lower()} to {fmt(new_start, '%b %-d')}."))
    actions += _cascade(db, realtor, listing, before, today,
                        f"{task.title} moved to {fmt(new_start, '%b %-d')}.", skip=task.key)
    log_event(db, "task_moved", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              task=task.key, to=new_start.isoformat())
    return actions


def complete_task(db: Session, realtor: Realtor, task: CoordTask, today: date | None = None,
                  final_cost: int | None = None) -> None:
    task.status = "done"
    if task.trade:
        task.final_cost = final_cost if final_cost is not None else (task.final_cost or task.cost)
    listing = db.get(CoordListing, task.listing_id)
    if task.key == "live":
        listing.stage = "live"
    elif listing.stage in ("pitch", "signed"):
        listing.stage = "prep"
    log_event(db, "task_done", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id, task=task.key,
              final_cost=task.final_cost)
    db.flush()
    close_if_finished(db, realtor, listing)


def approve_action(db: Session, svc, realtor: Realtor, action: Action, body: str | None = None,
                   subject: str | None = None, auto: bool = False) -> Action:
    if action.status != "pending":
        raise CoordError("This one was already handled.")
    if auto and action.listing_id:
        listing = db.get(CoordListing, action.listing_id)
        if listing is not None and listing.paused_at:
            log_event(db, "auto_send_held", "rule", realtor.id, None, listing_id=listing.id, action_id=action.id,
                      reason="paused")
            return action  # stays pending for the agent
    if not action.to:
        raise CoordError(f"No email or phone on file for {action.to_name or 'this recipient'}.")
    edited = body is not None and body.strip() != action.body.strip()
    if edited and action.original_body is None:
        action.original_body = action.body  # kept so Listgents can learn how this agent writes
    if body is not None:
        action.body = body.strip()
    if subject is not None and action.channel == "email":
        action.subject = subject.strip()
    reply_to = None
    if action.vendor_id and action.channel == "email":
        from listgents.app.vendor_inbox import reply_address

        qid = action.quote_id or db.scalar(select(Quote.id).where(
            Quote.task_id == action.task_id, Quote.vendor_id == action.vendor_id).order_by(Quote.requested_at.desc()))
        reply_to = reply_address(db, svc.outbox.cfg, realtor.id, qid)
    msg = svc.outbox.send(db, realtor, Outgoing(action.channel, action.to, action.body, subject=action.subject,
                                                reply_to=reply_to),
                          purpose=f"coord_{action.kind}", edited=edited, listing_id=action.listing_id)
    action.message_id = msg.id
    action.status = "failed" if msg.status == "failed" else "sent"
    action.decided_at = now()
    action.auto = auto
    if action.status == "sent" and action.kind == "quote_request" and action.quote_id:
        q = db.get(Quote, action.quote_id)
        if q.status == "draft":
            q.status, q.requested_at = "requested", now()
        task = db.get(CoordTask, action.task_id)
        if task.status == "todo":
            task.status = "requested"
    log_event(db, f"action_{action.status}", "rule" if auto else f"realtor:{realtor.id}", realtor.id, None,
              listing_id=action.listing_id, action_id=action.id, action_kind=action.kind, edited=edited, auto=auto)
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


# --- quotes coming back, and the auto-book rule ---------------------------------------

def record_quote(db: Session, quote: Quote, amount: int | None, earliest: date | None,
                 duration_days: int | None = None, includes: str | None = None, reply_text: str | None = None) -> Quote:
    quote.status, quote.amount, quote.earliest = "received", amount, earliest
    quote.duration_days, quote.includes, quote.reply_text, quote.received_at = (
        duration_days, includes, reply_text, now())
    task = db.get(CoordTask, quote.task_id)
    if task.status in ("todo", "requested"):
        task.status = "quoted"
    log_event(db, "quote_received", "webhook", quote.realtor_id, None, task_id=task.id, quote_id=quote.id,
              listing_id=task.listing_id, amount=amount)
    return quote


def preview_live(db: Session, quote: Quote, today: date | None = None) -> date | None:
    """Projected go-live if this quote were booked. Changes nothing."""
    task = db.get(CoordTask, quote.task_id)
    listing = db.get(CoordListing, task.listing_id)
    planned = compute(db, listing, today).by_key[task.key].start
    saved = (task.start, task.pinned, task.duration_days)
    try:
        task.start, task.pinned = max(planned, quote.earliest or planned), True
        task.duration_days = quote.duration_days or task.duration_days
        db.flush()
        return compute(db, listing, today).projected_live
    finally:
        task.start, task.pinned, task.duration_days = saved
        db.flush()


@dataclass
class AutoResult:
    booked: bool
    reason: str
    actions: list[Action] = field(default_factory=list)


def auto_review(db: Session, svc, realtor: Realtor, quote: Quote, today: date | None = None) -> AutoResult:
    """Apply the realtor's auto-book rule to a quote that just came in."""
    settings = settings_for(db, realtor.id)
    task = db.get(CoordTask, quote.task_id)
    listing = db.get(CoordListing, task.listing_id)
    cap = cap_for(settings, listing, task.trade)

    def skip(reason: str) -> AutoResult:
        log_event(db, "auto_book_skipped", "rule", realtor.id, None, listing_id=listing.id, task=task.key,
                  quote_id=quote.id, reason=reason)
        return AutoResult(False, reason)

    if listing.paused_at:
        return skip("The coordinator is paused for this listing.")
    if not cap:
        return AutoResult(False, "Auto-booking is off.")
    if quote.status != "received" or task.status in ("booked", "done"):
        return skip("Already booked.")
    if quote.amount is None or quote.amount > cap:
        return skip(f"${quote.amount or 0:,} is over your ${cap:,} limit.")
    vendor = db.get(Vendor, quote.vendor_id)
    if settings.preferred_only and not vendor.preferred:
        return skip(f"{vendor.company or vendor.name} isn't a preferred vendor.")
    if settings.on_time_only and listing.target_live:
        projected = preview_live(db, quote, today)
        if projected and projected > listing.target_live:
            return skip(f"Booking it would push go-live to {fmt(projected, '%b %-d')}, past the "
                        f"{fmt(listing.target_live, '%b %-d')} promise.")
    actions = accept_quote(db, realtor, quote, today)
    for a in actions:
        if a.kind in ("booking", "decline") and a.to:
            approve_action(db, svc, realtor, a, auto=True)
    log_event(db, "auto_booked", "rule", realtor.id, None, listing_id=listing.id, task=task.key,
              quote_id=quote.id, amount=quote.amount, cap=cap)
    return AutoResult(True, f"Booked {vendor.company or vendor.name} for ${quote.amount:,} under your "
                            f"${cap:,} rule.", actions)


def receive_quote(db: Session, svc, realtor: Realtor, quote: Quote, amount: int | None, earliest: date | None,
                  duration_days: int | None = None, includes: str | None = None, reply_text: str | None = None,
                  today: date | None = None) -> AutoResult:
    record_quote(db, quote, amount, earliest, duration_days, includes, reply_text)
    return auto_review(db, svc, realtor, quote, today)


def simulate_replies(db: Session, task: CoordTask, today: date | None = None, svc=None,
                     realtor: Realtor | None = None) -> list[AutoResult]:
    """Dev only: every vendor who was asked replies with a plausible price and date."""
    today = today or date.today()
    listing = db.get(CoordListing, task.listing_id)
    planned = compute(db, listing, today).by_key[task.key].start
    results = []
    for q in list(db.scalars(select(Quote).where(Quote.task_id == task.id, Quote.status == "requested"))):
        if q.status != "requested":  # an earlier auto-booking in this loop declined it
            continue
        h = int(hashlib.sha1(q.id.encode()).hexdigest(), 16)
        lo, hi = PRICE_RANGE.get(task.trade, (300, 900))
        amount = round((lo + h % (hi - lo + 1)) / 25) * 25
        earliest = planned + timedelta(days=(h >> 8) % 5)
        args = (amount, earliest, task.duration_days + ((h >> 4) % 2 if task.duration_days > 1 else 0),
                "Materials and cleanup included." if h % 2 else "Labor only; materials billed at cost.",
                f"Hi! I can do it for ${amount:,}. Earliest start {fmt(earliest, '%a %b %-d')}.")
        if svc is not None and realtor is not None:
            results.append(receive_quote(db, svc, realtor, q, *args, today=today))
        else:
            record_quote(db, q, *args)
            results.append(AutoResult(False, "recorded"))
    return results


# --- the checklist ---------------------------------------------------------------------

def _new_task(db: Session, realtor: Realtor, listing: CoordListing, item: Item, notes: str | None) -> CoordTask:
    t = CoordTask(realtor_id=realtor.id, listing_id=listing.id, key=item.key, title=item.title, trade=item.trade,
                  phase=item.phase, duration_days=item.days, depends_on=list(item.deps), sort=ORDER[item.key],
                  notes=(notes or "").strip() or None)
    db.add(t)
    return t


@dataclass
class ChecklistChange:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)  # wanted off but already booked or done

    def summary(self) -> str:
        bits = []
        if self.added:
            bits.append(f"Added {', '.join(self.added)}; quote requests drafted")
        if self.removed:
            bits.append(f"took off {', '.join(self.removed)}")
        if self.locked:
            bits.append(f"kept {', '.join(self.locked)} because it's already booked")
        return ("; ".join(bits) + ".") if bits else "Checklist saved."


def set_checklist(db: Session, realtor: Realtor, listing: CoordListing, wanted: set[str],
                  notes: dict[str, str] | None = None, today: date | None = None, svc=None) -> ChecklistChange:
    notes = notes or {}
    change = ChecklistChange()
    existing = {t.key: t for t in db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id))}
    to_request: list[CoordTask] = []
    for item in OPTIONAL:
        t = existing.get(item.key)
        if item.key in notes and t is not None:
            t.notes = notes[item.key].strip() or None
        on = t is not None and t.status != "skipped"
        if item.key in wanted and not on:
            if t is None:
                t = _new_task(db, realtor, listing, item, notes.get(item.key))
            else:
                t.status, t.pinned, t.start = "todo", False, None
            change.added.append(item.title.lower())
            if item.trade:
                to_request.append(t)
        elif item.key not in wanted and on:
            if t.status in ("booked", "done"):
                change.locked.append(item.title.lower())
                continue
            _withdraw(db, realtor, listing, t)
            change.removed.append(item.title.lower())
    db.flush()
    for t in to_request:
        try:
            draft_quote_requests(db, realtor, t, today, svc=svc)
        except CoordError:
            pass
    if change.added or change.removed:
        log_event(db, "checklist_changed", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
                  added=change.added, removed=change.removed)
        db.flush()
        close_if_finished(db, realtor, listing)
    return change


def _withdraw(db: Session, realtor: Realtor, listing: CoordListing, t: CoordTask) -> None:
    t.status = "skipped"
    for a in db.scalars(select(Action).where(Action.task_id == t.id, Action.status == "pending")):
        a.status, a.decided_at = "dismissed", now()
    for q in list(db.scalars(select(Quote).where(Quote.task_id == t.id))):
        if q.status == "draft":
            for a in db.scalars(select(Action).where(Action.quote_id == q.id)):
                a.quote_id = None
            db.flush()
            db.delete(q)
        elif q.status in ("requested", "received"):
            q.status = "withdrawn"
            v = db.get(Vendor, q.vendor_id)
            _add_action(db, realtor, listing, "decline",
                        f"Hi {hi(v)},\n\nThanks for your help on {listing.address}. The sellers have decided "
                        f"to skip {t.title.lower()}, so we won't need it this time. I'll be in touch on the next "
                        f"one.\n\n{_sign(realtor)}",
                        task=t, vendor=v, quote=q, subject=f"Re: {t.title} at {listing.address}",
                        why=f"{t.title} came off the checklist: let {v.company or v.name} know.")


def create_listing(db: Session, realtor: Realtor, *, address: str, target_live: date | None,
                   scope: set[str], prep_start: date | None = None, today: date | None = None,
                   draft_requests: bool = True, notes: dict[str, str] | None = None, svc=None,
                   draft: bool = False, **fields) -> CoordListing:
    """A new listing with its plan built. With draft=True it's only saved: no tasks, nothing drafted, and it
    doesn't count toward the agent's listings until they build the plan."""
    today = today or date.today()
    notes = notes or {}
    listing = CoordListing(realtor_id=realtor.id, address=address.strip(), target_live=target_live,
                           prep_start=prep_start or today, stage="draft" if draft else fields.pop("stage", "signed"),
                           **fields)
    db.add(listing)
    db.flush()
    from listgents.app.costs import attach_recent

    attach_recent(db, realtor.id, listing.id)
    if draft:
        save_draft_plan(listing, scope, notes)
        log_event(db, "draft_saved", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id)
        return listing
    _build(db, realtor, listing, scope, notes, today, draft_requests, svc)
    return listing


def save_draft_plan(listing: CoordListing, scope: set[str], notes: dict[str, str]) -> None:
    listing.draft_plan = {"scope": sorted(k for k in scope if k in ITEMS),
                          "notes": {k: v for k, v in notes.items() if k in ITEMS}}


def build_plan(db: Session, realtor: Realtor, listing: CoordListing, scope: set[str],
               notes: dict[str, str] | None = None, today: date | None = None, svc=None) -> CoordListing:
    """Turn a draft into a real listing: lay out the plan and draft the quote requests."""
    if listing.stage != "draft":
        raise CoordError("This listing's plan is already built.")
    listing.stage, listing.draft_plan = "signed", None
    listing.created_at = now()  # the listing starts now: billing and the refund window count from here
    _build(db, realtor, listing, scope, notes or {}, today or date.today(), True, svc)
    return listing


def close_if_finished(db: Session, realtor: Realtor, listing: CoordListing) -> bool:
    """Every task on the checklist is done, so there's nothing left for the coordinator: close the listing."""
    if listing.stage in ("draft", "closed"):
        return False
    tasks = db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id)).all()
    open_ = [t for t in tasks if t.status != "skipped"]
    if not open_ or any(t.status != "done" for t in open_):
        return False
    complete_listing(db, realtor, listing, auto=True)
    return True


def close_finished(db: Session) -> int:
    """Close every open listing whose tasks are all done (for ones that finished before auto-close existed,
    or by a path that didn't check). Runs with the proactive sweep."""
    n = 0
    for l in db.scalars(select(CoordListing).where(CoordListing.stage.not_in(("draft", "closed")))).all():
        realtor = db.get(Realtor, l.realtor_id)
        if realtor is not None and close_if_finished(db, realtor, l):
            n += 1
    return n


def _build(db: Session, realtor: Realtor, listing: CoordListing, scope: set[str], notes: dict[str, str],
           today: date, draft_requests: bool, svc) -> None:
    for item in CATALOG:
        if item.group == "core" or item.key in scope:
            _new_task(db, realtor, listing, item, notes.get(item.key))
    db.flush()
    log_event(db, "listing_created", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              scope=sorted(scope))
    if draft_requests:
        for t in list(db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id,
                                                         CoordTask.trade.is_not(None)).order_by(CoordTask.sort))):
            try:
                draft_quote_requests(db, realtor, t, today, svc=svc)
            except CoordError:
                pass


# --- costs ---------------------------------------------------------------------------------

@dataclass
class CostRow:
    task: CoordTask
    vendor: str | None
    state: str  # not_asked | asking | quoted | booked | done
    low: int | None = None  # range of quotes in hand, not booked yet
    high: int | None = None
    n_quotes: int = 0
    booked: int | None = None
    final: int | None = None

    @property
    def committed(self) -> int:
        return (self.final if self.final is not None else self.booked) or 0


@dataclass
class CostSummary:
    rows: list[CostRow]
    committed: int  # booked + done (final where known)
    paid: int  # done items at their final amount
    open_low: int  # quotes in hand, not booked
    open_high: int
    unpriced: int  # items with no quote yet
    complete: bool  # every vendor item is done

    @property
    def projected_low(self) -> int:
        return self.committed + self.open_low

    @property
    def projected_high(self) -> int:
        return self.committed + self.open_high


def cost_summary(db: Session, listing: CoordListing) -> CostSummary:
    tasks = sorted((t for t in active_tasks(db, listing.id) if t.trade), key=lambda t: t.sort)
    quotes: dict[str, list[Quote]] = {}
    for q in db.scalars(select(Quote).where(Quote.task_id.in_([t.id for t in tasks]))):
        quotes.setdefault(q.task_id, []).append(q)
    rows = []
    for t in tasks:
        qs = quotes.get(t.id, [])
        got = [q.amount for q in qs if q.status == "received" and q.amount is not None]
        vendor = db.get(Vendor, t.vendor_id) if t.vendor_id else None
        vname = (vendor.company or vendor.name) if vendor else None
        if t.status == "done":
            rows.append(CostRow(t, vname, "done", booked=t.cost,
                                final=t.final_cost if t.final_cost is not None else t.cost))
        elif t.status == "booked":
            rows.append(CostRow(t, vname, "booked", booked=t.cost))
        elif got:
            rows.append(CostRow(t, None, "quoted", min(got), max(got), len(got)))
        elif any(q.status in ("draft", "requested") for q in qs):
            rows.append(CostRow(t, None, "asking"))
        else:
            rows.append(CostRow(t, None, "not_asked"))
    return CostSummary(
        rows=rows,
        committed=sum(r.committed for r in rows if r.state in ("booked", "done")),
        paid=sum(r.final or 0 for r in rows if r.state == "done"),
        open_low=sum(r.low for r in rows if r.state == "quoted"),
        open_high=sum(r.high for r in rows if r.state == "quoted"),
        unpriced=sum(1 for r in rows if r.state in ("asking", "not_asked")),
        complete=bool(rows) and all(r.state == "done" for r in rows),
    )


def draft_cost_summary(db: Session, realtor: Realtor, listing: CoordListing) -> Action:
    if not listing.seller_name or not (listing.seller_email or listing.seller_phone):
        raise CoordError("Add the seller's name and email to send them a summary.")
    cs = cost_summary(db, listing)
    lines = []
    for r in cs.rows:
        if r.state in ("booked", "done"):
            lines.append(f"- {r.task.title} ({r.vendor}): ${r.committed:,}{'' if r.state == 'done' else ' (booked)'}")
        elif r.state == "quoted":
            lines.append(f"- {r.task.title}: quotes from ${r.low:,} to ${r.high:,}, not booked yet")
        else:
            lines.append(f"- {r.task.title}: waiting on quotes")
    total = f"Total so far: ${cs.committed:,}"
    if cs.open_low:
        total += f", plus ${cs.open_low:,}–${cs.open_high:,} for items still being decided"
    intro = ("Here's the final rundown of what we spent getting it ready" if cs.complete
             else "Here's where prep costs stand")
    body = (f"Hi {_first(listing.seller_name)},\n\n{intro} for {listing.address}:\n\n" + "\n".join(lines)
            + f"\n\n{total}.\n\nHappy to walk through any of it.\n\n{_sign(realtor)}")
    a = _add_action(db, realtor, listing, "cost_summary", body,
                    why=f"Send {listing.seller_name} the prep cost {'summary' if cs.complete else 'update'}.",
                    to=listing.seller_email or listing.seller_phone, to_name=listing.seller_name,
                    channel="email" if listing.seller_email else "sms",
                    subject=f"{listing.address}: prep cost {'summary' if cs.complete else 'update'}")
    log_event(db, "cost_summary_drafted", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              committed=cs.committed)
    return a


def money(n: int | None) -> str:
    return "" if n is None else f"${n:,}"


# --- editing a listing, cancelling or swapping a booking -------------------------------------------

LISTING_FIELDS = ("address", "city", "seller_name", "seller_email", "seller_phone", "list_price", "beds", "baths",
                  "sqft", "lot_sqft", "year_built", "property_type", "prep_start", "target_live", "access_notes")


def update_listing(db: Session, realtor: Realtor, listing: CoordListing, changes: dict,
                   today: date | None = None) -> list[str]:
    """Apply edits; returns the names of the fields that changed."""
    changed = []
    for k, v in changes.items():
        if k in LISTING_FIELDS and getattr(listing, k) != v:
            setattr(listing, k, v)
            changed.append(k)
    if changed:
        db.flush()
        s = compute(db, listing, today)
        log_event(db, "listing_edited", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
                  fields=changed, projected_live=s.projected_live.isoformat() if s.projected_live else None)
    return changed


CANCEL_REASONS = {
    "vendor_cant": "The vendor can't do it",
    "found_other": "Going with someone else",
    "not_needed": "The house doesn't need it anymore",
    "other": "Something else",
}


def cancel_booking(db: Session, realtor: Realtor, task: CoordTask, reason: str = "other", reask: bool = True,
                   today: date | None = None, svc=None) -> list[Action]:
    """Un-book the vendor on a task, tell them (if they'd been told it was booked), reopen the job."""
    if task.status != "booked" or not task.vendor_id:
        raise CoordError("Nobody is booked for this.")
    listing = db.get(CoordListing, task.listing_id)
    before = _snapshot(db, listing, today)
    vendor = db.get(Vendor, task.vendor_id)
    when = task.start
    accepted = db.scalar(select(Quote).where(Quote.task_id == task.id, Quote.vendor_id == vendor.id,
                                             Quote.status == "accepted"))
    if accepted:
        accepted.status = "cancelled"
    told = db.scalar(select(Action).where(Action.task_id == task.id, Action.vendor_id == vendor.id,
                                          Action.kind == "booking", Action.status == "sent")) is not None
    for a in db.scalars(select(Action).where(Action.task_id == task.id, Action.vendor_id == vendor.id,
                                             Action.status == "pending")):
        a.status, a.decided_at = "dismissed", now()
    task.vendor_id, task.cost, task.pinned, task.start = None, None, False, None
    if reason != "not_needed":  # earlier quotes come back so the agent can pick one
        for q in db.scalars(select(Quote).where(Quote.task_id == task.id, Quote.status == "declined",
                                                Quote.amount.is_not(None))):
            q.status = "received"
    db.flush()
    actions: list[Action] = []
    if told:
        day = fmt(when, "%a %b %-d") if when else "the planned date"
        body = {
            "vendor_cant": f"Hi {hi(vendor)},\n\nThanks for letting me know, no problem at all. I'll line up "
                           f"someone else for {task.title.lower()} at {listing.address}. Hope to work together on the "
                           f"next one.",
            "not_needed": f"Hi {hi(vendor)},\n\nChange of plans at {listing.address}: the sellers have decided "
                          f"to skip {task.title.lower()}, so we need to cancel {day}. Sorry for the shuffle, and "
                          f"thank you for making room for us.",
        }.get(reason, f"Hi {hi(vendor)},\n\nChange of plans at {listing.address}: we need to cancel "
                      f"{task.title.lower()} on {day}. Sorry for the shuffle, and thank you for making room for us. "
                      f"I'll keep you in mind for the next one.")
        actions.append(_add_action(db, realtor, listing, "cancel", f"{body}\n\n{_sign(realtor)}", task=task,
                                   vendor=vendor, quote=accepted,
                                   subject=f"Re: {task.title} at {listing.address}",
                                   why=f"Let {vendor.company or vendor.name} know the booking is off."))
    if reason == "not_needed":
        _withdraw(db, realtor, listing, task)
    else:
        got = db.scalar(select(func.count()).select_from(Quote).where(Quote.task_id == task.id,
                                                                      Quote.status == "received"))
        asked = db.scalar(select(func.count()).select_from(Quote).where(Quote.task_id == task.id,
                                                                        Quote.status.in_(("draft", "requested"))))
        task.status = "quoted" if got else ("requested" if asked else "todo")
        if reask:
            try:
                actions += draft_quote_requests(db, realtor, task, today, svc=svc)
            except CoordError:
                pass  # nobody left to ask: the task page says so
    db.flush()
    after = compute(db, listing, today).projected_live
    upd = _seller_update(db, realtor, listing, before.get("live"), after,
                         f"{vendor.company or vendor.name} is off {task.title.lower()}, and we're rebooking it.")
    if upd and reason != "not_needed":
        actions.append(upd)
    log_event(db, "booking_cancelled", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              task=task.key, vendor_id=vendor.id, reason=reason, told_vendor=told)
    return actions


def swap_booking(db: Session, realtor: Realtor, task: CoordTask, new_quote: Quote,
                 today: date | None = None, svc=None) -> list[Action]:
    """Book a different vendor who already quoted, cancelling the current booking."""
    if new_quote.task_id != task.id:
        raise CoordError("That quote is for a different job.")
    if new_quote.vendor_id == task.vendor_id:
        raise CoordError("That vendor is already booked.")
    already_declined = {q.id for q in db.scalars(select(Quote).where(Quote.task_id == task.id,
                                                                     Quote.status == "declined"))}
    actions = cancel_booking(db, realtor, task, "found_other", reask=False, today=today, svc=svc)
    if new_quote.status != "received":
        raise CoordError("That vendor hasn't sent a quote.")
    for q in db.scalars(select(Quote).where(Quote.id.in_(already_declined), Quote.id != new_quote.id)):
        q.status = "declined"  # they already heard "no thanks"; don't send it twice
    db.flush()
    actions += accept_quote(db, realtor, new_quote, today)
    log_event(db, "booking_swapped", f"realtor:{realtor.id}", realtor.id, None, listing_id=task.listing_id,
              task=task.key, to_vendor=new_quote.vendor_id)
    return actions


def pause_listing(db: Session, realtor: Realtor, listing: CoordListing) -> None:
    """Stop the coordinator acting on its own for this listing: no automatic sends, bookings or follow-ups.
    Replies still come in, and anything the agent approves by hand still goes out."""
    if listing.paused_at is None:
        listing.paused_at = now()
        log_event(db, "coordinator_paused", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id)


def complete_listing(db: Session, realtor: Realtor, listing: CoordListing, auto: bool = False) -> int:
    """The agent is done with this listing: move it to Closed and drop drafts that never went out.
    Returns how many drafts were dropped. Its history stays."""
    dropped = 0
    for a in db.scalars(select(Action).where(Action.listing_id == listing.id, Action.status == "pending")):
        a.status = "dismissed"
        dropped += 1
    previous = listing.stage
    listing.stage = "closed"
    log_event(db, "listing_completed", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              previous_stage=previous, drafts_dropped=dropped, auto=auto)
    from listgents.app.memory import queue_review

    queue_review(db, listing)
    return dropped


def was_used(db: Session, listing: CoordListing) -> bool:
    """Has anything gone out to a vendor or the seller for this listing?"""
    return bool(db.scalar(select(func.count()).select_from(Action).where(
        Action.listing_id == listing.id, Action.status == "sent")))


def delete_listing(db: Session, realtor: Realtor, listing: CoordListing) -> bool:
    """Remove a listing and everything tied to it. Returns True if it counts as used for billing (something
    was sent for it); if nothing was, its free listing or paid credit comes back."""
    from listgents.app.db import ListingCredit, Nudge, VendorMessage, VendorSuggestion

    used = was_used(db, listing)
    task_ids = [t for (t,) in db.execute(select(CoordTask.id).where(CoordTask.listing_id == listing.id))]
    quote_ids = [q for (q,) in db.execute(select(Quote.id).where(Quote.task_id.in_(task_ids)))] if task_ids else []
    action_ids = [a for (a,) in db.execute(select(Action.id).where(Action.listing_id == listing.id))]
    for n in db.scalars(select(Nudge).where(Nudge.realtor_id == realtor.id)):
        if (n.listing_id == listing.id or n.task_id in task_ids or n.quote_id in quote_ids
                or n.action_id in action_ids):
            db.delete(n)
    for m in db.scalars(select(VendorMessage).where(VendorMessage.realtor_id == realtor.id)):
        if m.listing_id == listing.id or m.task_id in task_ids or m.quote_id in quote_ids:
            db.delete(m)
    db.flush()
    for model, cond in ((Action, Action.listing_id == listing.id),
                        (Quote, Quote.task_id.in_(task_ids) if task_ids else None),
                        (CoordTask, CoordTask.listing_id == listing.id),
                        (VendorSuggestion, VendorSuggestion.listing_id == listing.id)):
        if cond is None:
            continue
        for row in db.scalars(select(model).where(cond)):
            db.delete(row)
        db.flush()
    for c in db.scalars(select(ListingCredit).where(ListingCredit.listing_id == listing.id)):
        c.listing_id = None
        if used:
            c.status, c.note = "spent", (f"Used for {listing.address} (deleted)")[:200]
    log_event(db, "listing_deleted" if used else "listing_deleted_unused", f"realtor:{realtor.id}", realtor.id, None,
              listing_id=listing.id, address=listing.address)
    db.delete(listing)
    db.flush()
    return used


def resume_listing(db: Session, realtor: Realtor, listing: CoordListing) -> None:
    if listing.paused_at is not None:
        listing.paused_at = None
        log_event(db, "coordinator_resumed", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id)


def setup_gaps(db: Session, realtor: Realtor, listing: CoordListing) -> dict:
    """What's stopping the coordinator from asking for quotes: trades with no vendor on file, and vendor
    tasks that could be asked now but haven't been."""
    all_vendors = db.scalars(select(Vendor).where(Vendor.realtor_id == realtor.id,
                                                  Vendor.removed_at.is_(None))).all()
    vendor_trades = {v.trade for v in all_vendors if serves(v, listing)}
    away = {}
    for v in all_vendors:
        if not serves(v, listing):
            away.setdefault(v.trade, []).append(v.company or v.name)
    missing, ready = {}, []
    for t in active_tasks(db, listing.id):
        if not t.trade or t.status != "todo":
            continue
        if t.trade not in vendor_trades:
            missing.setdefault(t.trade, []).append(t.title)
            continue
        asked = db.scalar(select(func.count()).select_from(Quote).where(Quote.task_id == t.id,
                                                                        Quote.status != "withdrawn"))
        if not asked:
            ready.append(t)
    drafts = db.scalar(select(func.count()).select_from(Action).where(
        Action.listing_id == listing.id, Action.kind == "quote_request", Action.status == "pending")) or 0
    found = {}
    if missing:
        for sug in db.scalars(select(VendorSuggestion).where(VendorSuggestion.listing_id == listing.id,
                                                             VendorSuggestion.status == "new")
                              .order_by(VendorSuggestion.miles.is_(None), VendorSuggestion.miles)):
            found.setdefault(sug.trade, []).append(sug)
    return {"missing": [{"trade": k, "label": TRADES.get(k, k), "tasks": v, "found": found.get(k, []),
                         "away": away.get(k, [])} for k, v in missing.items()],
            "place": place_of(listing),
            "ready": ready, "drafts": drafts}
