"""Pay per listing: the paywall page, Stripe Checkout, the return from Stripe, and Stripe's webhook."""

from __future__ import annotations

import json
import logging

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.params import Depends
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from listgents.app import account as acct
from listgents.app import billing as bl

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

    @app.get("/billing/new-listing", response_class=HTMLResponse)
    def paywall(request: Request, ctx=Depends(current), error: str = "", canceled: int = 0):
        realtor, csrf, db = ctx
        a = bl.allowance(db, cfg, stripe, realtor)
        if a.can_create:
            return RedirectResponse("/listings/new", status_code=303)
        return render(request, "billing_paywall.html", {
            "realtor": realtor, "csrf": csrf, "price": price_or_none(), "a": a, "error": error,
            "canceled": canceled, "terms_ok": acct.terms_current(realtor)})

    @app.post("/billing/checkout")
    def checkout(request: Request, csrf_token: str = Form(...), ctx=Depends(current)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        if not stripe.enabled:
            return RedirectResponse("/listings/new", status_code=303)
        if not acct.terms_current(realtor):
            return RedirectResponse("/account/legal?error=Accept+the+current+terms+before+paying.", status_code=303)
        base = cfg.app_base_url
        try:
            url = stripe.checkout(realtor, f"{base}/billing/done?session_id={{CHECKOUT_SESSION_ID}}",
                                  f"{base}/billing/new-listing?canceled=1")
        except bl.BillingError as e:
            return RedirectResponse(f"/billing/new-listing?error={_q(str(e))}", status_code=303)
        return RedirectResponse(url, status_code=303)

    @app.get("/billing/done", response_class=HTMLResponse)
    def done(request: Request, session_id: str = "", ctx=Depends(current)):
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
            return RedirectResponse("/listings/new?paid=1", status_code=303)
        return render(request, "billing_paywall.html", {
            "realtor": realtor, "csrf": csrf, "price": price_or_none(), "a": bl.allowance(db, cfg, stripe, realtor),
            "pending": True, "error": "", "canceled": 0, "terms_ok": True})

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
