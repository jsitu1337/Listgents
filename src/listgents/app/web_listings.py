"""Realtor-facing pages for the listing coordinator: listings, a listing's plan, checklist, costs,
task + quotes, the "Needs you" approval queue, approval rules, and vendors."""

from __future__ import annotations

import csv
import json
import io
from datetime import date, timedelta
from urllib.parse import quote as urlquote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select

import secrets as pysecrets

from listgents.app import coordinator as co
from listgents.app.property_data import TYPES as HOME_TYPES, LookupUnavailable, PropertyLookup, summary
from listgents.app import vendor_inbox as vi
from listgents.app.db import (
    VendorSuggestion,
    LISTING_STAGES, Action, Channel, CoordListing, CoordTask, Event, Nudge, Quote, Vendor, VendorMessage, log_event,
    now,
)
from listgents.app.ingest import ingest_postmark, ingest_twilio
from listgents.app.seed import e164
from listgents.app import vendor_finder as vf
from listgents.app import listing_context as lc
from listgents.app import billing as bl
from listgents.app.address_search import AddressSearch, AddressSearchUnavailable
from listgents.dates import fmt

STAGE_LABELS = {"draft": "Draft", "pitch": "Pitch", "signed": "Signed", "prep": "In prep", "live": "Live",
                "in_escrow": "In escrow", "closed": "Closed"}
# The Listings board: three columns, each holding one or more stages.
COLUMNS = {"draft": ("Draft", "Saved, plan not built yet"), "progress": ("In progress", "Plan built, prep underway"),
           "closed": ("Closed", "Every task done")}
COLUMN_OF = {"draft": "draft", "pitch": "progress", "signed": "progress", "prep": "progress", "live": "progress",
             "in_escrow": "progress", "closed": "closed"}
CLOSED_SHOWN = 8
ACTION_LABELS = {"quote_request": "Quote request", "booking": "Booking", "decline": "Decline",
                 "reschedule": "Reschedule", "seller_update": "Seller update", "cost_summary": "Cost summary",
                 "vendor_reply": "Answer vendor", "followup": "Follow-up", "checkin": "Day-before check-in"}
COST_STATES = {"not_asked": "Not asked yet", "asking": "Waiting on quotes", "quoted": "Quotes in",
               "booked": "Booked", "done": "Done"}


def _safe_next(nxt: str, default: str) -> str:
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else default



def _home_fields(form) -> dict:
    """Beds, baths, size, lot, year and type from the form, plus what the lookup found (location, features)."""
    import json as _json

    def txt(k):
        return (form.get(k) or "").strip() or None

    out = {"beds": _int(form.get("beds")), "baths": txt("baths"), "sqft": _int(form.get("sqft")),
           "lot_sqft": _int(form.get("lot_sqft")), "year_built": _int(form.get("year_built")),
           "property_type": txt("property_type"), "zip": txt("zip")}
    for k in ("latitude", "longitude"):
        try:
            out[k] = float(form.get(k)) if form.get(k) else None
        except ValueError:
            out[k] = None
    try:
        feats = _json.loads(form.get("home_features") or "null")
        out["home_features"] = feats if isinstance(feats, dict) else None
    except ValueError:
        out["home_features"] = None
    out["facts_source"] = "rentcast" if form.get("facts_source") == "rentcast" else (
        "agent" if any(out[k] for k in ("beds", "sqft", "year_built")) else None)
    return out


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
            ticks.append({"left": pct(d), "label": f"{fmt(d, '%b %-d')}"})
        d += timedelta(days=1)
    rows = [{"v": v, "left": pct(v.start), "width": max(round(100 * v.days / span, 3), 1.2)} for v in s.tasks]
    return {"rows": rows, "ticks": ticks, "today": pct(today),
            "target": pct(s.listing.target_live) if s.listing.target_live else None}


