"""The proactive loop: what the coordinator does without being asked.

`sweep()` runs every few minutes from the worker (and once from `listgents sweep`). For each
agent it checks every open listing and:

  vendors (only outside the agent's quiet hours)
    - follows up on quote requests nobody has answered, twice, then asks the next vendors
    - checks in the day before a booked visit
  the agent (heads-ups in Needs you)
    - go-live is late or tight, a booked job should have finished, a job starts soon with nobody
      booked; heads-ups close on their own when the problem goes away
  the morning digest, once a day at the agent's hour

Every check has a unique key in `nudges`, so it fires once however often the loop runs.
The plain-English version is `listgents/prompts/playbook.md`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from listgents.app import coordinator as co
from listgents.app import writer
from listgents.app.db import (
    Action, CoordListing, CoordSettings, CoordTask, Event, Nudge, Quote, Realtor, Vendor, VendorMessage, log_event,
)
from listgents.app.senders import Outgoing
from listgents.dates import fmt

log = logging.getLogger("listgents.proactive")

FOLLOWUP_HOURS = 24
DIGEST_HOUR = 7
QUIET_START, QUIET_END = 19, 8
SOON_DAYS = 3
ALERT_KINDS = ("overdue", "unbooked", "late", "tight")
OPEN_STAGES = ("pitch", "signed", "prep")


@dataclass
class Prefs:
    auto_followups: bool
    followup_hours: int
    auto_checkins: bool
    digest_hour: int
    digest_channel: str
    quiet_start: int
    quiet_end: int

    @classmethod
    def of(cls, st: CoordSettings) -> "Prefs":
        return cls(bool(st.auto_followups), st.followup_hours or FOLLOWUP_HOURS, bool(st.auto_checkins),
                   DIGEST_HOUR if st.digest_hour is None else st.digest_hour, st.digest_channel or "email",
                   QUIET_START if st.quiet_start is None else st.quiet_start,
                   QUIET_END if st.quiet_end is None else st.quiet_end)

    def quiet(self, hour: int) -> bool:
        if self.quiet_start == self.quiet_end:
            return False
        if self.quiet_start > self.quiet_end:  # overnight, e.g. 19 -> 8
            return hour >= self.quiet_start or hour < self.quiet_end
        return self.quiet_start <= hour < self.quiet_end


@dataclass
class SweepReport:
    realtors: int = 0
    created: list[str] = field(default_factory=list)  # nudge keys
    sent: int = 0
    drafted: int = 0
    resolved: int = 0

    def summary(self) -> str:
        return (f"Checked {self.realtors} agent{'s' if self.realtors != 1 else ''}: {len(self.created)} new "
                f"({self.sent} sent, {self.drafted} drafted for approval), {self.resolved} heads-up"
                f"{'s' if self.resolved != 1 else ''} cleared.")


@dataclass
class Ctx:
    db: Session
    svc: object
    realtor: Realtor
    prefs: Prefs
    local: datetime  # aware, agent's time zone
    now: datetime  # naive UTC, like the database
    report: SweepReport
    wanted: set = field(default_factory=set)  # heads-up keys that still apply this run

    @property
    def today(self) -> date:
        return self.local.date()


# --- helpers -------------------------------------------------------------------------------------

def _exists(c: Ctx, key: str) -> Nudge | None:
    return c.db.scalar(select(Nudge).where(Nudge.realtor_id == c.realtor.id, Nudge.key == key))


def _once(c: Ctx, key: str, kind: str, audience: str, text: str, status: str | None = None,
          **refs) -> Nudge | None:
    if _exists(c, key):
        return None
    n = Nudge(realtor_id=c.realtor.id, key=key, kind=kind, audience=audience, text=text, created_at=c.now,
              status=status or ("open" if audience == "realtor" else "done"), **refs)
    try:
        with c.db.begin_nested():
            c.db.add(n)
    except IntegrityError:  # another worker got there first
        return None
    c.report.created.append(key)
    log_event(c.db, f"nudge_{kind}", "loop", c.realtor.id, None, listing_id=refs.get("listing_id"), key=key)
    return n


def _voice(r: Realtor) -> dict:
    return {"name": r.name, "tone": r.tone, "signature": r.signature, "ai_disclosure": r.ai_disclosure}


def _vendor_message(c: Ctx, kind: str, listing: CoordListing, task: CoordTask, vendor: Vendor,
                    facts: dict, why: str, auto: bool, quote: Quote | None = None) -> Action:
    from listgents.app.service import llm_settings

    channel, _ = co._vendor_route(vendor)
    from listgents.app.costs import metered

    with metered(c.db, c.realtor.id, listing.id, f"draft_{kind}"):
        d = writer.draft(c.svc.llm, llm_settings(c.svc.cfg), kind,
                         {"facts": facts, "realtor": _voice(c.realtor), "channel": channel, "audience": "vendor"})
    a = co._add_action(c.db, c.realtor, listing, kind, d.body, why=why, task=task, vendor=vendor, quote=quote,
                       subject=d.subject)
    log_event(c.db, "draft_written", "loop", c.realtor.id, None, listing_id=listing.id, action_id=a.id, draft_kind=kind,
              source=d.source, prompt_version=d.prompt_version, problems=d.problems)
    if auto and a.to:
        co.approve_action(c.db, c.svc, c.realtor, a, auto=True)
        c.report.sent += 1
    else:
        c.report.drafted += 1
    return a


def _open_listings(c: Ctx) -> list[CoordListing]:
    return list(c.db.scalars(select(CoordListing).where(CoordListing.realtor_id == c.realtor.id,
                                                        CoordListing.stage.in_(OPEN_STAGES))))


# --- vendor checks -----------------------------------------------------------------------------

def _followups(c: Ctx) -> None:
    window = timedelta(hours=c.prefs.followup_hours)
    for q in c.db.scalars(select(Quote).where(Quote.realtor_id == c.realtor.id, Quote.status == "requested")):
        task = c.db.get(CoordTask, q.task_id)
        listing = c.db.get(CoordListing, task.listing_id)
        if task.status in ("booked", "done", "skipped") or listing.stage not in OPEN_STAGES or listing.paused_at:
            continue
        heard = c.db.scalar(select(func.count()).select_from(VendorMessage).where(
            VendorMessage.vendor_id == q.vendor_id, VendorMessage.received_at >= q.requested_at))
        if heard:
            continue
        vendor = c.db.get(Vendor, q.vendor_id)
        first = _exists(c, f"followup1:{q.id}")
        if first is None:
            if c.now - q.requested_at < window:
                continue
            nth = 1
        else:
            if _exists(c, f"followup2:{q.id}") or c.now - first.created_at < window:
                continue
            prior = c.db.get(Action, first.action_id) if first.action_id else None
            if prior is not None and prior.status == "pending":
                continue  # the agent hasn't sent the first one yet
            nth = 2
        s = co.compute(c.db, listing, c.today)
        facts = {"vendor_first": co.hi(vendor), "address": listing.address, "job": task.title,
                 "job_lower": task.title.lower(), "scope": co.scope_text(task),
                 "asked_on": fmt(q.requested_at, "%a %b %-d"), "hoping_for": co._window(s, task), "nth": nth,
                 "original_subject": f"Quote request: {task.title} at {listing.address}"}
        why = (f"{vendor.company or vendor.name} hasn't answered about {task.title.lower()} since "
               f"{fmt(q.requested_at, '%a %b %-d')}." + (" Last nudge." if nth == 2 else ""))
        key = f"followup{nth}:{q.id}"
        if not _once(c, key, "followup", "vendor", why, listing_id=listing.id, task_id=task.id, quote_id=q.id):
            continue
        a = _vendor_message(c, "followup", listing, task, vendor, facts, why, c.prefs.auto_followups, quote=q)
        c.db.scalar(select(Nudge).where(Nudge.realtor_id == c.realtor.id, Nudge.key == key)).action_id = a.id
        if nth == 2:
            _reask(c, listing, task, vendor, q)


def _reask(c: Ctx, listing: CoordListing, task: CoordTask, vendor: Vendor, q: Quote) -> None:
    try:
        acts = co.draft_quote_requests(c.db, c.realtor, task, c.today, svc=c.svc)
        names = ", ".join(a.to_name for a in acts)
        sent = any(a.auto for a in acts)
        text = (f"{vendor.company or vendor.name} still hasn't answered about {task.title.lower()} at "
                f"{listing.address}. {'Asked' if sent else 'Drafted requests to'} {names} as a backup.")
    except co.CoordError:
        text = (f"{vendor.company or vendor.name} still hasn't answered about {task.title.lower()} at "
                f"{listing.address}, and there's nobody else of that trade on your list. Add a vendor or call them.")
    _once(c, f"reask:{q.id}", "reask", "realtor", text, listing_id=listing.id, task_id=task.id, quote_id=q.id)


def _checkins(c: Ctx) -> None:
    tomorrow = c.today + timedelta(days=1)
    for task in c.db.scalars(select(CoordTask).where(CoordTask.realtor_id == c.realtor.id,
                                                     CoordTask.status == "booked", CoordTask.start == tomorrow)):
        listing = c.db.get(CoordListing, task.listing_id)
        vendor = c.db.get(Vendor, task.vendor_id) if task.vendor_id else None
        if vendor is None or listing.stage not in OPEN_STAGES or listing.paused_at:
            continue
        confirmed = [e for e in c.db.scalars(select(Event).where(
            Event.realtor_id == c.realtor.id, Event.kind == "vendor_confirmed", Event.at >= c.now - timedelta(days=3)))
            if (e.detail or {}).get("listing_id") == listing.id and (e.detail or {}).get("task") == task.key]
        if confirmed:
            continue
        key = f"checkin:{task.id}:{task.start.isoformat()}"
        why = f"{vendor.company or vendor.name} is booked for {task.title.lower()} tomorrow."
        if not _once(c, key, "checkin", "vendor", why, listing_id=listing.id, task_id=task.id):
            continue
        facts = {"vendor_first": co.hi(vendor), "address": listing.address, "job": task.title,
                 "job_lower": task.title.lower(), "visit_day": fmt(task.start, "%A, %b %-d"),
                 "access": listing.access_notes}
        a = _vendor_message(c, "checkin", listing, task, vendor, facts, why, c.prefs.auto_checkins)
        c.db.scalar(select(Nudge).where(Nudge.realtor_id == c.realtor.id, Nudge.key == key)).action_id = a.id


# --- heads-ups for the agent ------------------------------------------------------------------------

def _alert(c: Ctx, key: str, kind: str, text: str, **refs) -> None:
    """One heads-up per problem: kept up to date, reopened if it comes back, left alone if dismissed."""
    c.wanted.add(key)
    n = _exists(c, key)
    if n is None:
        _once(c, key, kind, "realtor", text, **refs)
    elif n.status != "dismissed":
        n.text = text
        if n.status == "done":
            n.status, n.resolved_at = "open", None
            c.report.created.append(key)


def _listing_checks(c: Ctx) -> None:
    for listing in _open_listings(c):
        s = co.compute(c.db, listing, c.today)
        if s.reserve_days is not None and s.projected_live:
            if s.reserve_days < 0:
                _alert(c, f"late:{listing.id}", "late",
                       f"{listing.address} is projected to go live {fmt(s.projected_live, '%a %b %-d')}, "
                       f"{-s.reserve_days} day{'s' if s.reserve_days != -1 else ''} after the "
                       f"{fmt(listing.target_live, '%b %-d')} date you gave the seller.", listing_id=listing.id)
            elif s.reserve_days <= 2:
                _alert(c, f"tight:{listing.id}", "tight",
                       f"{listing.address} has {s.reserve_days} spare day{'s' if s.reserve_days != 1 else ''} before "
                       f"the {fmt(listing.target_live, '%b %-d')} go-live. One slip and it's late.",
                       listing_id=listing.id)
        for v in s.tasks:
            t = v.task
            if t.status == "booked" and v.end < c.today:
                _alert(c, f"overdue:{t.id}", "overdue",
                       f"{t.title} at {listing.address} was due to finish {fmt(v.end, '%a %b %-d')}. Mark it done "
                       f"and add the final invoice, or move the date.", listing_id=listing.id, task_id=t.id)
            elif t.trade and t.status in ("todo", "requested", "quoted") and \
                    0 <= (v.start - c.today).days <= SOON_DAYS:
                n_quotes = c.db.scalar(select(func.count()).select_from(Quote).where(
                    Quote.task_id == t.id, Quote.status == "received"))
                n_asked = c.db.scalar(select(func.count()).select_from(Quote).where(
                    Quote.task_id == t.id, Quote.status == "requested"))
                n_drafts = c.db.scalar(select(func.count()).select_from(Quote).where(
                    Quote.task_id == t.id, Quote.status == "draft"))
                if n_quotes:
                    tail = f"{n_quotes} quote{'s are' if n_quotes != 1 else ' is'} in: pick one to keep the schedule."
                elif n_asked:
                    tail = f"Asked {n_asked} vendor{'s' if n_asked != 1 else ''}, no quotes back yet."
                elif n_drafts:
                    tail = "The quote requests are still waiting for your OK."
                else:
                    tail = "Nobody has been asked for a quote yet."
                text = f"{t.title} at {listing.address} should start {fmt(v.start, '%a %b %-d')}. {tail}"
                _alert(c, f"unbooked:{t.id}", "unbooked", text,
                       listing_id=listing.id, task_id=t.id)


def _resolve(c: Ctx) -> None:
    """Close heads-ups whose problem went away (the date moved, the job got booked or finished)."""
    for n in c.db.scalars(select(Nudge).where(Nudge.realtor_id == c.realtor.id, Nudge.status == "open")):
        if n.kind in ALERT_KINDS:
            gone = n.key not in c.wanted
        elif n.kind == "reask":
            t = c.db.get(CoordTask, n.task_id) if n.task_id else None
            gone = t is None or t.status in ("booked", "done", "skipped")
        elif n.kind == "backed_out":  # gone once that vendor is no longer booked on the job
            t = c.db.get(CoordTask, n.task_id) if n.task_id else None
            q = c.db.get(Quote, n.quote_id) if n.quote_id else None
            gone = t is None or q is None or t.vendor_id != q.vendor_id or t.status == "done"
        elif n.kind == "price_change":  # gone once the agent handled that reply
            vm = c.db.get(VendorMessage, n.key.split(":", 1)[1])
            gone = vm is None or vm.status != "review"
        else:
            continue
        if gone:
            n.status, n.resolved_at = "done", c.now
            c.report.resolved += 1


# --- morning digest -------------------------------------------------------------------------------

def _digest(c: Ctx) -> None:
    p = c.prefs
    if p.digest_channel == "off" or c.local.hour < p.digest_hour:
        return
    key = f"digest:{c.today.isoformat()}"
    if _exists(c, key):
        return
    listings = {l.id: l for l in c.db.scalars(select(CoordListing).where(CoordListing.realtor_id == c.realtor.id))}
    if not any(l.stage in OPEN_STAGES for l in listings.values()):
        return
    needs = []
    pending = c.db.execute(select(Action.listing_id, func.count()).where(
        Action.realtor_id == c.realtor.id, Action.status == "pending").group_by(Action.listing_id)).all()
    for lid, n in sorted(pending, key=lambda r: -r[1]):
        needs.append(f"{n} message{'s' if n != 1 else ''} to approve for {listings[lid].address}")
    to_check = c.db.scalar(select(func.count()).select_from(VendorMessage).where(
        VendorMessage.realtor_id == c.realtor.id, VendorMessage.status == "review"))
    if to_check:
        needs.insert(0, f"{to_check} vendor repl{'ies' if to_check != 1 else 'y'} to check")
    today = []
    for t in c.db.scalars(select(CoordTask).where(CoordTask.realtor_id == c.realtor.id, CoordTask.status == "booked")):
        if t.start and t.start <= c.today <= t.start + timedelta(days=t.duration_days - 1):
            v = c.db.get(Vendor, t.vendor_id) if t.vendor_id else None
            today.append(f"{t.title} at {listings[t.listing_id].address}" + (f" ({v.company or v.name})" if v else ""))
    heads = [n.text for n in c.db.scalars(select(Nudge).where(
        Nudge.realtor_id == c.realtor.id, Nudge.audience == "realtor", Nudge.status == "open")
        .order_by(Nudge.created_at))]
    since = c.now - timedelta(days=1)
    done, counts = [], {}
    for e in c.db.scalars(select(Event).where(Event.realtor_id == c.realtor.id, Event.at >= since)):
        d = e.detail or {}
        if e.kind == "auto_booked" and d.get("listing_id") in listings:
            done.append(f"Booked {(d.get('task') or '').replace('_', ' ')} at {listings[d['listing_id']].address} "
                        f"for ${d.get('amount', 0):,} under your rule")
        elif e.kind in ("quote_received", "vendor_confirmed", "vendor_passed"):
            counts[e.kind] = counts.get(e.kind, 0) + 1
        elif e.kind == "action_sent" and d.get("auto") and d.get("action_kind") in ("followup", "checkin"):
            counts[d["action_kind"]] = counts.get(d["action_kind"], 0) + 1
    words = {"quote_received": "quote{s} received", "vendor_confirmed": "booking{s} confirmed by vendors",
             "vendor_passed": "vendor{s} passed", "followup": "follow-up{s} sent", "checkin": "check-in{s} sent"}
    for k, n in counts.items():
        done.append(f"{n} {words[k].format(s='s' if n != 1 else '')}")
    facts = {"realtor_first": co._first(c.realtor.name), "date_text": fmt(c.today, "%A, %B %-d"),
             "subject": f"Your listings today: {len(needs)} need{'s' if len(needs) == 1 else ''} you"
                        if needs else "Your listings today",
             "needs_you": needs, "today": today, "heads_up": heads, "done": done}
    channel = "sms" if p.digest_channel == "sms" and c.realtor.phone else "email"
    from listgents.app.service import llm_settings

    from listgents.app.costs import metered

    with metered(c.db, c.realtor.id, None, "digest"):
        d = writer.draft(c.svc.llm, llm_settings(c.svc.cfg), "digest",
                         {"facts": facts, "realtor": _voice(c.realtor), "channel": channel, "audience": "realtor"})
    to = c.realtor.phone if channel == "sms" else c.realtor.email
    from listgents.app.alerts import queue_link

    body = d.body
    if needs or heads:
        link = queue_link(c.svc.cfg, c.realtor.id)
        body += f" {link}" if channel == "sms" else f"\n\nReview and approve from your phone: {link}"
    msg = c.svc.outbox.send(c.db, c.realtor, Outgoing(channel, to, body, subject=d.subject), purpose="digest")
    _once(c, key, "digest", "realtor", f"Morning digest sent by {'text' if channel == 'sms' else 'email'}.",
          status="done", message_id=msg.id)
    c.report.sent += 1


# --- the sweep ---------------------------------------------------------------------------------------

def sweep(db: Session, svc, at: datetime | None = None, realtor_id: str | None = None) -> SweepReport:
    from listgents.app.account import tz_for

    at = at or datetime.now(timezone.utc)
    now_utc = at.astimezone(timezone.utc).replace(tzinfo=None)
    report = SweepReport()
    stmt = select(Realtor).where(Realtor.id.in_(select(CoordListing.realtor_id)))
    if realtor_id:
        stmt = stmt.where(Realtor.id == realtor_id)
    for realtor in db.scalars(stmt).all():
        report.realtors += 1
        if realtor.deletion_requested_at or realtor.deactivated_at:
            continue  # account is closing: no more messages go out for it
        local = at.astimezone(tz_for(svc.cfg, realtor))
        c = Ctx(db, svc, realtor, Prefs.of(co.settings_for(db, realtor.id)), local, now_utc, report)
        try:
            if not c.prefs.quiet(local.hour):
                _followups(c)
                _checkins(c)
            _listing_checks(c)
            _resolve(c)
            _digest(c)
            from listgents.app.alerts import notify_pending

            notify_pending(db, svc, realtor, at)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("sweep failed for realtor %s", realtor.id)
    return report
