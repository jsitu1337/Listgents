"""One-tap pages for the agent's phone, opened from links in texts and emails. No sign-in: the signed
link is the permission, and it covers only the one message, heads-up or queue it points at.

  /m/a/<token>   one drafted message: read, edit, send or don't send
  /m/n/<token>   one urgent heads-up: e.g. cancel a vendor who backed out and ask others
  /m/q/<token>   everything waiting for the agent, each item with its own link
"""

from __future__ import annotations

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from listgents.app import alerts
from listgents.app import coordinator as co
from listgents.app import secrets as sec
from listgents.app import vendor_inbox as vi
from listgents.app.db import (
    Action, CoordListing, CoordTask, Nudge, Quote, Realtor, Vendor, VendorMessage, log_event, now,
)

LABELS = {"quote_request": "Quote request", "booking": "Booking", "decline": "Decline", "reschedule": "Reschedule",
          "seller_update": "Seller update", "cost_summary": "Cost summary", "vendor_reply": "Answer vendor",
          "followup": "Follow-up", "checkin": "Day-before check-in", "cancel": "Cancellation"}


def mount(app: FastAPI, *, render, svc, cfg, database) -> None:

    def session():
        return database.session()

    def gone(request, why: str, status: int = 410):
        return render(request, "mobile_done.html", {"title": "Link expired", "text": why, "ok": False},
                      status_code=status)

    def action_for(db, token: str) -> Action | None:
        aid = sec.short_verify(cfg.app_secret, "m_action", token)
        return db.get(Action, aid) if aid else None

    @app.get("/m/a/{token}", response_class=HTMLResponse)
    def m_action(request: Request, token: str):
        with session() as db:
            a = action_for(db, token)
            if a is None:
                return gone(request, "This link has expired. Open Listgents to see what's waiting.")
            listing = db.get(CoordListing, a.listing_id)
            realtor = db.get(Realtor, a.realtor_id)
            return render(request, "mobile_action.html", {
                "a": a, "l": listing, "label": LABELS.get(a.kind, a.kind), "token": token,
                "queue": alerts.queue_link(cfg, realtor.id), "app_link": f"/listings/{listing.id}"})

    @app.post("/m/a/{token}", response_class=HTMLResponse)
    def m_action_do(request: Request, token: str, op: str = Form(...), body: str = Form(None),
                    subject: str = Form(None)):
        with session() as db:
            a = action_for(db, token)
            if a is None:
                return gone(request, "This link has expired. Open Listgents to see what's waiting.")
            realtor = db.get(Realtor, a.realtor_id)
            try:
                if op == "send":
                    co.approve_action(db, svc, realtor, a, body=body, subject=subject)
                    text = f"Sent to {a.to_name}." if a.status == "sent" else f"Couldn't send to {a.to_name}."
                else:
                    co.dismiss_action(db, realtor, a)
                    text = "Not sent. It's off your list."
            except co.CoordError as e:
                text = str(e)
            log_event(db, "phone_link_used", f"realtor:{realtor.id}", realtor.id, None, listing_id=a.listing_id,
                      action_id=a.id, op=op)
            db.commit()
            return render(request, "mobile_done.html", {"title": "Done", "text": text, "ok": True,
                                                        "queue": alerts.queue_link(cfg, realtor.id)})

    def nudge_for(db, token: str) -> Nudge | None:
        nid = sec.short_verify(cfg.app_secret, "m_nudge", token)
        return db.get(Nudge, nid) if nid else None

    @app.get("/m/n/{token}", response_class=HTMLResponse)
    def m_nudge(request: Request, token: str):
        with session() as db:
            n = nudge_for(db, token)
            if n is None:
                return gone(request, "This link has expired. Open Listgents to see what's waiting.")
            listing = db.get(CoordListing, n.listing_id) if n.listing_id else None
            task = db.get(CoordTask, n.task_id) if n.task_id else None
            q = db.get(Quote, n.quote_id) if n.quote_id else None
            vm = db.get(VendorMessage, n.key.split(":", 1)[1]) if n.kind in ("backed_out", "price_change") else None
            still_booked = bool(task and q and task.vendor_id == q.vendor_id and task.status == "booked")
            others = db.scalars(select(Vendor).where(Vendor.realtor_id == n.realtor_id, Vendor.removed_at.is_(None),
                                                     Vendor.trade == task.trade)).all() if task and task.trade else []
            return render(request, "mobile_nudge.html", {
                "n": n, "l": listing, "t": task, "vm": vm, "token": token, "still_booked": still_booked,
                "n_others": max(len(others) - 1, 0), "new_amount": (vm.reading or {}).get("amount") if vm else None,
                "queue": alerts.queue_link(cfg, n.realtor_id)})

    @app.post("/m/n/{token}", response_class=HTMLResponse)
    def m_nudge_do(request: Request, token: str, op: str = Form(...)):
        with session() as db:
            n = nudge_for(db, token)
            if n is None:
                return gone(request, "This link has expired. Open Listgents to see what's waiting.")
            realtor = db.get(Realtor, n.realtor_id)
            task = db.get(CoordTask, n.task_id) if n.task_id else None
            vm = db.get(VendorMessage, n.key.split(":", 1)[1]) if n.kind in ("backed_out", "price_change") else None
            text = "Done."
            try:
                if op in ("cancel_reask", "cancel_only") and task:
                    acts = co.cancel_booking(db, realtor, task, "vendor_cant", reask=op == "cancel_reask",
                                             today=vi.local_today(cfg), svc=svc)
                    if vm and vm.status == "review":
                        vm.status, vm.outcome, vm.handled_at = "applied", "Booking cancelled from your phone.", now()
                    asked = [a.to_name for a in acts if a.kind == "quote_request"]
                    text = "Booking cancelled." + (f" Asked {', '.join(asked)} for quotes." if asked else "")
                    pending = [a for a in acts if a.status == "pending"]
                    if pending:
                        text += f" {len(pending)} message{'s' if len(pending) != 1 else ''} waiting for your OK."
                elif op == "accept_price" and vm and task:
                    q = db.get(Quote, n.quote_id)
                    amount = (vm.reading or {}).get("amount")
                    if not amount:
                        raise co.CoordError("No new price to accept.")
                    vi.resolve_as_quote(db, svc, realtor, vm, q, int(amount), None, None, vi.local_today(cfg))
                    text = f"Booked price updated to ${int(amount):,}."
                else:
                    text = "Dismissed."
                n.status, n.resolved_at = ("done" if op != "dismiss" else "dismissed"), now()
            except co.CoordError as e:
                text = str(e)
            log_event(db, "phone_link_used", f"realtor:{realtor.id}", realtor.id, None, listing_id=n.listing_id,
                      key=n.key, op=op)
            db.commit()
            return render(request, "mobile_done.html", {"title": "Done", "text": text, "ok": True,
                                                        "queue": alerts.queue_link(cfg, realtor.id)})

    @app.get("/m/q/{token}", response_class=HTMLResponse)
    def m_queue(request: Request, token: str):
        rid = sec.short_verify(cfg.app_secret, "m_queue", token)
        with session() as db:
            realtor = db.get(Realtor, rid) if rid else None
            if realtor is None:
                return gone(request, "This link has expired. Open Listgents to see what's waiting.")
            listings = {l.id: l for l in db.scalars(select(CoordListing).where(CoordListing.realtor_id == rid))}
            acts = db.scalars(select(Action).where(Action.realtor_id == rid, Action.status == "pending")
                              .order_by(Action.created_at)).all()
            heads = db.scalars(select(Nudge).where(Nudge.realtor_id == rid, Nudge.audience == "realtor",
                                                   Nudge.status == "open").order_by(Nudge.created_at)).all()
            items = [{"label": LABELS.get(a.kind, a.kind), "why": a.why, "where": listings[a.listing_id].address,
                      "link": alerts.action_link(cfg, a.id)} for a in acts]
            heads_ctx = [{"n": n, "link": alerts.nudge_link(cfg, n.id) if n.kind in ("backed_out", "price_change")
                          else f"/listings/{n.listing_id}"} for n in heads]
            return render(request, "mobile_queue.html", {"realtor_name": realtor.name.split()[0], "items": items,
                                                         "heads": heads_ctx})
