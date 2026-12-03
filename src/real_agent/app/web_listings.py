"""Realtor-facing pages for the listing coordinator: listings, a listing's plan, checklist, costs,
task + quotes, the "Needs you" approval queue, approval rules, and vendors."""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from urllib.parse import quote as urlquote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select

from real_agent.app import coordinator as co
from real_agent.app.db import (
    LISTING_STAGES, Action, CoordListing, CoordTask, Event, Quote, Vendor, log_event,
)
from real_agent.app.seed import e164

STAGE_LABELS = {"pitch": "Pitch", "signed": "Signed", "prep": "In prep", "live": "Live",
                "in_escrow": "In escrow", "closed": "Closed"}
ACTION_LABELS = {"quote_request": "Quote request", "booking": "Booking", "decline": "Decline",
                 "reschedule": "Reschedule", "seller_update": "Seller update", "cost_summary": "Cost summary"}
COST_STATES = {"not_asked": "Not asked yet", "asking": "Waiting on quotes", "quoted": "Quotes in",
               "booked": "Booked", "done": "Done"}


def _safe_next(nxt: str, default: str) -> str:
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else default


def _int(raw: str | None) -> int | None:
    digits = "".join(c for c in (raw or "") if c.isdigit())
    return int(digits) if digits else None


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

    def back(path: str, **q) -> RedirectResponse:
        qs = "&".join(f"{k}={urlquote(str(v))}" for k, v in q.items())
        sep = "&" if "?" in path else "?"
        return RedirectResponse(path + (sep + qs if qs else ""), status_code=303)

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
            items.append({"l": l, "s": s, "pending": counts.get(l.id, 0), "next": nxt, "c": co.cost_summary(db, l)})
        order = {"late": 0, "tight": 1, "on_track": 2, "unset": 3}
        items.sort(key=lambda i: (i["l"].stage == "live", order[i["s"].health], -i["pending"]))
        stats = {
            "in_prep": sum(1 for i in items if i["l"].stage in ("signed", "prep")),
            "live": sum(1 for i in items if i["l"].stage == "live"),
            "at_risk": sum(1 for i in items if i["l"].stage in ("signed", "prep") and i["s"].health in ("late", "tight")),
            "needs_you": sum(counts.values()),
        }
        settings = co.settings_for(db, realtor.id)
        db.commit()
        return render(request, "listings.html", {"realtor": realtor, "csrf": csrf, "items": items, "view": view,
                                                 "stats": stats, "stages": STAGE_LABELS, "today": today,
                                                 "rule": co.describe_rule(settings)})

    @app.get("/listings/new", response_class=HTMLResponse)
    def listing_new(request: Request, ctx=Depends(current), error: str = ""):
        realtor, csrf, db = ctx
        today = today_fn()
        have = {t for (t,) in db.execute(select(Vendor.trade).where(Vendor.realtor_id == realtor.id)).all()}
        return render(request, "listing_new.html", {
            "realtor": realtor, "csrf": csrf, "groups": co.GROUPS, "trades": co.TRADES, "have": have,
            "error": error, "default_start": today + timedelta(days=1), "default_live": today + timedelta(days=21)})

    @app.post("/listings/new")
    async def listing_create(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        address = (form.get("address") or "").strip()
        try:
            start = date.fromisoformat(form["prep_start"]) if form.get("prep_start") else None
            live = date.fromisoformat(form["target_live"]) if form.get("target_live") else None
        except ValueError:
            return back("/listings/new", error="Check the dates.")
        if not address:
            return back("/listings/new", error="Address is required.")
        scope = {k for k in form.getlist("scope") if k in co.ITEMS}
        notes = {k[5:]: v for k, v in form.items() if k.startswith("note_") and k[5:] in co.ITEMS and v.strip()}
        listing = co.create_listing(
            db, realtor, address=address, target_live=live, prep_start=start, today=today_fn(), scope=scope,
            notes=notes, svc=svc, city=(form.get("city") or "").strip() or None,
            seller_name=(form.get("seller_name") or "").strip() or None,
            seller_email=(form.get("seller_email") or "").strip() or None,
            seller_phone=e164(form.get("seller_phone")), list_price=_int(form.get("list_price")),
            access_notes=(form.get("access_notes") or "").strip() or None)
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
        events = db.scalars(select(Event).where(Event.realtor_id == realtor.id).order_by(Event.at.desc()).limit(300)).all()
        events = [e for e in events if (e.detail or {}).get("listing_id") == listing.id][:12]
        settings = co.settings_for(db, realtor.id)
        cs = co.cost_summary(db, listing)
        db.commit()
        return render(request, "listing.html", {
            "realtor": realtor, "csrf": csrf, "l": listing, "s": s, "tl": _timeline(s, today), "today": today,
            "actions": actions, "received": received, "vendors": vendors, "events": events, "cs": cs,
            "settings": settings, "rule": co.describe_rule(settings, listing), "cap": co.cap_for(settings, listing),
            "stages": STAGE_LABELS, "stage_list": LISTING_STAGES, "labels": ACTION_LABELS, "trades": co.TRADES,
            "cost_states": COST_STATES})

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

    @app.post("/listings/{listing_id}/cap")
    def listing_cap(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                    mode: str = Form("default"), cap: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        listing.auto_cap = None if mode == "default" else (0 if mode == "off" else _int(cap))
        log_event(db, "listing_cap_set", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
                  cap=listing.auto_cap)
        db.commit()
        return back(f"/listings/{listing.id}", done="Auto-book limit for this listing saved.")

    # --- checklist ----------------------------------------------------------------------
    @app.get("/listings/{listing_id}/checklist", response_class=HTMLResponse)
    def checklist_page(request: Request, listing_id: str, ctx=Depends(current)):
        realtor, csrf, db = ctx
        listing = own(db, CoordListing, listing_id, realtor)
        tasks = {t.key: t for t in db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id))}
        have = {t for (t,) in db.execute(select(Vendor.trade).where(Vendor.realtor_id == realtor.id)).all()}
        core = [i for i in co.CATALOG if i.group == "core"]
        return render(request, "checklist.html", {"realtor": realtor, "csrf": csrf, "l": listing, "tasks": tasks,
                                                  "groups": co.GROUPS, "core": core, "trades": co.TRADES,
                                                  "have": have})

    @app.post("/listings/{listing_id}/checklist")
    async def checklist_save(request: Request, listing_id: str, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        listing = own(db, CoordListing, listing_id, realtor)
        wanted = {k for k in form.getlist("scope") if k in co.ITEMS}
        notes = {k[5:]: v for k, v in form.items() if k.startswith("note_") and k[5:] in co.ITEMS}
        change = co.set_checklist(db, realtor, listing, wanted, notes, today_fn(), svc=svc)
        db.commit()
        return back(f"/listings/{listing.id}", done=change.summary())

    # --- costs ----------------------------------------------------------------------------
    @app.get("/listings/{listing_id}/costs", response_class=HTMLResponse)
    def costs_page(request: Request, listing_id: str, ctx=Depends(current), done: str = "", error: str = ""):
        realtor, csrf, db = ctx
        listing = own(db, CoordListing, listing_id, realtor)
        return render(request, "costs.html", {"realtor": realtor, "csrf": csrf, "l": listing,
                                              "cs": co.cost_summary(db, listing), "states": COST_STATES,
                                              "trades": co.TRADES, "done": done, "error": error,
                                              "stages": STAGE_LABELS})

    @app.get("/listings/{listing_id}/costs.csv")
    def costs_csv(listing_id: str, ctx=Depends(current)):
        realtor, _, db = ctx
        listing = own(db, CoordListing, listing_id, realtor)
        cs = co.cost_summary(db, listing)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Item", "Vendor", "Status", "Quotes low", "Quotes high", "Booked", "Final"])
        for r in cs.rows:
            w.writerow([r.task.title, r.vendor or "", COST_STATES[r.state], r.low or "", r.high or "",
                        r.booked or "", r.final if r.final is not None else ""])
        w.writerow([])
        w.writerow(["Committed", "", "", "", "", "", cs.committed])
        name = "".join(c if c.isalnum() else "-" for c in listing.address).strip("-").lower()
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}-prep-costs.csv"'})

    @app.post("/listings/{listing_id}/costs/draft")
    def costs_draft(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        try:
            co.draft_cost_summary(db, realtor, listing)
        except co.CoordError as e:
            return back(f"/listings/{listing.id}/costs", error=str(e))
        db.commit()
        return back(f"/listings/{listing.id}", done="Cost summary drafted. Review it under Needs you below.")

    # --- tasks -------------------------------------------------------------------------
    @app.get("/listings/{listing_id}/t/{task_id}", response_class=HTMLResponse)
    def task_page(request: Request, listing_id: str, task_id: str, ctx=Depends(current), error: str = "",
                  done: str = ""):
        realtor, csrf, db = ctx
        today = today_fn()
        listing = own(db, CoordListing, listing_id, realtor)
        task = own(db, CoordTask, task_id, realtor)
        if task.listing_id != listing.id or task.status == "skipped":
            raise HTTPException(status_code=404)
        s = co.compute(db, listing, today)
        quotes = db.scalars(select(Quote).where(Quote.task_id == task.id).order_by(Quote.amount.is_(None), Quote.amount)).all()
        vendors = {v.id: v for v in db.scalars(select(Vendor).where(Vendor.realtor_id == realtor.id))}
        asked = {q.vendor_id for q in quotes if q.status != "withdrawn"}
        available = [v for v in vendors.values() if v.trade == task.trade and v.id not in asked]
        actions = db.scalars(select(Action).where(Action.task_id == task.id, Action.status == "pending")).all()
        deps = [s.by_key[k] for k in task.depends_on if k in s.by_key]
        blocks = [v for v in s.tasks if task.key in (v.task.depends_on or [])]
        planned = s.by_key[task.key]
        live_if = {q.id: co.preview_live(db, q, today) for q in quotes if q.status == "received"}
        settings = co.settings_for(db, realtor.id)
        auto_note = db.scalars(select(Event).where(Event.realtor_id == realtor.id, Event.kind.in_(
            ["auto_booked", "auto_book_skipped"])).order_by(Event.at.desc()).limit(50)).all()
        auto_note = next((e for e in auto_note if (e.detail or {}).get("task") == task.key
                          and (e.detail or {}).get("listing_id") == listing.id), None)
        db.commit()
        return render(request, "task.html", {
            "realtor": realtor, "csrf": csrf, "l": listing, "t": task, "s": s, "v": planned, "quotes": quotes,
            "vendors": vendors, "available": available, "actions": actions, "deps": deps, "blocks": blocks,
            "live_if": live_if, "error": error, "done": done, "trades": co.TRADES, "labels": ACTION_LABELS,
            "scope": co.scope_text(task), "rule": co.describe_rule(settings, listing),
            "cap": co.cap_for(settings, listing), "auto_note": auto_note})

    def task_redirect(listing_id, task_id, **q):
        return back(f"/listings/{listing_id}/t/{task_id}", **q)

    @app.post("/listings/{listing_id}/t/{task_id}/request")
    def task_request(request: Request, listing_id: str, task_id: str, ctx=Depends(current),
                     csrf_token: str = Form(...), vendor_ids: list[str] = Form([])):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        task = own(db, CoordTask, task_id, realtor)
        try:
            acts = co.draft_quote_requests(db, realtor, task, today_fn(), vendor_ids=vendor_ids or None, svc=svc)
        except co.CoordError as e:
            return task_redirect(listing_id, task_id, error=str(e))
        db.commit()
        n, sent = len(acts), sum(1 for a in acts if a.auto)
        msg = (f"{n} quote request{'s' if n > 1 else ''} sent under your rules." if sent
               else f"{n} quote request{'s' if n > 1 else ''} drafted for your OK.")
        return task_redirect(listing_id, task_id, done=msg)

    @app.post("/listings/{listing_id}/t/{task_id}/notes")
    def task_notes(request: Request, listing_id: str, task_id: str, ctx=Depends(current),
                   csrf_token: str = Form(...), notes: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        task = own(db, CoordTask, task_id, realtor)
        task.notes = notes.strip() or None
        db.commit()
        return task_redirect(listing_id, task_id, done="Details saved. New quote requests will include them.")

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
    def task_done(request: Request, listing_id: str, task_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                  final_cost: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        co.complete_task(db, realtor, own(db, CoordTask, task_id, realtor), today_fn(), final_cost=_int(final_cost))
        db.commit()
        return RedirectResponse(f"/listings/{listing_id}", status_code=303)

    @app.post("/listings/{listing_id}/t/{task_id}/simulate")
    def task_simulate(request: Request, listing_id: str, task_id: str, ctx=Depends(current),
                      csrf_token: str = Form(...)):
        if not cfg.dev_mode:
            raise HTTPException(status_code=404)
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        results = co.simulate_replies(db, own(db, CoordTask, task_id, realtor), today_fn(), svc=svc, realtor=realtor)
        db.commit()
        n = len(results)
        booked = next((r for r in results if r.booked), None)
        msg = f"{n} simulated vendor repl{'ies' if n != 1 else 'y'}." + (f" {booked.reason}" if booked else "")
        return task_redirect(listing_id, task_id, done=msg)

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

    # --- approval rules --------------------------------------------------------------------
    @app.get("/rules", response_class=HTMLResponse)
    def rules_page(request: Request, ctx=Depends(current), saved: int = 0):
        realtor, csrf, db = ctx
        settings = co.settings_for(db, realtor.id)
        overrides = db.scalars(select(CoordListing).where(CoordListing.realtor_id == realtor.id,
                                                          CoordListing.auto_cap.is_not(None))).all()
        recent = db.scalars(select(Event).where(Event.realtor_id == realtor.id, Event.kind.in_(
            ["auto_booked", "auto_book_skipped"])).order_by(Event.at.desc()).limit(8)).all()
        listings = {l.id: l for l in db.scalars(select(CoordListing).where(CoordListing.realtor_id == realtor.id))}
        db.commit()
        return render(request, "rules.html", {"realtor": realtor, "csrf": csrf, "st": settings, "saved": saved,
                                              "overrides": overrides, "recent": recent, "listings": listings,
                                              "rule": co.describe_rule(settings)})

    @app.post("/rules")
    def rules_save(request: Request, ctx=Depends(current), csrf_token: str = Form(...),
                   auto_book: str = Form(""), auto_book_max: str = Form(""), on_time_only: str = Form(""),
                   preferred_only: str = Form(""), auto_send_requests: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        st = co.settings_for(db, realtor.id)
        st.auto_book = bool(auto_book)
        st.auto_book_max = _int(auto_book_max) or st.auto_book_max
        st.on_time_only, st.preferred_only = bool(on_time_only), bool(preferred_only)
        st.auto_send_requests = bool(auto_send_requests)
        log_event(db, "rules_saved", f"realtor:{realtor.id}", realtor.id, None, auto_book=st.auto_book,
                  cap=st.auto_book_max, on_time_only=st.on_time_only, preferred_only=st.preferred_only,
                  auto_send_requests=st.auto_send_requests)
        db.commit()
        return RedirectResponse("/rules?saved=1", status_code=303)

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
                            .order_by(Action.decided_at.desc()).limit(10)).all()
        settings = co.settings_for(db, realtor.id)
        db.commit()
        return render(request, "actions.html", {"realtor": realtor, "csrf": csrf, "groups": groups, "total": len(rows),
                                                "listings": listings, "labels": ACTION_LABELS, "recent": recent,
                                                "done": done, "error": error, "rule": co.describe_rule(settings)})

    @app.post("/actions/{action_id}/approve")
    def action_approve(request: Request, action_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                       body: str = Form(...), subject: str = Form(None), next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        a = own(db, Action, action_id, realtor)
        dest = _safe_next(next, "/actions")
        try:
            co.approve_action(db, svc, realtor, a, body=body, subject=subject)
        except co.CoordError as e:
            return back(dest, error=str(e))
        db.commit()
        what = "Sent" if a.status == "sent" else "Couldn't send"
        test = " (logged in test mode)" if (a.channel == "email" and not cfg.email_send_live) or (
            a.channel == "sms" and not cfg.sms_send_live) else ""
        return back(dest, done=f"{what} to {a.to_name}{test}.")

    @app.post("/actions/{action_id}/dismiss")
    def action_dismiss(request: Request, action_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                       next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        a = own(db, Action, action_id, realtor)
        dest = _safe_next(next, "/actions")
        try:
            co.dismiss_action(db, realtor, a)
        except co.CoordError as e:
            return back(dest, error=str(e))
        db.commit()
        return back(dest, done="Dismissed. Nothing was sent.")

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
