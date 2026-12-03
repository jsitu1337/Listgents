"""Realtor-facing pages for the listing coordinator: listings, a listing's plan, task + quotes,
the "Needs you" approval queue, and vendors."""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import quote as urlquote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select

from real_agent.app import coordinator as co
from real_agent.app.db import (
    LISTING_STAGES, Action, CoordListing, CoordTask, Event, Quote, Vendor, log_event,
)
from real_agent.app.seed import e164

STAGE_LABELS = {"pitch": "Pitch", "signed": "Signed", "prep": "In prep", "live": "Live",
                "in_escrow": "In escrow", "closed": "Closed"}
ACTION_LABELS = {"quote_request": "Quote request", "booking": "Booking", "decline": "Decline",
                 "reschedule": "Reschedule", "seller_update": "Seller update"}


def _safe_next(nxt: str, default: str) -> str:
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else default


def _timeline(s: co.Schedule, today: date) -> dict:
    first = min(s.first_day, today) - timedelta(days=1)
    last = max(s.last_day, today) + timedelta(days=2)
    span = (last - first).days + 1

    def pct(d: date) -> float:
        return round(100 * (d - first).days / span, 3)

    ticks, d = [], first
    while d <= last:
        if d.weekday() == 0:
            ticks.append({"left": pct(d), "label": f"{d:%b %-d}"})
        d += timedelta(days=1)
    rows = [{"v": v, "left": pct(v.start), "width": max(round(100 * v.days / span, 3), 1.2)} for v in s.tasks]
    return {"rows": rows, "ticks": ticks, "today": pct(today),
            "target": pct(s.listing.target_live) if s.listing.target_live else None}


