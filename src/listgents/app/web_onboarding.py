"""First-run setup for a realtor: profile and voice, vendors, prep defaults, automations.

Every step saves on its own, so a realtor can stop halfway and pick up later. Finishing sets
`realtors.onboarded_at`; until then, opening Listings sends them here. Each step can be revisited
any time from Settings and the Rules page.
"""

from __future__ import annotations

from urllib.parse import quote as urlquote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select

from listgents.app import account as acct
from listgents.app import coordinator as co
from listgents.app import vendor_import
from listgents.app.db import Channel, CoordTask, Vendor, log_event, now
from listgents.app.seed import e164

STEPS = [("profile", "You"), ("vendors", "Vendors"), ("prep", "Prep defaults"), ("automations", "Automations"),
         ("done", "Ready")]
STEP_KEYS = [k for k, _ in STEPS]
TONES = {
    "Warm and brief": "Warm, brief and professional. First name basis. No exclamation-point overload.",
    "Friendly and casual": "Friendly and casual, like texting someone you've worked with for years. Short sentences.",
    "Formal": "Polite and formal. Full sentences, no slang, sign off with full name and brokerage.",
}
DISCLOSURES = {
    "Mention my assistant": "(Sent by {first}'s assistant. {first} will follow up personally.)",
    "No note": "",
}


def _int(raw) -> int | None:
    digits = "".join(c for c in str(raw or "") if c.isdigit())
    return int(digits) if digits else None


def save_rules(db, realtor, form) -> None:
    """Shared by the onboarding Automations step and the Rules page."""
    st = co.settings_for(db, realtor.id)
    st.auto_book = bool(form.get("auto_book"))
    st.auto_book_max = _int(form.get("auto_book_max")) or st.auto_book_max
    st.on_time_only = bool(form.get("on_time_only"))
    st.preferred_only = bool(form.get("preferred_only"))
    st.auto_send_requests = bool(form.get("auto_send_requests"))
    st.find_vendors = bool(form.get("find_vendors"))
    caps = {}
    for trade in co.TRADES:
        if form.get(f"ask_{trade}"):
            caps[trade] = 0
        else:
            v = _int(form.get(f"cap_{trade}"))
            if v is not None:
                caps[trade] = v
    st.trade_caps = caps or None
    st.auto_followups = bool(form.get("auto_followups"))
    hours = _int(form.get("followup_hours"))
    st.followup_hours = max(4, min(hours, 168)) if hours else None
    st.auto_checkins = bool(form.get("auto_checkins"))
    st.urgent_alerts = bool(form.get("urgent_alerts"))
    if form.get("digest_channel") in ("email", "sms", "off"):
        st.digest_channel = form.get("digest_channel")
    for field, lo, hi in (("digest_hour", 0, 23), ("quiet_start", 0, 23), ("quiet_end", 0, 23)):
        v = _int(form.get(field))
        if v is not None and lo <= v <= hi:
            setattr(st, field, v)
    log_event(db, "rules_saved", f"realtor:{realtor.id}", realtor.id, None, auto_book=st.auto_book,
              cap=st.auto_book_max, trade_caps=caps, on_time_only=st.on_time_only,
              preferred_only=st.preferred_only, auto_send_requests=st.auto_send_requests)


def rules_context(db, realtor) -> dict:
    from listgents.app.proactive import Prefs

    st = co.settings_for(db, realtor.id)
    used = {i.trade for i in co.CATALOG if i.trade}
    return {"st": st, "trade_caps": st.trade_caps or {}, "trades": co.TRADES, "prefs": Prefs.of(st),
            "hours": [(h, f"{(h % 12) or 12}{'am' if h < 12 else 'pm'}") for h in range(24)],
            "cap_trades": [(k, v) for k, v in co.TRADES.items() if k in used], "rule": co.describe_rule(st)}


