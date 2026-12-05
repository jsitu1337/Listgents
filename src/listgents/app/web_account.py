"""Account pages: profile and sign-in, notifications, billing, legal and your data.

The older /settings page stays as the Connections tab (lead channels, CRM, reply mode).
"""

from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select

from listgents.app import account as acct
from listgents.app import coordinator as co
from listgents.app import secrets as sec
from listgents.app.db import Realtor, log_event
from listgents.app.proactive import Prefs
from listgents.app.seed import e164
from listgents.app.senders import Outgoing

TABS = [("profile", "Profile", "/account"), ("notifications", "Notifications", "/account/notifications"),
        ("memory", "What Listgents learned", "/account/memory"),
        ("connections", "Connections", "/settings"), ("billing", "Billing", "/account/billing"),
        ("legal", "Legal and your data", "/account/legal")]
EMAIL_CHANGE_TTL = 24 * 3600


def _hours():
    return [(h, f"{(h % 12) or 12}{'am' if h < 12 else 'pm'}") for h in range(24)]


def _int(raw, lo, hi):
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    return v if lo <= v <= hi else None


def mount(app: FastAPI, *, current, render, check_csrf, cfg, svc, database) -> None:

    def page(request, name, tab, realtor, csrf, **ctx):
        return render(request, name, {"realtor": realtor, "csrf": csrf, "tabs": TABS, "tab": tab, **ctx})

    def back(path: str, **params) -> RedirectResponse:
        q = "&".join(f"{k}={quote(str(v))}" for k, v in params.items())
        return RedirectResponse(path + (f"?{q}" if q else ""), status_code=303)

    # --- profile -------------------------------------------------------------------------
    @app.get("/account", response_class=HTMLResponse)
    def profile_page(request: Request, ctx=Depends(current), saved: str = "", error: str = ""):
        realtor, csrf, db = ctx
        zone = realtor.timezone or cfg.timezone
        return page(request, "account_profile.html", "profile", realtor, csrf, saved=saved, error=error,
                    zones=acct.COMMON_ZONES, zone=zone,
                    zone_other=zone not in dict(acct.COMMON_ZONES))

    @app.post("/account")
    async def profile_save(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        name = (form.get("name") or "").strip()
        if not name:
            return back("/account", error="Your name can't be blank.")
        zone = (form.get("timezone_other") or "").strip() if form.get("timezone") == "other" else form.get("timezone")
        if zone and not acct.valid_zone(zone):
            return back("/account", error=f"{zone} isn't a time zone we know. Try one like America/Chicago.")
        realtor.name = name
        realtor.phone = e164(form.get("phone"))
        realtor.brokerage = (form.get("brokerage") or "").strip() or None
        realtor.dre_number = (form.get("dre_number") or "").strip() or None
        realtor.markets = [m.strip() for m in (form.get("markets") or "").split(",") if m.strip()]
        realtor.showing_availability = (form.get("showing_availability") or "").strip() or None
        realtor.tone = (form.get("tone") or "").strip() or None
        realtor.signature = (form.get("signature") or "").strip() or None
        realtor.timezone = None if zone == cfg.timezone else (zone or None)
        log_event(db, "profile_saved", f"realtor:{realtor.id}", realtor.id, None)
        db.commit()
        return back("/account", saved="profile")

    @app.post("/account/email")
    async def email_change(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        new = (form.get("email") or "").strip().lower()
        if "@" not in new or "." not in new.split("@")[-1] or " " in new:
            return back("/account", error="That doesn't look like an email address.")
        if new == realtor.email.lower():
            return back("/account", error="That's already your sign-in email.")
        if db.scalar(select(Realtor).where(func.lower(Realtor.email) == new)):
            return back("/account", error="That email belongs to another account.")
        token = sec.sign(cfg.app_secret, "email_change", {"rid": realtor.id, "email": new,
                                                          "e": realtor.session_epoch or 0}, EMAIL_CHANGE_TTL)
        link = f"{cfg.app_base_url}/account/email/confirm?token={token}"
        svc.outbox.send(db, realtor, Outgoing(
            "email", new, f"Confirm {new} as your sign-in email for Listgents:\n\n{link}\n\n"
            "This link expires in 24 hours. If you didn't ask for this, ignore this email.",
            subject="Confirm your new email"), purpose="email_change")
        svc.outbox.send(db, realtor, Outgoing(
            "email", realtor.email, f"Someone asked to change the sign-in email on your Listgents account to {new}. "
            "Nothing changes until that address confirms.\n\nIf this wasn't you, sign in and choose "
            "'Sign out of all devices' under Account, and reply to this email.",
            subject="Your Listgents sign-in email is changing"), purpose="email_change")
        log_event(db, "email_change_requested", f"realtor:{realtor.id}", realtor.id, None)
        db.commit()
        return back("/account", saved="email_sent", to=new)

    @app.get("/account/email/confirm")
    def email_confirm(token: str):
        data = sec.verify(cfg.app_secret, "email_change", token)
        if not data:
            return back("/login", expired=1)
        with database.session() as db:
            realtor = db.get(Realtor, data["rid"])
            if realtor is None or data.get("e", 0) != (realtor.session_epoch or 0):
                return back("/login", expired=1)
            taken = db.scalar(select(Realtor).where(func.lower(Realtor.email) == data["email"],
                                                    Realtor.id != realtor.id))
            if taken:
                return back("/account", error="That email now belongs to another account.")
            old = realtor.email
            realtor.email = data["email"]
            log_event(db, "email_changed", f"realtor:{realtor.id}", realtor.id, None, old=old, new=realtor.email)
            db.commit()
        return back("/account", saved="email")

    @app.post("/account/signout-all")
    async def signout_all(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        acct.sign_out_everywhere(db, realtor)
        db.commit()
        return back("/login", signed_out=1)

    # --- notifications ---------------------------------------------------------------------
    @app.get("/account/notifications", response_class=HTMLResponse)
    def notifications_page(request: Request, ctx=Depends(current), saved: int = 0):
        realtor, csrf, db = ctx
        st = co.settings_for(db, realtor.id)
        db.commit()
        return page(request, "account_notifications.html", "notifications", realtor, csrf, saved=saved, st=st,
                    prefs=Prefs.of(st), hours=_hours(), channel=acct.alert_channel(realtor),
                    zone=realtor.timezone or cfg.timezone)

    @app.post("/account/notifications")
    async def notifications_save(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        st = co.settings_for(db, realtor.id)
        st.urgent_alerts = bool(form.get("urgent_alerts"))
        if form.get("alert_channel") in ("sms", "email"):
            realtor.alert_channel = form.get("alert_channel")
        if form.get("digest_channel") in ("email", "sms", "off"):
            st.digest_channel = form.get("digest_channel")
        for field in ("digest_hour", "quiet_start", "quiet_end"):
            v = _int(form.get(field), 0, 23)
            if v is not None:
                setattr(st, field, v)
        log_event(db, "notifications_saved", f"realtor:{realtor.id}", realtor.id, None,
                  urgent=st.urgent_alerts, alert_channel=realtor.alert_channel, digest=st.digest_channel)
        db.commit()
        return back("/account/notifications", saved=1)

    # --- plan and billing -----------------------------------------------------------------
    @app.get("/account/billing", response_class=HTMLResponse)
    def billing_page(request: Request, ctx=Depends(current), error: str = "", msg: str = "", card_error: str = "",
                     card_msg: str = ""):
        from listgents.app import billing as bl

        realtor, csrf, db = ctx
        stripe = app.state.stripe
        history = bl.history(db, realtor.id)
        cards, invoices, stripe_error = [], [], ""
        if stripe.enabled and realtor.stripe_customer_id:
            try:
                cards = stripe.cards(realtor.stripe_customer_id)
                invoices = stripe.invoices(realtor.stripe_customer_id)
            except bl.BillingError:
                stripe_error = "Couldn't load your cards from Stripe just now. Refresh in a minute."
        return page(request, "account_billing.html", "billing", realtor, csrf,
                    usage=acct.usage(db, realtor, cfg), allow=bl.allowance(db, cfg, stripe, realtor),
                    price=app.state.listing_price(), on=stripe.enabled, history=history,
                    rows=bl.invoice_rows(history, invoices), cards=cards, stripe_error=stripe_error,
                    card_error=card_error, card_msg=card_msg, stripe_pk=cfg.stripe_publishable_key,
                    error=error, msg=msg, refundable={c.id: bl.refund_deadline(db, c) for c in history
                                                      if bl.can_request_refund(db, c)})

    # --- what Listgents learned ----------------------------------------------------------------
    @app.get("/account/memory", response_class=HTMLResponse)
    def memory_page(request: Request, ctx=Depends(current), done: str = ""):
        from listgents.app import memory as mem
        from listgents.app.db import CoordListing

        realtor, csrf, db = ctx
        groups = mem.lessons_for(db, realtor.id)
        reviewed = db.scalar(select(func.count()).select_from(CoordListing).where(
            CoordListing.realtor_id == realtor.id, CoordListing.reviewed_at.is_not(None))) or 0
        return page(request, "account_memory.html", "memory", realtor, csrf, groups=groups, kinds=mem.KINDS,
                    learned_at=mem.LEARNED_AT, reviewed=reviewed, done=done,
                    total=sum(len(v) for v in groups.values()))

    @app.post("/account/memory/{lesson_id}")
    async def memory_change(request: Request, lesson_id: str, ctx=Depends(current)):
        from listgents.app.db import PlaybookLesson

        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        row = db.get(PlaybookLesson, lesson_id)
        if row is None or row.realtor_id != realtor.id:
            return back("/account/memory")
        what = form.get("do")
        if what == "forget":
            db.delete(row)
            msg = "Forgotten."
        elif what in ("off", "on"):
            row.status = "off" if what == "off" else "active"
            msg = "Turned off. Listgents won't use it." if what == "off" else "Turned back on."
        else:
            return back("/account/memory")
        log_event(db, "lesson_changed", f"realtor:{realtor.id}", realtor.id, None, lesson=f"{row.kind}:{row.key}",
                  change=what)
        db.commit()
        return back("/account/memory", done=msg)

    # --- legal and your data ----------------------------------------------------------------
    @app.get("/account/legal", response_class=HTMLResponse)
    def legal_page(request: Request, ctx=Depends(current), saved: str = "", error: str = ""):
        realtor, csrf, db = ctx
        return page(request, "account_legal.html", "legal", realtor, csrf, saved=saved, error=error,
                    current=acct.terms_current(realtor), version=acct.TERMS_VERSION,
                    deletion=acct.deletion_date(realtor), grace=acct.DELETION_GRACE_DAYS)

    @app.post("/account/legal/accept")
    async def legal_accept(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        if not form.get("agree"):
            return back("/account/legal", error="Check the box to accept.")
        acct.accept_terms(db, realtor, how="account")
        db.commit()
        nxt = form.get("next") or ""
        return back(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/account/legal", saved="terms")

    @app.get("/account/export")
    def export(ctx=Depends(current)):
        realtor, _, db = ctx
        data = acct.export(db, realtor)
        db.commit()
        return Response(json.dumps(data, indent=2, default=str), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="real-account-export.json"'})

    @app.post("/account/delete")
    async def delete_account(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        if (form.get("confirm") or "").strip().upper() != "DELETE":
            return back("/account/legal", error="Type DELETE to confirm.")
        acct.request_deletion(db, realtor)
        svc.outbox.send(db, realtor, Outgoing(
            "email", realtor.email, f"We got your request to delete your Listgents account. Listgents has stopped sending "
            f"messages for you, and your data will be erased in {acct.DELETION_GRACE_DAYS} days.\n\n"
            "Changed your mind? Sign in before then and choose 'Keep my account'.",
            subject="Your Listgents account will be deleted"), purpose="account")
        db.commit()
        return back("/login", deleted=1)

    @app.post("/account/delete/cancel")
    async def cancel_delete(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        form = await request.form()
        check_csrf(request, form.get("csrf_token", ""))
        acct.cancel_deletion(db, realtor)
        db.commit()
        return back("/account/legal", saved="kept")

    # --- public legal pages (Twilio and app stores link here) ------------------------------
    def legal_ctx():
        return {"legal": {"name": cfg.legal_name, "email": cfg.support_email, "state": cfg.governing_state,
                          "version": acct.TERMS_VERSION},
                "site": (cfg.app_base_url or "https://listgents.com").rstrip("/")}

    @app.get("/terms", response_class=HTMLResponse)
    def terms(request: Request):
        return render(request, "terms.html", legal_ctx())

    @app.get("/privacy", response_class=HTMLResponse)
    def privacy(request: Request):
        return render(request, "privacy.html", legal_ctx())