def mount(app: FastAPI, *, current, render, check_csrf, svc, cfg, today_fn=date.today) -> None:

    def own(db, model, id_, realtor):
        row = db.get(model, id_)
        if row is None or row.realtor_id != realtor.id:
            raise HTTPException(status_code=404)
        return row

    def pending_counts(db, realtor_id) -> dict[str, int]:
        return dict(db.execute(select(Action.listing_id, func.count()).where(
            Action.realtor_id == realtor_id, Action.status == "pending").group_by(Action.listing_id)).all())

    # --- listings ------------------------------------------------------------------
    @app.get("/listings", response_class=HTMLResponse)
    def listings(request: Request, view: str = "active", ctx=Depends(current)):
        realtor, csrf, db = ctx
        today = today_fn()
        stmt = select(CoordListing).where(CoordListing.realtor_id == realtor.id)
        if view != "all":
            stmt = stmt.where(CoordListing.stage.not_in(["closed"]))
        rows = db.scalars(stmt.order_by(CoordListing.target_live)).all()
        counts = pending_counts(db, realtor.id)
        items = []
        for l in rows:
            s = co.compute(db, l, today)
            nxt = next((v for v in s.tasks if v.task.status != "done"), None)
            items.append({"l": l, "s": s, "pending": counts.get(l.id, 0), "next": nxt})
        order = {"late": 0, "tight": 1, "on_track": 2, "unset": 3}
        items.sort(key=lambda i: (i["l"].stage == "live", order[i["s"].health], -i["pending"]))
        stats = {
            "in_prep": sum(1 for i in items if i["l"].stage in ("signed", "prep")),
            "live": sum(1 for i in items if i["l"].stage == "live"),
            "at_risk": sum(1 for i in items if i["l"].stage in ("signed", "prep") and i["s"].health in ("late", "tight")),
            "needs_you": sum(counts.values()),
        }
        return render(request, "listings.html", {"realtor": realtor, "csrf": csrf, "items": items, "view": view,
                                                 "stats": stats, "stages": STAGE_LABELS, "today": today})

    @app.get("/listings/new", response_class=HTMLResponse)
    def listing_new(request: Request, ctx=Depends(current), error: str = ""):
        realtor, csrf, db = ctx
        today = today_fn()
        return render(request, "listing_new.html", {
            "realtor": realtor, "csrf": csrf, "scopes": co.SCOPE_OPTIONS, "error": error,
            "default_start": today + timedelta(days=1), "default_live": today + timedelta(days=21)})

    @app.post("/listings/new")
    def listing_create(request: Request, ctx=Depends(current), csrf_token: str = Form(...),
                       address: str = Form(...), city: str = Form(""), seller_name: str = Form(""),
                       seller_email: str = Form(""), seller_phone: str = Form(""), list_price: str = Form(""),
                       prep_start: str = Form(""), target_live: str = Form(""), access_notes: str = Form(""),
                       scope: list[str] = Form([])):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        try:
            start = date.fromisoformat(prep_start) if prep_start else None
            live = date.fromisoformat(target_live) if target_live else None
            price = int("".join(c for c in list_price if c.isdigit())) if list_price.strip() else None
        except ValueError:
            return RedirectResponse(f"/listings/new?error={urlquote('Check the dates and price.')}", status_code=303)
        if not address.strip():
            return RedirectResponse(f"/listings/new?error={urlquote('Address is required.')}", status_code=303)
        listing = co.create_listing(
            db, realtor, address=address, target_live=live, prep_start=start, today=today_fn(),
            scope={s for s in scope if s in co.SCOPE_OPTIONS}, city=city.strip() or None,
            seller_name=seller_name.strip() or None, seller_email=seller_email.strip() or None,
            seller_phone=e164(seller_phone), list_price=price, access_notes=access_notes.strip() or None)
        db.commit()
        return RedirectResponse(f"/listings/{listing.id}?created=1", status_code=303)

    @app.get("/listings/{listing_id}", response_class=HTMLResponse)
    def listing_page(request: Request, listing_id: str, ctx=Depends(current)):
        realtor, csrf, db = ctx
        today = today_fn()
        listing = own(db, CoordListing, listing_id, realtor)
        s = co.compute(db, listing, today)
        actions = db.scalars(select(Action).where(Action.listing_id == listing.id, Action.status == "pending")
                             .order_by(Action.created_at)).all()
        quotes = db.scalars(select(Quote).where(Quote.realtor_id == realtor.id, Quote.task_id.in_(
            [v.task.id for v in s.tasks]))).all()
        received = {}
        for q in quotes:
            if q.status == "received":
                received.setdefault(q.task_id, []).append(q)
        vendors = {v.id: v for v in db.scalars(select(Vendor).where(Vendor.realtor_id == realtor.id))}
        spent = sum(v.task.cost or 0 for v in s.tasks if v.task.status in ("booked", "done"))
        events = db.scalars(select(Event).where(Event.realtor_id == realtor.id).order_by(Event.at.desc()).limit(200)).all()
        events = [e for e in events if (e.detail or {}).get("listing_id") == listing.id][:12]
        return render(request, "listing.html", {
            "realtor": realtor, "csrf": csrf, "l": listing, "s": s, "tl": _timeline(s, today), "today": today,
            "actions": actions, "received": received, "vendors": vendors, "spent": spent, "events": events,
            "stages": STAGE_LABELS, "stage_list": LISTING_STAGES, "labels": ACTION_LABELS, "trades": co.TRADES})

    @app.post("/listings/{listing_id}/stage")
    def listing_stage(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                      stage: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        if stage in LISTING_STAGES:
            listing.stage = stage
            log_event(db, "stage_changed", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id, stage=stage)
            db.commit()
        return RedirectResponse(f"/listings/{listing.id}", status_code=303)

    # --- tasks -------------------------------------------------------------------------
    @app.get("/listings/{listing_id}/t/{task_id}", response_class=HTMLResponse)
    def task_page(request: Request, listing_id: str, task_id: str, ctx=Depends(current), error: str = "",
                  done: str = ""):
        realtor, csrf, db = ctx
        today = today_fn()
        listing = own(db, CoordListing, listing_id, realtor)
        task = own(db, CoordTask, task_id, realtor)
        if task.listing_id != listing.id:
            raise HTTPException(status_code=404)
        s = co.compute(db, listing, today)
        quotes = db.scalars(select(Quote).where(Quote.task_id == task.id).order_by(Quote.amount.is_(None), Quote.amount)).all()
        vendors = {v.id: v for v in db.scalars(select(Vendor).where(Vendor.realtor_id == realtor.id))}
        asked = {q.vendor_id for q in quotes}
        available = [v for v in vendors.values() if v.trade == task.trade and v.id not in asked]
        actions = db.scalars(select(Action).where(Action.task_id == task.id, Action.status == "pending")).all()
        deps = [s.by_key[k] for k in task.depends_on if k in s.by_key]
        blocks = [v for v in s.tasks if task.key in (v.task.depends_on or [])]
        planned = s.by_key[task.key]
        impact = {}
        for q in quotes:
            if q.status == "received" and q.earliest:
                impact[q.id] = max((q.earliest - planned.start).days, 0)
        return render(request, "task.html", {
            "realtor": realtor, "csrf": csrf, "l": listing, "t": task, "s": s, "v": planned, "quotes": quotes,
            "vendors": vendors, "available": available, "actions": actions, "deps": deps, "blocks": blocks,
            "impact": impact, "error": error, "done": done, "trades": co.TRADES, "labels": ACTION_LABELS,
            "scope": co.SCOPES.get(task.key, "")})

    def task_redirect(listing_id, task_id, **q):
        qs = "&".join(f"{k}={urlquote(str(v))}" for k, v in q.items())
        return RedirectResponse(f"/listings/{listing_id}/t/{task_id}" + (f"?{qs}" if qs else ""), status_code=303)

    @app.post("/listings/{listing_id}/t/{task_id}/request")
    def task_request(request: Request, listing_id: str, task_id: str, ctx=Depends(current),
                     csrf_token: str = Form(...), vendor_ids: list[str] = Form([])):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        task = own(db, CoordTask, task_id, realtor)
        try:
            n = len(co.draft_quote_requests(db, realtor, task, today_fn(), vendor_ids=vendor_ids or None))
        except co.CoordError as e:
            return task_redirect(listing_id, task_id, error=str(e))
        db.commit()
        return task_redirect(listing_id, task_id, done=f"{n} quote request{'s' if n > 1 else ''} drafted for your OK.")

    @app.post("/listings/{listing_id}/t/{task_id}/move")
    def task_move(request: Request, listing_id: str, task_id: str, ctx=Depends(current),
                  csrf_token: str = Form(...), start: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        task = own(db, CoordTask, task_id, realtor)
        try:
            n = len(co.move_task(db, realtor, task, date.fromisoformat(start), today_fn()))
        except ValueError:
            return task_redirect(listing_id, task_id, error="Pick a date.")
        db.commit()
        msg = "Date moved." + (f" {n} message{'s' if n > 1 else ''} drafted for your OK." if n else "")
        return task_redirect(listing_id, task_id, done=msg)

    @app.post("/listings/{listing_id}/t/{task_id}/done")
    def task_done(request: Request, listing_id: str, task_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        co.complete_task(db, realtor, own(db, CoordTask, task_id, realtor), today_fn())
        db.commit()
        return RedirectResponse(f"/listings/{listing_id}", status_code=303)

    @app.post("/listings/{listing_id}/t/{task_id}/simulate")
    def task_simulate(request: Request, listing_id: str, task_id: str, ctx=Depends(current),
                      csrf_token: str = Form(...)):
        if not cfg.dev_mode:
            raise HTTPException(status_code=404)
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        n = co.simulate_replies(db, own(db, CoordTask, task_id, realtor), today_fn())
        db.commit()
        return task_redirect(listing_id, task_id, done=f"{n} simulated vendor repl{'ies' if n != 1 else 'y'}.")

    @app.post("/quotes/{quote_id}/accept")
    def quote_accept(request: Request, quote_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        q = own(db, Quote, quote_id, realtor)
        task = db.get(CoordTask, q.task_id)
        try:
            n = len(co.accept_quote(db, realtor, q, today_fn()))
        except co.CoordError as e:
            return task_redirect(task.listing_id, task.id, error=str(e))
        db.commit()
        return task_redirect(task.listing_id, task.id, done=f"Booked. {n} message{'s' if n > 1 else ''} drafted for your OK.")

    # --- needs you -----------------------------------------------------------------------
    @app.get("/actions", response_class=HTMLResponse)
    def actions_page(request: Request, ctx=Depends(current), done: str = "", error: str = ""):
        realtor, csrf, db = ctx
        rows = db.scalars(select(Action).where(Action.realtor_id == realtor.id, Action.status == "pending")
                          .order_by(Action.created_at)).all()
        listings = {l.id: l for l in db.scalars(select(CoordListing).where(CoordListing.realtor_id == realtor.id))}
        groups: dict[str, list[Action]] = {}
        for a in rows:
            groups.setdefault(a.listing_id, []).append(a)
        recent = db.scalars(select(Action).where(Action.realtor_id == realtor.id, Action.status != "pending")
                            .order_by(Action.decided_at.desc()).limit(8)).all()
        return render(request, "actions.html", {"realtor": realtor, "csrf": csrf, "groups": groups, "total": len(rows),
                                                "listings": listings, "labels": ACTION_LABELS, "recent": recent,
                                                "done": done, "error": error})

    @app.post("/actions/{action_id}/approve")
    def action_approve(request: Request, action_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                       body: str = Form(...), subject: str = Form(None), next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        a = own(db, Action, action_id, realtor)
        back = _safe_next(next, "/actions")
        sep = "&" if "?" in back else "?"
        try:
            co.approve_action(db, svc, realtor, a, body=body, subject=subject)
        except co.CoordError as e:
            return RedirectResponse(f"{back}{sep}error={urlquote(str(e))}", status_code=303)
        db.commit()
        what = "Sent" if a.status == "sent" else "Couldn't send"
        test = " (logged in test mode)" if (a.channel == "email" and not cfg.email_send_live) or (
            a.channel == "sms" and not cfg.sms_send_live) else ""
        return RedirectResponse(f"{back}{sep}done={urlquote(f'{what} to {a.to_name}{test}.')}", status_code=303)

    @app.post("/actions/{action_id}/dismiss")
    def action_dismiss(request: Request, action_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                       next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        a = own(db, Action, action_id, realtor)
        back = _safe_next(next, "/actions")
        sep = "&" if "?" in back else "?"
        try:
            co.dismiss_action(db, realtor, a)
        except co.CoordError as e:
            return RedirectResponse(f"{back}{sep}error={urlquote(str(e))}", status_code=303)
        db.commit()
        return RedirectResponse(f"{back}{sep}done={urlquote('Dismissed. Nothing was sent.')}", status_code=303)

    # --- vendors -----------------------------------------------------------------------------
    @app.get("/vendors", response_class=HTMLResponse)
    def vendors_page(request: Request, ctx=Depends(current), saved: int = 0):
        realtor, csrf, db = ctx
        vendors = db.scalars(select(Vendor).where(Vendor.realtor_id == realtor.id)
                             .order_by(Vendor.trade, Vendor.preferred.desc(), Vendor.name)).all()
        jobs = dict(db.execute(select(CoordTask.vendor_id, func.count()).where(
            CoordTask.realtor_id == realtor.id, CoordTask.vendor_id.is_not(None)).group_by(CoordTask.vendor_id)).all())
        by_trade: dict[str, list[Vendor]] = {t: [] for t in co.TRADES}
        for v in vendors:
            by_trade.setdefault(v.trade, []).append(v)
        return render(request, "vendors.html", {"realtor": realtor, "csrf": csrf, "by_trade": by_trade,
                                                "trades": co.TRADES, "jobs": jobs, "saved": saved})

    @app.post("/vendors")
    def vendor_add(request: Request, ctx=Depends(current), csrf_token: str = Form(...), name: str = Form(...),
                   company: str = Form(""), trade: str = Form(...), email: str = Form(""), phone: str = Form(""),
                   prefers: str = Form("email"), preferred: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        if trade not in co.TRADES or not name.strip():
            raise HTTPException(status_code=400, detail="Name and trade are required.")
        db.add(Vendor(realtor_id=realtor.id, name=name.strip(), company=company.strip() or None, trade=trade,
                      email=email.strip().lower() or None, phone=e164(phone),
                      prefers="sms" if prefers == "sms" else "email", preferred=bool(preferred)))
        db.commit()
        return RedirectResponse("/vendors?saved=1", status_code=303)

    @app.post("/vendors/{vendor_id}/preferred")
    def vendor_pref(request: Request, vendor_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        v = own(db, Vendor, vendor_id, realtor)
        v.preferred = not v.preferred
        db.commit()
        return RedirectResponse("/vendors", status_code=303)
