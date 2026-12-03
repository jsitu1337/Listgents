"""Demo listings and vendors for the coordinator, dated relative to today so the demo stays fresh.

Four fictional listings show each state the realtor will see:
  - 1418 Pacific Ave: mid-prep, quotes waiting for a decision, schedule is tight
  - 88 Harbor Rd: a painter's late opening pushed go-live past the promised date
  - 915 Lincoln Ave: just signed, quote requests drafted and waiting for approval
  - 2207 Central Ave: already live
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from real_agent.app import coordinator as co
from real_agent.app.db import Action, CoordListing, CoordSettings, CoordTask, Quote, Realtor, Vendor, now
from real_agent.dates import fmt

VENDORS = [
    ("Marco Diaz", "Diaz Home Repair", "handyman", True, "email"),
    ("Kevin Ng", "FixRight Services", "handyman", False, "sms"),
    ("Luis Ortega", "Ortega Painting", "painter", True, "email"),
    ("Jenna Ford", "Brightwall Painters", "painter", False, "email"),
    ("Sam Patel", "Patel Pro Paint", "painter", False, "sms"),
    ("Ana Ruiz", "Greenline Yards", "landscaper", True, "sms"),
    ("Rosa Lima", "Sparkle Move-Out Cleaning", "cleaner", True, "sms"),
    ("Tina Vo", "Clean Slate Co.", "cleaner", False, "email"),
    ("Megan Holt", "Holt & Co. Staging", "stager", True, "email"),
    ("Priya Shah", "Nest Staging", "stager", False, "email"),
    ("Derek Lam", "Bay Lens Media", "photographer", True, "email"),
    ("Olivia Park", "Openhouse Visuals", "photographer", False, "email"),
    ("Joe Mills", "Bay Signposts", "sign_installer", True, "email"),
    ("Kim Tran", "Tran Home Inspections", "inspector", True, "email"),
    ("Hector Vega", "Bayside Termite", "pest_inspector", True, "email"),
    ("Nina Cole", "Shoreline Plumbing", "plumber", True, "sms"),
    ("Omar Reyes", "Brightline Electric", "electrician", True, "email"),
    ("Grant Ellis", "Summit Roofing", "roofer", True, "email"),
    ("Lena Wu", "Plank & Co. Floors", "flooring", True, "email"),
    ("Dev Malik", "Haul Easy", "junk_removal", True, "sms"),
    ("Carla Diaz", "ClearView Windows", "window_washer", True, "sms"),
    ("Ben Ortiz", "FreshStep Carpet Care", "carpet_cleaner", True, "email"),
    ("Tyler Brooks", "PowerBright Wash", "pressure_washer", True, "sms"),
]


def _vendors(db: Session, realtor: Realtor) -> dict[str, Vendor]:
    out = {}
    for i, (name, company, trade, preferred, prefers) in enumerate(VENDORS):
        slug = company.split()[0].lower().strip(".&")
        v = Vendor(realtor_id=realtor.id, name=name, company=company, trade=trade, preferred=preferred,
                   prefers=prefers, email=f"{name.split()[0].lower()}@{slug}.example.com",
                   phone=f"+1510555{2100 + i:04d}")
        db.add(v)
        out[company] = v
    db.flush()
    return out


def _tasks(db: Session, listing: CoordListing) -> dict[str, CoordTask]:
    return {t.key: t for t in db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id))}


def _book(t: CoordTask, v: Vendor, start: date, cost: int, done: bool = False):
    t.vendor_id, t.cost, t.start, t.pinned = v.id, cost, start, True
    t.status = "done" if done else "booked"


def _quote(db: Session, realtor: Realtor, t: CoordTask, v: Vendor, status: str, amount=None, earliest=None,
           dur=None, includes=None) -> Quote:
    q = Quote(realtor_id=realtor.id, task_id=t.id, vendor_id=v.id, status=status, amount=amount,
              earliest=earliest, duration_days=dur, includes=includes,
              received_at=now() if status == "received" else None,
              reply_text=(f"Can do it for ${amount:,}, earliest {fmt(earliest, '%a %b %-d')}." if amount else None))
    db.add(q)
    return q


def seed_listings(db: Session, realtor: Realtor, today: date | None = None) -> None:
    if db.scalar(select(CoordListing).where(CoordListing.realtor_id == realtor.id)):
        return
    today = today or date.today()
    d = lambda n: today + timedelta(days=n)  # noqa: E731
    V = _vendors(db, realtor)
    db.add(CoordSettings(realtor_id=realtor.id, auto_book=True, auto_book_max=800, on_time_only=True,
                         preferred_only=False, auto_send_requests=False))

    # 1418 Pacific Ave: mid-prep, decisions waiting
    pac = co.create_listing(
        db, realtor, address="1418 Pacific Ave", city="Alameda", seller_name="David and Priya Chen",
        seller_email="chens@example.com", seller_phone="+15105550102", list_price=1_349_000, beds=3, baths="2",
        sqft=1720, prep_start=d(-7), target_live=d(12), stage="prep", today=today, draft_requests=False,
        scope={"inspection", "pest", "repairs", "paint", "landscaping", "staging"},
        notes={"paint": "Living room, dining room and hallway. Sellers like a warm white.",
               "repairs": "Sticky back door, two loose cabinet hinges, cracked outlet cover in the kitchen."},
        access_notes="Lockbox on side gate, code from Alex. Sellers home after 5pm; one friendly dog.")
    t = _tasks(db, pac)
    t["walkthrough"].status = "done"
    _book(t["inspection"], V["Tran Home Inspections"], d(-6), 575, done=True)
    _book(t["pest"], V["Bayside Termite"], d(-6), 275, done=True)
    t["inspection"].final_cost, t["pest"].final_cost = 575, 275
    t["declutter"].status = "done"
    _book(t["repairs"], V["Diaz Home Repair"], d(-1), 1150)
    _book(t["landscaping"], V["Greenline Yards"], d(2), 780)
    t["paint"].status = "quoted"
    _quote(db, realtor, t["paint"], V["Ortega Painting"], "received", 3400, d(3), 4, "Materials and cleanup included.")
    _quote(db, realtor, t["paint"], V["Brightwall Painters"], "received", 2850, d(6), 3, "Labor only; paint at cost.")
    _quote(db, realtor, t["paint"], V["Patel Pro Paint"], "requested")
    t["clean"].status = "requested"
    _quote(db, realtor, t["clean"], V["Sparkle Move-Out Cleaning"], "requested")
    t["staging"].status = "quoted"
    _quote(db, realtor, t["staging"], V["Holt & Co. Staging"], "received", 4200, d(8), 1, "30-day rental, main rooms.")
    db.flush()
    co.draft_quote_requests(db, realtor, t["photos"], today)
    co.draft_quote_requests(db, realtor, t["sign"], today)

    # 88 Harbor Rd: late
    har = co.create_listing(
        db, realtor, address="88 Harbor Rd", city="Oakland", seller_name="Gloria Watts",
        seller_email="gwatts@example.com", list_price=899_000, beds=2, baths="2", sqft=1180,
        prep_start=d(-10), target_live=d(6), stage="prep", today=today, draft_requests=False,
        scope={"repairs", "paint"}, access_notes="Seller works from home; text 30 min ahead.")
    t = _tasks(db, har)
    t["walkthrough"].status = t["declutter"].status = "done"
    _book(t["repairs"], V["FixRight Services"], d(-8), 820, done=True)
    _book(t["paint"], V["Ortega Painting"], d(5), 2950)
    t["clean"].status = "requested"
    _quote(db, realtor, t["clean"], V["Clean Slate Co."], "requested")
    db.flush()
    db.add(Action(realtor_id=realtor.id, listing_id=har.id, kind="seller_update", channel="email",
                  to="gwatts@example.com", to_name="Gloria Watts",
                  subject="88 Harbor Rd: updated go-live date",
                  why="Go-live moved later: let Gloria Watts know.",
                  body=("Hi Gloria,\n\nQuick schedule update on 88 Harbor Rd: Ortega Painting's first opening is "
                        f"{fmt(d(5), '%b %-d')}. That moves our go-live to {fmt(co.compute(db, har, today).projected_live, '%A, %B %-d')}"
                        f" (from {fmt(d(6), '%B %-d')}). Everything else stays on track, and I will keep you posted.\n\n"
                        f"{co._sign(realtor)}")))

    # 915 Lincoln Ave: just signed
    co.create_listing(
        db, realtor, address="915 Lincoln Ave", city="San Leandro", seller_name="Ray and Ellen Brooks",
        seller_email="brooks@example.com", list_price=1_049_000, beds=4, baths="2.5", sqft=2050,
        prep_start=d(2), target_live=d(30), stage="signed", today=today,
        scope={"pest", "landscaping", "staging", "windows", "carpet_clean"},
        notes={"carpet_clean": "Three bedrooms upstairs.", "landscaping": "Back yard is overgrown; front is fine."})

    # 2207 Central Ave: live
    cen = co.create_listing(
        db, realtor, address="2207 Central Ave", city="Alameda", seller_name="Linda Park",
        seller_email="linda.park@example.com", list_price=1_125_000, beds=3, baths="1.5", sqft=1490,
        prep_start=d(-30), target_live=d(-11), stage="live", today=today, draft_requests=False,
        scope={"pest", "repairs", "junk", "staging"})
    t = _tasks(db, cen)
    for k in t:
        t[k].status = "done"
    for key, company, day, booked, final in [
            ("pest", "Bayside Termite", -29, 250, 250), ("repairs", "Diaz Home Repair", -28, 900, 1040),
            ("junk", "Haul Easy", -24, 450, 450), ("clean", "Sparkle Move-Out Cleaning", -23, 520, 560),
            ("staging", "Nest Staging", -22, 3900, 3900), ("photos", "Bay Lens Media", -20, 650, 650),
            ("sign", "Bay Signposts", -19, 135, 135)]:
        _book(t[key], V[company], d(day), booked, done=True)
        t[key].final_cost = final
    t["live"].start, t["live"].pinned = d(-12), True
    db.flush()