def mount(app: FastAPI, *, current, render, check_csrf, cfg) -> None:

    def page(request, step: str, ctx: dict):
        realtor, csrf, db = ctx["realtor"], ctx["csrf"], ctx["db"]
        i = STEP_KEYS.index(step)
        base = {"realtor": realtor, "csrf": csrf, "steps": STEPS, "step": step, "i": i,
                "next_step": STEP_KEYS[i + 1] if i + 1 < len(STEPS) else None,
                "prev_step": STEP_KEYS[i - 1] if i > 0 else None,
                "done": request.query_params.get("done", ""), "error": request.query_params.get("error", ""),
                "terms_version": acct.TERMS_VERSION}
        return render(request, f"onboarding_{step}.html", {**base, **{k: v for k, v in ctx.items() if k != "db"}})

    def go(step: str, **q) -> RedirectResponse:
        qs = "&".join(f"{k}={urlquote(str(v))}" for k, v in q.items())
        return RedirectResponse(f"/onboarding/{step}" + (f"?{qs}" if qs else ""), status_code=303)

    @app.get("/onboarding")
    def onboarding_start(ctx=Depends(current)):
        return RedirectResponse("/onboarding/profile", status_code=303)

    @app.get("/onboarding/{step}", response_class=HTMLResponse)
    def onboarding_page(request: Request, step: str, ctx=Depends(current)):
        realtor, csrf, db = ctx
        if step not in STEP_KEYS:
            raise HTTPException(status_code=404)
        data: dict = {"realtor": realtor, "csrf": csrf, "db": db}
        if step == "profile":
            ch = db.scalar(select(Channel).where(Channel.realtor_id == realtor.id, Channel.kind == "email_from"))
            data.update(email_from=ch.value if ch else "", tones=TONES,
                        disclosures={k: v.format(first=realtor.name.split()[0]) for k, v in DISCLOSURES.items()})
        elif step == "vendors":
            vendors = db.scalars(select(Vendor).where(Vendor.realtor_id == realtor.id, Vendor.removed_at.is_(None))
                                 .order_by(Vendor.trade, Vendor.preferred.desc(), Vendor.name)).all()
            by_trade: dict[str, list] = {}
            for v in vendors:
                by_trade.setdefault(v.trade, []).append(v)
            st = co.settings_for(db, realtor.id)
            needed = {co.ITEMS[k].trade for k in co.default_items(st)} | {
                i.trade for i in co.CATALOG if i.group == "core" and i.trade}
            data.update(by_trade=by_trade, trades=co.TRADES, count=len(vendors),
                        missing=[(t, co.TRADES[t]) for t in co.TRADES if t in needed and t not in by_trade])
        elif step == "prep":
            st = co.settings_for(db, realtor.id)
            data.update(groups=co.GROUPS, trades=co.TRADES, defaults=co.default_items(st),
                        default_notes=st.default_item_notes or {}, tasks=None, days=co.days_to_live(st),
                        core=[i for i in co.CATALOG if i.group == "core"],
                        have={t for (t,) in db.execute(select(Vendor.trade).where(Vendor.realtor_id == realtor.id))})
        elif step == "automations":
            data.update(rules_context(db, realtor))
        elif step == "done":
            st = co.settings_for(db, realtor.id)
            n_vendors = db.scalar(select(func.count()).select_from(Vendor).where(Vendor.realtor_id == realtor.id))
            n_pref = db.scalar(select(func.count()).select_from(Vendor).where(Vendor.realtor_id == realtor.id,
                                                                            Vendor.preferred.is_(True)))
            have = {t for (t,) in db.execute(select(Vendor.trade).where(Vendor.realtor_id == realtor.id))}
            needed = {co.ITEMS[k].trade for k in co.default_items(st)} | {
                i.trade for i in co.CATALOG if i.group == "core" and i.trade}
            data.update(missing=[co.TRADES[t].lower() for t in co.TRADES if t in needed and t not in have])
            data.update(st=st, n_vendors=n_vendors, n_pref=n_pref, rule=co.describe_rule(st),
                        items=[co.ITEMS[k].title for k in sorted(co.default_items(st), key=co.ORDER.get)],
                        days=co.days_to_live(st), trade_caps=st.trade_caps or {}, trades=co.TRADES)
        db.commit()
        return page(request, step, data)

    @app.post("/onboarding/profile")
    async def save_profile(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        if not acct.terms_current(realtor):
            if not form.get("agree_terms"):
                return go("profile", error="Please accept the Terms of Service and Privacy Policy to continue.")
            acct.accept_terms(db, realtor, how="onboarding")
        realtor.name = (form.get("name") or "").strip() or realtor.name
        realtor.phone = e164(form.get("phone"))
        realtor.brokerage = (form.get("brokerage") or "").strip() or None
        realtor.dre_number = (form.get("dre_number") or "").strip() or None
        realtor.markets = [m.strip() for m in (form.get("markets") or "").split(",") if m.strip()]
        realtor.tone = (form.get("tone") or "").strip() or None
        realtor.signature = (form.get("signature") or "").strip() or None
        realtor.ai_disclosure = (form.get("ai_disclosure") or "").strip() or None
        sender = (form.get("email_from") or "").strip().lower()
        ch = db.scalar(select(Channel).where(Channel.realtor_id == realtor.id, Channel.kind == "email_from"))
        if sender:
            taken = db.scalar(select(Channel).where(Channel.kind == "email_from", Channel.value == sender,
                                                    Channel.realtor_id != realtor.id))
            if taken:
                return go("profile", error=f"{sender} is already used by another account.")
            if ch:
                ch.value = sender
            else:
                db.add(Channel(realtor_id=realtor.id, kind="email_from", value=sender))
        elif ch:
            db.delete(ch)
        log_event(db, "onboarding_step", f"realtor:{realtor.id}", realtor.id, None, step="profile")
        db.commit()
        return go("vendors")

    @app.post("/onboarding/vendors")
    async def vendors_action(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        action = form.get("action", "next")
        if action == "add":
            trade = form.get("trade", "")
            name = (form.get("name") or "").strip()
            email = (form.get("email") or "").strip().lower() or None
            phone = e164(form.get("phone"))
            if trade not in co.TRADES or not name:
                return go("vendors", error="Add a name and pick a trade.")
            if not email and not phone:
                return go("vendors", error="Add an email or a mobile number so the agent can reach them.")
            db.add(Vendor(realtor_id=realtor.id, name=name, company=(form.get("company") or "").strip() or None,
                          trade=trade, email=email, phone=phone, preferred=bool(form.get("preferred")),
                          prefers="sms" if form.get("prefers") == "sms" and phone else ("email" if email else "sms")))
            db.commit()
            return go("vendors", done=f"Added {name}.")
        if action == "import":
            text = form.get("paste") or ""
            upload = form.get("file")
            if upload is not None and getattr(upload, "filename", ""):
                raw = await upload.read()
                if len(raw) > 2_000_000:
                    return go("vendors", error="That file is over 2 MB. Export just the vendors you use.")
                text = raw.decode("utf-8-sig", errors="replace")
            result = vendor_import.import_vendors(db, realtor.id, text, prefers_text=bool(form.get("prefers_text")))
            db.commit()
            msg = result.summary()
            if result.skipped:
                msg += " " + " ".join(f"Row {n}: {why}." for n, _, why in result.skipped[:5])
                if len(result.skipped) > 5:
                    msg += f" And {len(result.skipped) - 5} more."
            return go("vendors", done=msg)
        if action.startswith("prefer:"):
            v = db.get(Vendor, action.split(":", 1)[1])
            if v is None or v.realtor_id != realtor.id:
                raise HTTPException(status_code=404)
            v.preferred = not v.preferred
            db.commit()
            return go("vendors")
        if action.startswith("remove:"):
            v = db.get(Vendor, action.split(":", 1)[1])
            if v is None or v.realtor_id != realtor.id:
                raise HTTPException(status_code=404)
            in_use = db.scalar(select(func.count()).select_from(CoordTask).where(CoordTask.vendor_id == v.id))
            if in_use:
                return go("vendors", error=f"{v.company or v.name} is booked on a listing, so they stay on your list.")
            from listgents.app.db import Quote
            if db.scalar(select(func.count()).select_from(Quote).where(Quote.vendor_id == v.id)):
                return go("vendors", error=f"{v.company or v.name} has been asked for a quote, so they stay on your list.")
            db.delete(v)
            db.commit()
            return go("vendors", done="Removed.")
        log_event(db, "onboarding_step", f"realtor:{realtor.id}", realtor.id, None, step="vendors")
        db.commit()
        return go("prep")

    @app.post("/onboarding/prep")
    async def save_prep(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        st = co.settings_for(db, realtor.id)
        st.default_items = sorted({k for k in form.getlist("scope") if k in co.ITEMS}, key=co.ORDER.get)
        st.default_item_notes = {k[5:]: v.strip() for k, v in form.items()
                                 if k.startswith("note_") and k[5:] in co.ITEMS and v.strip()} or None
        days = _int(form.get("days_to_live"))
        st.days_to_live = max(3, min(days, 120)) if days else None
        log_event(db, "onboarding_step", f"realtor:{realtor.id}", realtor.id, None, step="prep",
                  items=st.default_items)
        db.commit()
        return go("automations")

    @app.post("/onboarding/automations")
    async def save_automations(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        save_rules(db, realtor, form)
        db.commit()
        return go("done")

    @app.post("/onboarding/done")
    async def finish(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        first_time = realtor.onboarded_at is None
        realtor.onboarded_at = realtor.onboarded_at or now()
        log_event(db, "onboarding_finished", f"realtor:{realtor.id}", realtor.id, None, first_time=first_time)
        db.commit()
        return RedirectResponse("/listings/new?welcome=1" if form.get("then") == "new" else "/listings",
                                status_code=303)
