"""Pay per listing: the paywall page, Stripe Checkout, the return from Stripe, and Stripe's webhook."""

from __future__ import annotations

import json
import logging
import re

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.params import Depends
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from listgents.app import account as acct
from listgents.app import billing as bl
from listgents.app.db import log_event

log = logging.getLogger("listgents.billing")


def mount(app: FastAPI, *, current, render, check_csrf, cfg, get_db, stripe: bl.Stripe | None = None) -> None:
    stripe = stripe or bl.Stripe(cfg)
    app.state.stripe = stripe

    def price_or_none() -> bl.Price | None:
        try:
            return stripe.price() if stripe.enabled else None
        except bl.BillingError as e:
            log.warning("Stripe price unavailable: %s", e)
            return None

    app.state.listing_price = price_or_none

    def draft_of(db, realtor, draft: str):
        """The agent's own draft listing waiting on this payment, if any."""
        from listgents.app.db import CoordListing

        if not re.fullmatch(r"[0-9a-f]{32}", draft or ""):
            return None
        d = db.get(CoordListing, draft)
        return d if d is not None and d.realtor_id == realtor.id and d.stage == "draft" else None

    def form_url(d) -> str:
        return f"/listings/new?draft={d.id}" if d else "/listings/new"

    @app.get("/billing/new-listing", response_class=HTMLResponse)
    def paywall(request: Request, ctx=Depends(current), error: str = "", canceled: int = 0, draft: str = ""):
        realtor, csrf, db = ctx
        d = draft_of(db, realtor, draft)
        a = bl.allowance(db, cfg, stripe, realtor)
        if a.can_create:
            return RedirectResponse(form_url(d), status_code=303)
        return render(request, "billing_paywall.html", {
            "realtor": realtor, "csrf": csrf, "price": price_or_none(), "a": a, "error": error,
            "canceled": canceled, "terms_ok": acct.terms_current(realtor), "draft": d})

    @app.post("/billing/checkout")
    def checkout(request: Request, csrf_token: str = Form(...), draft: str = Form(""), ctx=Depends(current)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        d = draft_of(db, realtor, draft)
        if not stripe.enabled:
            return RedirectResponse(form_url(d), status_code=303)
        if not acct.terms_current(realtor):
            return RedirectResponse("/account/legal?error=Accept+the+current+terms+before+paying.", status_code=303)
        base = cfg.app_base_url
        dq = f"&draft={d.id}" if d else ""
        try:
            url = stripe.checkout(realtor, f"{base}/billing/done?session_id={{CHECKOUT_SESSION_ID}}{dq}",
                                  f"{base}/billing/new-listing?canceled=1{dq}")
        except bl.BillingError as e:
            return RedirectResponse(f"/billing/new-listing?error={_q(str(e))}{dq}", status_code=303)
        return RedirectResponse(url, status_code=303)

    @app.get("/billing/done", response_class=HTMLResponse)
    def done(request: Request, session_id: str = "", draft: str = "", ctx=Depends(current)):
        realtor, csrf, db = ctx
        if not session_id.startswith("cs_"):
            return RedirectResponse("/account/billing", status_code=303)
        try:
            s = stripe.session(session_id)
        except bl.BillingError as e:
            return RedirectResponse(f"/account/billing?error={_q(str(e))}", status_code=303)
        rid = s.get("client_reference_id") or (s.get("metadata") or {}).get("realtor_id")
        if rid != realtor.id:
            raise HTTPException(status_code=404)
        c = bl.record_session(db, s, f"realtor:{realtor.id}")
        db.commit()
        if c is not None and c.status == "paid":
            d = draft_of(db, realtor, draft)
            return RedirectResponse(form_url(d) + ("&" if d else "?") + "paid=1", status_code=303)
        return render(request, "billing_paywall.html", {
            "realtor": realtor, "csrf": csrf, "price": price_or_none(), "a": bl.allowance(db, cfg, stripe, realtor),
            "pending": True, "error": "", "canceled": 0, "terms_ok": True})

    # --- cards on file ----------------------------------------------------------------------------
    def to_billing(msg: str = "", error: str = "") -> RedirectResponse:
        """Back to the cards section, with the message shown there (not at the top, out of view)."""
        q = f"?card_msg={_q(msg)}" if msg else (f"?card_error={_q(error)}" if error else "")
        if error:
            log.warning("card change failed: %s", error)
        return RedirectResponse(f"/account/billing{q}#cards", status_code=303)

    @app.post("/account/billing/cards/add")
    def card_add(request: Request, csrf_token: str = Form(...), ctx=Depends(current)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        if not stripe.enabled:
            return to_billing(error="Billing isn't set up yet.")
        base = cfg.app_base_url
        try:
            url = stripe.add_card_checkout(realtor, f"{base}/account/billing/cards/done?session_id={{CHECKOUT_SESSION_ID}}",
                                           f"{base}/account/billing#cards")
        except bl.BillingError as e:
            db.commit()
            return to_billing(error=str(e))
        log_event(db, "card_add_started", f"realtor:{realtor.id}", realtor.id, None)
        db.commit()  # keeps a newly created Stripe customer id
        return RedirectResponse(url, status_code=303)

    @app.post("/account/billing/cards/setup")
    def card_setup(request: Request, csrf_token: str = Form(...), ctx=Depends(current)):
        """Start the card form in the pop-up. JSON: the client secret Stripe's card fields need."""
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        if not (stripe.enabled and cfg.stripe_publishable_key):
            return JSONResponse({"ok": False, "message": "Billing isn't set up yet."}, status_code=400)
        try:
            s = stripe.card_setup(realtor)
        except bl.BillingError as e:
            db.commit()
            log.warning("card setup failed: %s", e)
            return JSONResponse({"ok": False, "message": str(e)}, status_code=502)
        log_event(db, "card_add_started", f"realtor:{realtor.id}", realtor.id, None, via="form")
        db.commit()  # keeps a newly created Stripe customer id
        return JSONResponse({"ok": True, "client_secret": s["client_secret"],
                             "return_url": f"{cfg.app_base_url}/account/billing/cards/return"})

    def finish_setup(db, realtor, setup_intent: str, make_default: bool) -> tuple[bool, str]:
        if not re.fullmatch(r"seti_\w{1,64}", setup_intent or "") or not realtor.stripe_customer_id:
            return False, "Stripe didn't confirm the card. Try adding it again."
        try:
            pm = stripe.finish_card_setup(realtor, setup_intent, make_default)
        except bl.BillingError as e:
            return False, str(e)
        if pm is None:
            return False, "Stripe didn't confirm the card. Try adding it again."
        log_event(db, "card_added", f"realtor:{realtor.id}", realtor.id, None, via="form", default=make_default)
        db.commit()
        return True, "Card added." + (" It's your default now." if make_default else "")

    @app.post("/account/billing/cards/setup/done")
    def card_setup_done(request: Request, csrf_token: str = Form(...), setup_intent: str = Form(...),
                        make_default: str = Form(""), ctx=Depends(current)):
        """The card form confirmed with Stripe: save it (and make it the default if asked). JSON."""
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        ok, msg = finish_setup(db, realtor, setup_intent, bool(make_default))
        if not ok:
            return JSONResponse({"ok": False, "message": msg}, status_code=400)
        return JSONResponse({"ok": True, "go": "/account/billing?card_msg=" + _q(msg) + "#cards"})

    @app.get("/account/billing/cards/return")
    def card_setup_return(request: Request, setup_intent: str = "", make_default: str = "", ctx=Depends(current)):
        """Back from a wallet or bank that sent the agent to its own page to approve the card."""
        realtor, _, db = ctx
        ok, msg = finish_setup(db, realtor, setup_intent, make_default == "1")
        return to_billing(msg=msg) if ok else to_billing(error=msg)

    @app.get("/account/billing/cards/done")
    def card_done(request: Request, session_id: str = "", ctx=Depends(current)):
        realtor, _, db = ctx
        if not session_id.startswith("cs_") or not realtor.stripe_customer_id:
            return to_billing()
        try:
            pm = stripe.finish_add_card(realtor, session_id)
        except bl.BillingError as e:
            return to_billing(error=str(e))
        if pm is None:
            return to_billing(error="Stripe didn't confirm the card. Try adding it again.")
        log_event(db, "card_added", f"realtor:{realtor.id}", realtor.id, None)
        db.commit()
        return to_billing(msg="Card saved and set as your default.")

    @app.post("/account/billing/cards/{pm}/{what}")
    def card_change(request: Request, pm: str, what: str, csrf_token: str = Form(...), ctx=Depends(current)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        if what not in ("default", "remove") or not re.fullmatch(r"(pm|card)_\w{1,64}", pm):
            raise HTTPException(status_code=404)
        if not realtor.stripe_customer_id:
            return to_billing()
        try:
            if what == "default":
                stripe.make_default(realtor.stripe_customer_id, pm)
            else:
                stripe.remove_card(realtor.stripe_customer_id, pm)
        except bl.BillingError as e:
            return to_billing(error=str(e))
        log_event(db, f"card_{what}", f"realtor:{realtor.id}", realtor.id, None)
        db.commit()
        return to_billing(msg="Default card updated." if what == "default" else "Card removed.")

    @app.post("/account/billing/{credit_id}/refund")
    def refund_request(request: Request, credit_id: str, csrf_token: str = Form(...), reason: str = Form(""),
                       ctx=Depends(current)):
        from listgents.app.db import CoordListing, ListingCredit
        from listgents.app.senders import Outgoing

        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        c = db.get(ListingCredit, credit_id)
        if c is None or c.realtor_id != realtor.id:
            raise HTTPException(status_code=404)
        try:
            bl.request_refund(db, realtor, c, reason)
        except bl.BillingError as e:
            return RedirectResponse(f"/account/billing?error={_q(str(e))}", status_code=303)
        listing = db.get(CoordListing, c.listing_id) if c.listing_id else None
        amount = f"${(c.amount_cents or 0) / 100:,.2f}"
        what = f"the listing at {listing.address}" if listing else "an unused listing credit"
        svc = app.state.svc
        svc.outbox.send_system(cfg.notify_email, f"Refund request: {realtor.name}, {amount}",
                               f"{realtor.name} ({realtor.email}) asked for a refund of {amount} for {what}.\n\n"
                               f"Reason: {c.refund_reason or '(none given)'}\n\n"
                               f"Refund or decline it here: {cfg.app_base_url}/admin#refunds")
        first = realtor.name.split()[0] if realtor.name else "there"
        svc.outbox.send(db, realtor, Outgoing(
            "email", realtor.email,
            f"Hi {first},\n\nWe got your refund request for {what} ({amount}). We'll review it within one "
            "business day and email you when it's done. Refunds go back to the card you paid with and usually "
            "show up in 5 to 10 business days.\n\nListgents", subject="We got your refund request"),
            purpose="account")
        db.commit()
        return RedirectResponse("/account/billing?msg=Refund+requested.+We%27ll+email+you+within+one+business+day.",
                                status_code=303)

    @app.post("/webhooks/stripe")
    async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
        body = await request.body()
        if not bl.verify_webhook(cfg.stripe_webhook_secret, request.headers.get("stripe-signature"), body):
            raise HTTPException(status_code=400, detail="Bad signature.")
        try:
            event = json.loads(body)
        except Exception:
            raise HTTPException(status_code=400, detail="Expected JSON.")
        kind, obj = event.get("type"), (event.get("data") or {}).get("object") or {}
        if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            bl.record_session(db, obj, "stripe")
        elif kind == "charge.refunded":
            bl.record_refund(db, obj)
        db.commit()
        return JSONResponse({"ok": True})


def _q(s: str) -> str:
    from urllib.parse import quote

    return quote(s)