def mount(app: FastAPI, *, current, render, check_csrf, svc, cfg, database=None, today_fn=None) -> None:
    today_fn = today_fn or (lambda: vi.local_today(cfg))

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
    def listings(request: Request, view: str = "active", ctx=Depends(current), done: str = ""):
        realtor, csrf, db = ctx
        if realtor.onboarded_at is None:
            return RedirectResponse("/onboarding/profile", status_code=303)
        today = today_fn()
        stmt = select(CoordListing).where(CoordListing.realtor_id == realtor.id)
        rows = db.scalars(stmt.order_by(CoordListing.target_live)).all()
        counts = pending_counts(db, realtor.id)
        items = []
        for l in rows:
            if l.stage == "draft":
                items.append({"l": l, "s": None, "pending": 0, "next": None, "c": None})
                continue
            s = co.compute(db, l, today)
            nxt = next((v for v in s.tasks if v.task.status != "done"), None)
            items.append({"l": l, "s": s, "pending": counts.get(l.id, 0), "next": nxt, "c": co.cost_summary(db, l)})
        order = {"late": 0, "tight": 1, "on_track": 2, "unset": 3}
        items.sort(key=lambda i: (i["l"].stage == "live", order[i["s"].health] if i["s"] else 3, -i["pending"]))
        drafts = [i for i in items if i["l"].stage == "draft"]
        drafts.sort(key=lambda i: i["l"].created_at, reverse=True)
        columns = {k: [i for i in items if COLUMN_OF[i["l"].stage] == k] for k in COLUMNS}
        columns["draft"] = drafts
        columns["closed"].sort(key=lambda i: i["l"].created_at, reverse=True)
        closed_total = len(columns["closed"])
        if view != "all":
            columns["closed"] = columns["closed"][:CLOSED_SHOWN]
        stats = {
            "drafts": len(drafts),
            "in_progress": len(columns["progress"]),
            "at_risk": sum(1 for i in items if i["l"].stage in ("signed", "prep") and i["s"].health in ("late", "tight")),
            "needs_you": sum(counts.values()),
        }
        settings = co.settings_for(db, realtor.id)
        db.commit()
        return render(request, "listings.html", {"realtor": realtor, "csrf": csrf, "items": items, "view": view,
                                                 "stats": stats, "stages": STAGE_LABELS, "today": today, "done": done,
                                                 "columns": columns, "closed_total": closed_total,
                                                 "col_of": COLUMN_OF.get, "columns_meta": COLUMNS,
                                                 "rule": co.describe_rule(settings)})

    lookup_svc = PropertyLookup(cfg)
    app.state.property_lookup = lookup_svc

    addresses = AddressSearch(cfg)
    app.state.address_search = addresses

    @app.get("/listings/address/suggest")
    def address_suggest(q: str = "", s: str = "", ctx=Depends(current)):
        """Address suggestions while the agent types, for the New listing form."""
        realtor, _, _ = ctx
        try:
            return JSONResponse({"ok": True, "suggestions": addresses.suggest(realtor.id, q, s)})
        except AddressSearchUnavailable as e:
            return JSONResponse({"ok": False, "message": str(e), "suggestions": []})

    @app.get("/listings/address/place")
    def address_place(id: str = "", s: str = "", ctx=Depends(current)):
        realtor, _, db = ctx
        try:
            place = addresses.place(id, s)
            from listgents.app import costs

            costs.record(db, "google", "place_details_essentials", realtor_id=realtor.id, purpose="address_pick")
            db.commit()
            return JSONResponse({"ok": True, "place": place})
        except AddressSearchUnavailable as e:
            return JSONResponse({"ok": False, "message": str(e)})

    @app.get("/listings/lookup")
    def listing_lookup(address: str = "", city: str = "", ctx=Depends(current)):
        """Home details by address, for the New listing form."""
        realtor, _, db = ctx
        try:
            facts = lookup_svc.lookup(db, realtor.id, address, city)
        except LookupUnavailable as e:
            db.commit()
            return JSONResponse({"ok": False, "message": str(e)})
        db.commit()
        if facts is None:
            return JSONResponse({"ok": False, "message": "No public record found for that address. "
                                 "Check the street and city, or enter the details by hand."})
        return JSONResponse({"ok": True, "facts": facts.as_dict(), "summary": summary(facts)})

    def own_draft(db, realtor, draft_id: str) -> CoordListing | None:
        if not draft_id:
            return None
        l = own(db, CoordListing, draft_id, realtor)
        return l if l.stage == "draft" else None

    @app.get("/listings/new", response_class=HTMLResponse)
    def listing_new(request: Request, ctx=Depends(current), error: str = "", paid: int = 0, draft: str = "",
                    confirm: int = 0):
        realtor, csrf, db = ctx
        d = own_draft(db, realtor, draft)
        if draft and d is None:  # the plan was built meanwhile
            return RedirectResponse(f"/listings/{draft}", status_code=303)
        today = today_fn()
        have = {t for (t,) in db.execute(select(Vendor.trade).where(Vendor.realtor_id == realtor.id)).all()}
        st = co.settings_for(db, realtor.id)
        plan = (d.draft_plan or {}) if d else {}
        prefill = {}
        if d:
            for k in ("address", "city", "beds", "baths", "sqft", "lot_sqft", "year_built", "property_type", "zip",
                      "latitude", "longitude", "facts_source", "list_price", "access_notes", "seller_name",
                      "seller_email", "context"):
                v = getattr(d, k)
                if v not in (None, ""):
                    prefill[k] = str(v)
            if d.seller_phone:
                prefill["seller_phone"] = d.seller_phone
            if d.home_features:
                prefill["home_features"] = json.dumps(d.home_features)
            for k in ("prep_start", "target_live"):
                if getattr(d, k):
                    prefill[k] = getattr(d, k).isoformat()
        allow = bl.allowance(db, cfg, app.state.stripe, realtor)
        charge = None
        if not allow.exempt and not allow.free_left:  # building this plan costs a listing
            price = app.state.listing_price() if getattr(app.state, "listing_price", None) else None
            charge = {"price": price.label if price else None, "credit": allow.credits > 0, "nth": allow.made + 1,
                      "refund_days": bl.REFUND_DAYS_USED}
        db.commit()
        return render(request, "listing_new.html", {
            "realtor": realtor, "csrf": csrf, "groups": co.GROUPS, "trades": co.TRADES, "have": have,
            "defaults": set(plan["scope"]) if "scope" in plan else co.default_items(st),
            "default_notes": plan["notes"] if "notes" in plan else (st.default_item_notes or {}),
            "error": error, "default_start": today + timedelta(days=1),
            "default_live": today + timedelta(days=co.days_to_live(st)),
            "lookup_on": lookup_svc.enabled, "home_types": HOME_TYPES, "suggest_on": addresses.enabled,
            "paid": paid, "allow": allow, "draft": d, "prefill": prefill, "charge": charge,
            "confirm": bool(confirm and charge and d)})

    @app.post("/listings/new")
    async def listing_create(request: Request, ctx=Depends(current)):
        """Save a draft (free, nothing sent) or build the plan (uses the free listing or a credit)."""
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        d = own_draft(db, realtor, form.get("draft_id") or "")
        if form.get("draft_id") and d is None:
            return RedirectResponse(f"/listings/{form.get('draft_id')}", status_code=303)
        again = f"/listings/new?draft={d.id}" if d else "/listings/new"
        address = (form.get("address") or "").strip()
        try:
            start = date.fromisoformat(form["prep_start"]) if form.get("prep_start") else None
            live = date.fromisoformat(form["target_live"]) if form.get("target_live") else None
        except ValueError:
            return back(again, error="Check the dates.")
        if not address:
            return back(again, error="Address is required.")
        scope = {k for k in form.getlist("scope") if k in co.ITEMS}
        notes = {k[5:]: v for k, v in form.items() if k.startswith("note_") and k[5:] in co.ITEMS and v.strip()}
        fields = dict(city=(form.get("city") or "").strip() or None,
                      seller_name=(form.get("seller_name") or "").strip() or None,
                      seller_email=(form.get("seller_email") or "").strip() or None,
                      seller_phone=e164(form.get("seller_phone")), list_price=_int(form.get("list_price")),
                      access_notes=(form.get("access_notes") or "").strip() or None, **_home_fields(form))
        building = form.get("save") != "draft"
        allow = bl.allowance(db, cfg, app.state.stripe, realtor)
        pay = confirm = False
        if building and not allow.exempt and not allow.free_left and form.get("save") != "build_ok":
            building, confirm = False, True  # costs a listing: keep it as a draft and ask them to confirm first
        elif building and not allow.can_create:
            building, pay = False, True  # confirmed, but no credit: keep it as a draft, then ask them to pay

        if not building:  # save (or update) the draft
            if d is None:
                d = co.create_listing(db, realtor, address=address, target_live=live, prep_start=start,
                                      today=today_fn(), scope=scope, notes=notes, draft=True, **fields)
            else:
                d.address, d.target_live, d.prep_start = address, live, start or today_fn()
                for k, v in fields.items():
                    setattr(d, k, v)
                co.save_draft_plan(d, scope, notes)
            d.context = (form.get("context") or "").strip() or None
            up = form.get("context_file")
            if up is not None and getattr(up, "filename", ""):
                data = await up.read()
                if data:
                    try:
                        lc.add_text(d, lc.extract_text(up.filename, data), up.filename)
                    except lc.ContextError as e:
                        db.commit()
                        return back(f"/listings/new?draft={d.id}", error=str(e))
            db.commit()
            if confirm:
                return RedirectResponse(f"/listings/new?draft={d.id}&confirm=1", status_code=303)
            if pay:
                return RedirectResponse(f"/billing/new-listing?draft={d.id}", status_code=303)
            return back("/listings", done=f"Saved {address} as a draft. Build the plan when you're ready; "
                                          "nothing goes out until then.")

        if d is None:
            listing = co.create_listing(db, realtor, address=address, target_live=live, prep_start=start,
                                        today=today_fn(), scope=scope, notes=notes, svc=svc, **fields)
            replace = False
        else:
            listing = d
            listing.address, listing.target_live, listing.prep_start = address, live, start or today_fn()
            for k, v in fields.items():
                setattr(listing, k, v)
            co.build_plan(db, realtor, listing, scope, notes, today_fn(), svc=svc)
            replace = True
        bl.use_credit(db, cfg, app.state.stripe, realtor, listing)
        db.commit()
        auto_find(db, realtor, listing)
        note = ""
        try:
            if await take_context(db, realtor, listing, form, replace=replace):
                note = "&read=1"
        except lc.ContextError as e:
            db.rollback()
            note = "&error=" + urlquote(str(e))
        return RedirectResponse(f"/listings/{listing.id}?created=1{note}", status_code=303)

    @app.post("/listings/{listing_id}/draft/delete")
    def draft_delete(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        d = own_draft(db, realtor, listing_id)
        if d is None:
            raise HTTPException(status_code=404)
        address = d.address
        co.delete_listing(db, realtor, d)
        db.commit()
        return back("/listings", done=f"Deleted the draft for {address}.")

    @app.get("/listings/{listing_id}", response_class=HTMLResponse)
    def listing_page(request: Request, listing_id: str, ctx=Depends(current)):
        realtor, csrf, db = ctx
        today = today_fn()
        listing = own(db, CoordListing, listing_id, realtor)
        if listing.stage == "draft":
            return RedirectResponse(f"/listings/new?draft={listing.id}", status_code=303)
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
        heads = db.scalars(select(Nudge).where(Nudge.listing_id == listing.id, Nudge.audience == "realtor",
                                               Nudge.status == "open").order_by(Nudge.created_at)).all()
        gaps = co.setup_gaps(db, realtor, listing) if listing.stage in ("signed", "prep") else None
        db.commit()
        return render(request, "listing.html", {
            "realtor": realtor, "csrf": csrf, "l": listing, "s": s, "tl": _timeline(s, today), "today": today,
            "actions": actions, "received": received, "vendors": vendors, "events": events, "cs": cs, "heads": heads,
            "settings": settings, "rule": co.describe_rule(settings, listing), "cap": co.cap_for(settings, listing),
            "trade_caps": settings.trade_caps or {}, "trades_map": co.TRADES,
            "stages": STAGE_LABELS, "stage_list": LISTING_STAGES, "labels": ACTION_LABELS, "trades": co.TRADES,
            "cost_states": COST_STATES, "gaps": gaps, "finder_on": finder.enabled,
            "ideas": lc.open_suggestions(listing), "catalog": co.ITEMS})

    @app.post("/listings/{listing_id}/pause")
    def listing_pause(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        co.pause_listing(db, realtor, listing)
        db.commit()
        return back(f"/listings/{listing.id}", done="Coordinator paused. Nothing goes out for this listing on its own until you resume.")

    @app.post("/listings/{listing_id}/resume")
    def listing_resume(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        co.resume_listing(db, realtor, listing)
        db.commit()
        return back(f"/listings/{listing.id}", done="Coordinator resumed.")

    finder = vf.VendorFinder(cfg)
    finder.svc = svc  # for the founder alert when a listing reaches its API budget
    app.state.vendor_finder = finder

    def auto_find(db, realtor, listing) -> None:
        """With "Find local vendors" on, look up nearby businesses for each trade with no vendor on file.
        Best effort: a failed search just leaves the Find button on the listing page."""
        if not finder.enabled or not co.settings_for(db, realtor.id).find_vendors:
            return
        for m in co.setup_gaps(db, realtor, listing)["missing"]:
            try:
                finder.suggest(db, realtor.id, listing, m["trade"])
                db.commit()
            except vf.FinderUnavailable:
                db.rollback()
                return
            except Exception:  # noqa: BLE001 - never break creating a listing over a vendor search
                db.rollback()
                return

    async def take_context(db, realtor, listing, form, replace: bool) -> bool:
        """Save typed notes and any uploaded file, then have the coordinator read them. True if it read."""
        before = listing.context or ""
        if replace:
            listing.context = (form.get("context") or "").strip() or None
        else:
            lc.add_text(listing, form.get("context") or "")
        up = form.get("context_file")
        if up is not None and getattr(up, "filename", ""):
            data = await up.read()
            if data:
                lc.add_text(listing, lc.extract_text(up.filename, data), up.filename)
        if (listing.context or "") == before and listing.context_read_at:
            db.commit()
            return False
        if not listing.context:
            lc.read(db, svc, realtor, listing)
            db.commit()
            return False
        db.commit()
        try:
            lc.read(db, svc, realtor, listing)
        except Exception:  # noqa: BLE001 - the notes are saved either way
            db.rollback()
            raise lc.ContextError("Your notes are saved, but the coordinator couldn't read them just now. "
                                  "Try Read again in a minute.")
        db.commit()
        return True

    @app.post("/listings/{listing_id}/context")
    async def listing_context(request: Request, listing_id: str, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        listing = own(db, CoordListing, listing_id, realtor)
        try:
            if form.get("op") == "reread":
                listing.context_read_at = None
                read = await take_context(db, realtor, listing, {"context": listing.context or ""}, replace=True)
            else:
                read = await take_context(db, realtor, listing, form, replace=True)
        except lc.ContextError as e:
            return back(f"/listings/{listing.id}", error=str(e))
        if not read:
            return back(f"/listings/{listing.id}", done="Notes saved." if listing.context else "Notes cleared.")
        n = len(lc.open_suggestions(listing))
        return back(f"/listings/{listing.id}", done=(f"Read your notes: {n} suggestion{'s' if n != 1 else ''} "
                    "below." if n else "Read your notes. Nothing to add to the plan from them."))

    @app.post("/listings/{listing_id}/context/{sid}/{op}")
    def listing_context_op(request: Request, listing_id: str, sid: str, op: str, ctx=Depends(current),
                           csrf_token: str = Form(...), note: str | None = Form(None)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        try:
            if op == "apply":
                msg = lc.apply(db, realtor, listing, sid, today_fn(), svc=svc, note=note)
            elif op == "dismiss":
                lc.dismiss(db, realtor, listing, sid)
                msg = "Dismissed."
            else:
                raise HTTPException(404)
        except lc.ContextError as e:
            return back(f"/listings/{listing.id}", error=str(e))
        db.commit()
        return back(f"/listings/{listing.id}", done=msg)

    @app.post("/listings/{listing_id}/find-vendors")
    def listing_find_vendors(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                             trade: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        if trade not in co.TRADES:
            raise HTTPException(400)
        label = co.TRADES[trade].lower()
        try:
            found = finder.suggest(db, realtor.id, listing, trade)
        except vf.FinderUnavailable as e:
            db.rollback()
            return back(f"/listings/{listing.id}", error=str(e))
        db.commit()
        if not found:
            return back(f"/listings/{listing.id}", error=f"Couldn't find a well-reviewed {label} near this home. "
                        "Add one by hand from Vendors.")
        return back(f"/listings/{listing.id}", done=f"Found {len(found)} {label}{'s' if len(found) != 1 else ''} "
                    "near the home. Keep the ones you want and the coordinator will ask them for a quote.")

    def own_suggestion(db, realtor, sid) -> VendorSuggestion:
        s = db.get(VendorSuggestion, sid)
        if not s or s.realtor_id != realtor.id:
            raise HTTPException(404)
        return s

    @app.post("/suggestions/{sid}/keep")
    def suggestion_keep(request: Request, sid: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        s = own_suggestion(db, realtor, sid)
        v = vf.keep(db, realtor.id, s)
        drafted = 0
        listing = db.get(CoordListing, s.listing_id)
        if listing.stage in ("signed", "prep"):
            for t in co.active_tasks(db, listing.id):
                if t.trade == s.trade and t.status == "todo":
                    try:
                        drafted += len(co.draft_quote_requests(db, realtor, t, today_fn(), vendor_ids=[v.id], svc=svc))
                    except co.CoordError:
                        pass
        db.commit()
        how = "email" if v.email else ("text" if v.phone else "")
        msg = f"Added {v.name} to your vendors."
        if drafted:
            msg += f" Drafted a quote request by {how}; it's under Needs you." if how else " Drafted a quote request."
        return back(f"/listings/{listing.id}", done=msg)

    @app.post("/suggestions/{sid}/skip")
    def suggestion_skip(request: Request, sid: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        s = own_suggestion(db, realtor, sid)
        vf.skip(db, realtor.id, s)
        db.commit()
        return back(f"/listings/{s.listing_id}", done=f"Skipped {s.name}. It won't be suggested again.")

    @app.post("/listings/{listing_id}/draft-requests")
    def listing_draft_requests(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        drafted = 0
        for task in co.setup_gaps(db, realtor, listing)["ready"]:
            try:
                drafted += len(co.draft_quote_requests(db, realtor, task, today_fn(), svc=svc))
            except co.CoordError:
                continue
        db.commit()
        if not drafted:
            return back(f"/listings/{listing.id}", error="Nothing to ask yet: add vendors for these trades first.")
        return back(f"/listings/{listing.id}", done=f"Drafted {drafted} quote request{'s' if drafted != 1 else ''}. "
                    "They're under Needs you, waiting for your OK.")

    @app.post("/listings/{listing_id}/move")
    def listing_move(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                     to: str = Form(...)):
        """A card dragged to another column on the Listings board."""
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        if to not in COLUMNS:
            raise HTTPException(400)
        here = COLUMN_OF[listing.stage]
        if here == to:
            return JSONResponse({"ok": True, "stage": listing.stage})
        if here == "draft":  # a draft starts by building its plan, on the form
            return JSONResponse({"ok": False, "go": f"/listings/new?draft={listing.id}"})
        if to == "draft":
            return JSONResponse({"ok": False, "message": "A listing with a plan can't go back to Draft."})
        if to == "closed":
            co.complete_listing(db, realtor, listing)
        else:  # reopened
            went_live = db.scalar(select(CoordTask).where(CoordTask.listing_id == listing.id, CoordTask.key == "live",
                                                          CoordTask.status == "done"))
            listing.stage = "live" if went_live else "prep"
            log_event(db, "stage_changed", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
                      stage=listing.stage, via="board")
        db.commit()
        return JSONResponse({"ok": True, "stage": listing.stage})

    @app.post("/listings/{listing_id}/complete")
    def listing_complete(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        if listing.stage == "draft":
            return RedirectResponse(f"/listings/new?draft={listing.id}", status_code=303)
        dropped = co.complete_listing(db, realtor, listing)
        db.commit()
        extra = f" {dropped} unsent draft{'s' if dropped != 1 else ''} cleared." if dropped else ""
        return back(f"/listings/{listing.id}", done="Marked complete. It's moved to closed listings and the "
                    "coordinator won't do anything more for it." + extra)

    @app.post("/listings/{listing_id}/delete")
    def listing_delete(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        address = listing.address
        used = co.delete_listing(db, realtor, listing)
        db.commit()
        msg = f"Deleted {address}."
        if not used and not bl.exempt(cfg, app.state.stripe, realtor):
            msg += " Nothing had gone out for it, so it doesn't count toward your listings."
        return back("/listings", done=msg)

    @app.post("/listings/{listing_id}/stage")
    def listing_stage(request: Request, listing_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                      stage: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        listing = own(db, CoordListing, listing_id, realtor)
        if stage in LISTING_STAGES:
            listing.stage = stage
            log_event(db, "stage_changed", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id, stage=stage)
            if stage == "closed":
                from listgents.app.memory import queue_review

                queue_review(db, listing)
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
        auto_find(db, realtor, listing)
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
        available = [v for v in vendors.values() if v.trade == task.trade and v.id not in asked and not v.removed_at]
        available.sort(key=lambda v: (not co.serves(v, listing), not v.preferred, v.name))
        away_ids = {v.id for v in available if not co.serves(v, listing)}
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
        thread = vi.thread_for_task(db, task)
        to_check = [{"vm": vm, "vendor": vendors.get(vm.vendor_id), "cands": vi.candidates(db, vm), "task": task,
                     "listing": listing}
                    for vm in db.scalars(select(VendorMessage).where(VendorMessage.task_id == task.id,
                                                                     VendorMessage.status == "review"))]
        asked_vendors = [vendors[q.vendor_id] for q in quotes if q.status in ("requested", "received", "accepted")]
        db.commit()
        return render(request, "task.html", {
            "thread": thread, "to_check": to_check, "asked_vendors": asked_vendors,
            "realtor": realtor, "csrf": csrf, "l": listing, "t": task, "s": s, "v": planned, "quotes": quotes,
            "vendors": vendors, "available": available, "away_ids": away_ids, "place": co.place_of(listing), "actions": actions, "deps": deps, "blocks": blocks,
            "live_if": live_if, "error": error, "done": done, "trades": co.TRADES, "labels": ACTION_LABELS,
            "scope": co.scope_text(task), "rule": co.describe_rule(settings, listing),
            "cap": co.cap_for(settings, listing, task.trade), "auto_note": auto_note,
            "cancel_reasons": co.CANCEL_REASONS,
            "earlier": [q for q in quotes if q.status == "declined" and q.amount is not None]})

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
        from listgents.app.web_onboarding import rules_context

        realtor, csrf, db = ctx
        settings = co.settings_for(db, realtor.id)
        rctx = rules_context(db, realtor)
        overrides = db.scalars(select(CoordListing).where(CoordListing.realtor_id == realtor.id,
                                                          CoordListing.auto_cap.is_not(None))).all()
        recent = db.scalars(select(Event).where(Event.realtor_id == realtor.id, Event.kind.in_(
            ["auto_booked", "auto_book_skipped"])).order_by(Event.at.desc()).limit(8)).all()
        listings = {l.id: l for l in db.scalars(select(CoordListing).where(CoordListing.realtor_id == realtor.id))}
        db.commit()
        return render(request, "rules.html", {"realtor": realtor, "csrf": csrf, "saved": saved,
                                              "overrides": overrides, "recent": recent, "listings": listings,
                                              **rctx})

    @app.post("/rules")
    async def rules_save(request: Request, ctx=Depends(current)):
        from listgents.app.web_onboarding import save_rules

        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        save_rules(db, realtor, form)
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
        replies = db.scalars(select(VendorMessage).where(VendorMessage.realtor_id == realtor.id,
                                                         VendorMessage.status == "review")
                             .order_by(VendorMessage.received_at)).all()
        reply_ctx = []
        for vm in replies:
            reply_ctx.append({"vm": vm, "vendor": db.get(Vendor, vm.vendor_id),
                              "cands": vi.candidates(db, vm),
                              "task": db.get(CoordTask, vm.task_id) if vm.task_id else None,
                              "listing": listings.get(vm.listing_id)})
        heads = db.scalars(select(Nudge).where(Nudge.realtor_id == realtor.id, Nudge.audience == "realtor",
                                               Nudge.status == "open").order_by(Nudge.created_at)).all()
        db.commit()
        return render(request, "actions.html", {"replies": reply_ctx, "today": today_fn(), "heads": heads,"realtor": realtor, "csrf": csrf, "groups": groups, "total": len(rows),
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
    def vendors_page(request: Request, ctx=Depends(current), saved: int = 0, removed: str = "", added: str = "",
                     open_trade: str = "", error: str = "", added_trade: str = "", updated: str = "",
                     edit: str = ""):
        realtor, csrf, db = ctx
        vendors = db.scalars(select(Vendor).where(Vendor.realtor_id == realtor.id, Vendor.removed_at.is_(None))
                             .order_by(Vendor.trade, Vendor.preferred.desc(), Vendor.name)).all()
        jobs = dict(db.execute(select(CoordTask.vendor_id, func.count()).where(
            CoordTask.realtor_id == realtor.id, CoordTask.vendor_id.is_not(None)).group_by(CoordTask.vendor_id)).all())
        by_trade: dict[str, list[Vendor]] = {t: [] for t in co.TRADES}
        for v in vendors:
            by_trade.setdefault(v.trade, []).append(v)
        gone = db.get(Vendor, removed) if removed else None
        if gone is not None and (gone.realtor_id != realtor.id or not gone.removed_at):
            gone = None
        have = [t for t in co.TRADES if by_trade.get(t)]
        empty = [t for t in co.TRADES if not by_trade.get(t)]
        return render(request, "vendors.html", {"realtor": realtor, "csrf": csrf, "by_trade": by_trade,
                                                "trades": co.TRADES, "jobs": jobs, "saved": saved, "removed": gone,
                                                "added": added, "open_trade": open_trade, "have": have, "empty": empty,
                                                "total": len(vendors), "error": error,
                                                "added_trade": added_trade or (gone.trade if gone else ""),
                                                "updated": updated, "edit_id": edit})

    @app.post("/vendors")
    def vendor_add(request: Request, ctx=Depends(current), csrf_token: str = Form(...), name: str = Form(...),
                   company: str = Form(""), trade: str = Form(...), email: str = Form(""), phone: str = Form(""),
                   prefers: str = Form("email"), preferred: str = Form(""), service_areas: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        if trade not in co.TRADES or not name.strip():
            raise HTTPException(status_code=400, detail="Name and trade are required.")
        if not email.strip() and not phone.strip():
            return back("/vendors", open_trade=trade, error="Add an email or a mobile number so the coordinator "
                        "can reach them.")
        v = Vendor(realtor_id=realtor.id, name=name.strip(), company=company.strip() or None, trade=trade,
                   email=email.strip().lower() or None, phone=e164(phone),
                   prefers="sms" if prefers == "sms" or not email.strip() else "email", preferred=bool(preferred),
                   service_areas=co.parse_areas(service_areas) or None)
        db.add(v)
        db.commit()
        return RedirectResponse(f"/vendors?added={urlquote(v.company or v.name)}&added_trade={trade}#trade-{trade}",
                                status_code=303)

    @app.post("/vendors/{vendor_id}/edit")
    def vendor_edit(request: Request, vendor_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                    name: str = Form(...), company: str = Form(""), trade: str = Form(...), email: str = Form(""),
                    phone: str = Form(""), prefers: str = Form("email"), service_areas: str = Form(""),
                    preferred: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        v = own(db, Vendor, vendor_id, realtor)
        if trade not in co.TRADES or not name.strip():
            return back("/vendors", edit=v.id, error="Name and trade are required.")
        if not email.strip() and not phone.strip():
            return back("/vendors", edit=v.id, error="Keep an email or a mobile number so the coordinator can "
                        "reach them.")
        before = {"trade": v.trade, "email": v.email, "phone": v.phone}
        v.name, v.company, v.trade = name.strip(), company.strip() or None, trade
        v.email, v.phone = email.strip().lower() or None, e164(phone)
        v.prefers = "sms" if (prefers == "sms" and v.phone) or not v.email else "email"
        v.service_areas = co.parse_areas(service_areas) or None
        v.preferred = bool(preferred)
        log_event(db, "vendor_edited", f"realtor:{realtor.id}", realtor.id, None, vendor_id=v.id,
                  changed=[k for k, old in before.items() if getattr(v, k) != old])
        db.commit()
        return RedirectResponse(f"/vendors?updated={urlquote(v.company or v.name)}&added_trade={v.trade}"
                                f"#trade-{v.trade}", status_code=303)

    @app.post("/vendors/{vendor_id}/remove")
    def vendor_remove(request: Request, vendor_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        """Take a vendor off the list. They're never asked again; past quotes and jobs stay on the listings,
        and drafts to them that never went out are dropped."""
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        v = own(db, Vendor, vendor_id, realtor)
        v.removed_at = now()
        dropped = 0
        for a in db.scalars(select(Action).where(Action.vendor_id == v.id, Action.status == "pending")):
            a.status = "dismissed"
            dropped += 1
        log_event(db, "vendor_removed", f"realtor:{realtor.id}", realtor.id, None, vendor_id=v.id,
                  name=v.company or v.name, drafts_dropped=dropped)
        db.commit()
        return RedirectResponse(f"/vendors?removed={v.id}#trade-{v.trade}", status_code=303)

    @app.post("/vendors/{vendor_id}/restore")
    def vendor_restore(request: Request, vendor_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        v = own(db, Vendor, vendor_id, realtor)
        v.removed_at = None
        log_event(db, "vendor_restored", f"realtor:{realtor.id}", realtor.id, None, vendor_id=v.id)
        db.commit()
        return RedirectResponse(f"/vendors?added={urlquote(v.company or v.name)}&added_trade={v.trade}"
                                f"#trade-{v.trade}", status_code=303)

    @app.post("/vendors/{vendor_id}/areas")
    def vendor_areas(request: Request, vendor_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                     service_areas: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        v = own(db, Vendor, vendor_id, realtor)
        v.service_areas = co.parse_areas(service_areas) or None
        log_event(db, "vendor_areas_set", f"realtor:{realtor.id}", realtor.id, None, vendor_id=v.id,
                  areas=v.service_areas)
        db.commit()
        return RedirectResponse("/vendors?saved=2", status_code=303)

    @app.post("/vendors/{vendor_id}/preferred")
    def vendor_pref(request: Request, vendor_id: str, ctx=Depends(current), csrf_token: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        v = own(db, Vendor, vendor_id, realtor)
        v.preferred = not v.preferred
        db.commit()
        return RedirectResponse("/vendors", status_code=303)

    # --- vendor replies the agent couldn't settle ------------------------------------------
    def own_reply(db, realtor, reply_id) -> VendorMessage:
        vm = own(db, VendorMessage, reply_id, realtor)
        if vm.status != "review":
            raise HTTPException(status_code=409, detail="This reply was already handled.")
        return vm

    @app.post("/replies/{reply_id}/quote")
    def reply_quote(request: Request, reply_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                    quote_id: str = Form(...), amount: str = Form(...), earliest: str = Form(""),
                    duration_days: str = Form(""), next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        vm = own_reply(db, realtor, reply_id)
        q = own(db, Quote, quote_id, realtor)
        dest = _safe_next(next, "/actions")
        amt = _int(amount)
        if not amt:
            return back(dest, error="Enter the price.")
        try:
            when = date.fromisoformat(earliest) if earliest else None
            res = vi.resolve_as_quote(db, svc, realtor, vm, q, amt, when, _int(duration_days), today_fn())
        except (ValueError, co.CoordError) as e:
            return back(dest, error=str(e) if isinstance(e, co.CoordError) else "Check the date.")
        db.commit()
        return back(dest, done=vm.outcome)

    @app.post("/replies/{reply_id}/move")
    def reply_move(request: Request, reply_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                   start: str = Form(...), next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        vm = own_reply(db, realtor, reply_id)
        dest = _safe_next(next, "/actions")
        try:
            vi.resolve_move(db, realtor, vm, date.fromisoformat(start), today_fn())
        except (ValueError, co.CoordError) as e:
            return back(dest, error=str(e) if isinstance(e, co.CoordError) else "Pick a date.")
        db.commit()
        return back(dest, done=vm.outcome)

    @app.post("/replies/{reply_id}/read")
    def reply_read(request: Request, reply_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                   next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        vi.resolve_read(db, realtor, own_reply(db, realtor, reply_id))
        db.commit()
        return back(_safe_next(next, "/actions"), done="Marked as read.")

    @app.post("/dev/simulate/vendor-reply")
    def dev_vendor_reply(request: Request, ctx=Depends(current), csrf_token: str = Form(...),
                         vendor_id: str = Form(...), text: str = Form(...), next: str = Form("/actions")):
        """Dev only: send a vendor message through the real webhook code, then run the worker."""
        if not cfg.dev_mode:
            raise HTTPException(status_code=404)
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        v = own(db, Vendor, vendor_id, realtor)
        dest = _safe_next(next, "/actions")
        if v.prefers == "sms" and v.phone:
            num = db.scalar(select(Channel.value).where(Channel.realtor_id == realtor.id, Channel.kind == "sms_number"))
            r = ingest_twilio(db, {"To": num, "From": v.phone, "Body": text,
                                   "MessageSid": "SMsim" + pysecrets.token_hex(8)})
        else:
            hash_ = db.scalar(select(Channel.value).where(Channel.realtor_id == realtor.id,
                                                          Channel.kind == "email_inbound"))
            q = db.scalar(select(Quote).where(Quote.vendor_id == v.id, Quote.status.in_(vi.OPEN_QUOTE))
                          .order_by(Quote.requested_at.desc()))
            tag = vi.reply_tag(hash_, q.id) if q else hash_
            r = ingest_postmark(db, {"From": v.email, "FromFull": {"Email": v.email}, "Subject": "Re: your request",
                                     "TextBody": text, "MailboxHash": tag,
                                     "MessageID": "sim-" + pysecrets.token_hex(8)})
        if r.status != "vendor_reply":
            return back(dest, error=f"Not treated as a vendor reply ({r.status}).")
        if database is not None:
            from listgents.app.worker import run_once
            run_once(database, svc)
        with database.session() as fresh:
            vm = fresh.get(VendorMessage, r.vendor_message_id)
            msg = vm.outcome or f"Reply received ({vm.status})."
        return back(dest, done=("To check: " if vm.status == "review" else "") + msg)

    # --- the proactive loop's heads-ups -----------------------------------------------------------
    @app.post("/nudges/{nudge_id}/dismiss")
    def nudge_dismiss(request: Request, nudge_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                      next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        n = own(db, Nudge, nudge_id, realtor)
        n.status, n.resolved_at = "dismissed", now()
        log_event(db, "nudge_dismissed", f"realtor:{realtor.id}", realtor.id, None, listing_id=n.listing_id, key=n.key)
        db.commit()
        return back(_safe_next(next, "/actions"), done="Dismissed. It won't come back for this.")

    @app.post("/dev/sweep")
    def dev_sweep(request: Request, ctx=Depends(current), csrf_token: str = Form(...), hours: str = Form("0"),
                  next: str = Form("/actions")):
        """Dev only: run the proactive loop now, optionally pretending it's some hours later."""
        if not cfg.dev_mode:
            raise HTTPException(status_code=404)
        from datetime import datetime, timezone

        from listgents.app.proactive import sweep

        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        try:
            offset = int(hours or 0)
        except ValueError:
            offset = 0
        at = datetime.now(timezone.utc) + timedelta(hours=offset)
        report = sweep(db, svc, at=at, realtor_id=realtor.id)
        when = "now" if not offset else f"as if it were {offset} hours from now"
        return back(_safe_next(next, "/actions"), done=f"Ran the proactive check {when}. {report.summary()}")

    # --- editing a listing ----------------------------------------------------------------------
    @app.get("/listings/{listing_id}/edit", response_class=HTMLResponse)
    def listing_edit(request: Request, listing_id: str, ctx=Depends(current), error: str = ""):
        realtor, csrf, db = ctx
        listing = own(db, CoordListing, listing_id, realtor)
        return render(request, "listing_edit.html", {"realtor": realtor, "csrf": csrf, "l": listing, "error": error})

    @app.post("/listings/{listing_id}/edit")
    async def listing_edit_save(request: Request, listing_id: str, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        listing = own(db, CoordListing, listing_id, realtor)
        text = lambda k: (form.get(k) or "").strip() or None  # noqa: E731
        try:
            dates = {k: (date.fromisoformat(form[k]) if form.get(k) else None) for k in ("prep_start", "target_live")}
        except ValueError:
            return back(f"/listings/{listing.id}/edit", error="Check the dates.")
        if not text("address"):
            return back(f"/listings/{listing.id}/edit", error="The address can't be blank.")
        changed = co.update_listing(db, realtor, listing, {
            "address": text("address"), "city": text("city"), "seller_name": text("seller_name"),
            "seller_email": (text("seller_email") or "").lower() or None, "seller_phone": e164(form.get("seller_phone")),
            "list_price": _int(form.get("list_price")), "beds": _int(form.get("beds")), "baths": text("baths"),
            "sqft": _int(form.get("sqft")), "lot_sqft": _int(form.get("lot_sqft")),
            "year_built": _int(form.get("year_built")), "property_type": text("property_type"),
            "access_notes": text("access_notes"), **dates}, today_fn())
        db.commit()
        return back(f"/listings/{listing.id}", done="Saved." if changed else "No changes.")

    # --- cancelling or swapping a booking -------------------------------------------------------------
    @app.post("/listings/{listing_id}/t/{task_id}/cancel")
    def task_cancel(request: Request, listing_id: str, task_id: str, ctx=Depends(current),
                    csrf_token: str = Form(...), reason: str = Form("other"), reask: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        task = own(db, CoordTask, task_id, realtor)
        try:
            acts = co.cancel_booking(db, realtor, task, reason if reason in co.CANCEL_REASONS else "other",
                                     reask=bool(reask), today=today_fn(), svc=svc)
        except co.CoordError as e:
            return task_redirect(listing_id, task_id, error=str(e))
        db.commit()
        pending = sum(1 for a in acts if a.status == "pending")
        sent = sum(1 for a in acts if a.status == "sent")
        msg = "Booking cancelled." + (f" {pending} message{'s' if pending != 1 else ''} waiting for your OK." if pending
                                      else "") + (f" {sent} sent under your rules." if sent else "")
        if task.status == "skipped":
            return back(f"/listings/{listing_id}", done=msg + " The job is off the checklist.")
        return task_redirect(listing_id, task_id, done=msg)

    @app.post("/listings/{listing_id}/t/{task_id}/swap")
    def task_swap(request: Request, listing_id: str, task_id: str, ctx=Depends(current),
                  csrf_token: str = Form(...), quote_id: str = Form(...)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        task = own(db, CoordTask, task_id, realtor)
        q = own(db, Quote, quote_id, realtor)
        try:
            acts = co.swap_booking(db, realtor, task, q, today_fn(), svc=svc)
        except co.CoordError as e:
            db.rollback()
            return task_redirect(listing_id, task_id, error=str(e))
        db.commit()
        v = db.get(Vendor, q.vendor_id)
        return task_redirect(listing_id, task_id,
                             done=f"Switched to {v.company or v.name}. {len(acts)} messages drafted for your OK.")

    @app.post("/replies/{reply_id}/cancel")
    def reply_cancel(request: Request, reply_id: str, ctx=Depends(current), csrf_token: str = Form(...),
                     next: str = Form("/actions")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        vm = own_reply(db, realtor, reply_id)
        task = db.get(CoordTask, vm.task_id) if vm.task_id else None
        dest = _safe_next(next, "/actions")
        if task is None:
            return back(dest, error="Pick which job this is about first.")
        try:
            co.cancel_booking(db, realtor, task, "vendor_cant", reask=True, today=today_fn(), svc=svc)
        except co.CoordError as e:
            return back(dest, error=str(e))
        vm.status, vm.outcome, vm.handled_at = "applied", "Booking cancelled; other vendors asked.", now()
        db.commit()
        return back(dest, done="Booking cancelled and other vendors asked. Check the drafts below.")
