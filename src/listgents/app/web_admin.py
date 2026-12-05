"""Founder admin: approve early-access requests, add agents, and send invites.

Only emails in ADMIN_EMAILS (or NOTIFY_EMAIL when that's blank) can see these pages; everyone else
gets a 404, so the page's existence isn't advertised.
"""

from __future__ import annotations

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.params import Depends
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select

from listgents.app import billing as bl
from listgents.app import passwords as pw
from listgents.app.db import CoordListing, PilotRequest, Realtor, log_event, now
from listgents.app.seed import e164


def mount(app: FastAPI, *, current, render, check_csrf, cfg) -> None:
    def admin(ctx=Depends(current)):
        realtor, csrf, db = ctx
        if not cfg.is_admin(realtor.email):
            raise HTTPException(status_code=404)
        return realtor, csrf, db

    def invite(db, agent: Realtor) -> None:
        app.state.send_set_password(db, agent, invite=True)

    @app.get("/admin", response_class=HTMLResponse)
    def admin_page(request: Request, ctx=Depends(admin), msg: str = "", err: str = ""):
        me, csrf, db = ctx
        requests = db.scalars(select(PilotRequest).where(PilotRequest.status.in_(("new", "contacted")))
                              .order_by(PilotRequest.created_at.desc())).all()
        agents = db.scalars(select(Realtor).order_by(Realtor.created_at.desc())).all()
        listings = dict(db.execute(select(CoordListing.realtor_id, func.count()).group_by(CoordListing.realtor_id)).all())
        rows = []
        for a in agents:
            if a.deactivated_at:
                status, when = "Deactivated", a.deactivated_at
            elif a.password_hash:
                status, when = "Active", a.password_set_at
            elif a.invited_at:
                expired = (now() - a.invited_at).total_seconds() > pw.INVITE_TTL
                status, when = ("Invite expired" if expired else "Invited"), a.invited_at
            else:
                status, when = "Not invited", None
            rows.append({"a": a, "status": status, "when": when, "listings": listings.get(a.id, 0),
                         "demo": a.email.lower().endswith("@example.com"), "me": a.id == me.id,
                         "credits": len(bl.open_credits(db, a.id))})
        refunds = []
        for c in bl.refund_requests(db):
            refunds.append({"c": c, "agent": db.get(Realtor, c.realtor_id),
                            "listing": db.get(CoordListing, c.listing_id) if c.listing_id else None})
        return render(request, "admin.html", {"realtor": me, "csrf": csrf, "requests": requests, "rows": rows,
                                              "msg": msg, "err": err, "refunds": refunds})

    @app.post("/admin/requests/{req_id}/approve")
    def approve(request: Request, req_id: str, csrf_token: str = Form(...), ctx=Depends(admin)):
        me, _, db = ctx
        check_csrf(request, csrf_token)
        req = db.get(PilotRequest, req_id)
        if req is None:
            raise HTTPException(status_code=404)
        agent = db.scalar(select(Realtor).where(func.lower(Realtor.email) == req.email.lower()))
        if agent is None:
            agent = Realtor(name=req.name, email=req.email.lower(), brokerage=req.brokerage,
                            phone=e164(req.phone) if req.phone else None)
            db.add(agent)
            db.flush()
        req.status = "pilot"
        log_event(db, "agent_approved", f"realtor:{me.id}", agent.id, None, request=req.id)
        db.commit()
        if not agent.password_hash:
            invite(db, agent)
        return RedirectResponse(f"/admin?msg=Approved+{req.name}+and+sent+the+invite", status_code=303)

    @app.post("/admin/requests/{req_id}/dismiss")
    def dismiss(request: Request, req_id: str, csrf_token: str = Form(...), ctx=Depends(admin)):
        _, _, db = ctx
        check_csrf(request, csrf_token)
        req = db.get(PilotRequest, req_id)
        if req is not None:
            req.status = "not_now"
            db.commit()
        return RedirectResponse("/admin?msg=Request+dismissed", status_code=303)

    @app.post("/admin/agents")
    def add_agent(request: Request, csrf_token: str = Form(...), name: str = Form(...), email: str = Form(...),
                  brokerage: str = Form(""), phone: str = Form(""), send: str = Form(""), ctx=Depends(admin)):
        me, _, db = ctx
        check_csrf(request, csrf_token)
        name, addr = name.strip(), email.strip().lower()
        if not name or "@" not in addr:
            return RedirectResponse("/admin?err=Add+a+name+and+a+valid+email", status_code=303)
        if db.scalar(select(Realtor).where(func.lower(Realtor.email) == addr)):
            return RedirectResponse("/admin?err=That+email+already+has+an+account", status_code=303)
        agent = Realtor(name=name, email=addr, brokerage=brokerage.strip() or None,
                        phone=e164(phone) if phone.strip() else None)
        db.add(agent)
        db.flush()
        for req in db.scalars(select(PilotRequest).where(func.lower(PilotRequest.email) == addr)):
            req.status = "pilot"
        log_event(db, "agent_added", f"realtor:{me.id}", agent.id, None)
        db.commit()
        if send:
            invite(db, agent)
            return RedirectResponse(f"/admin?msg=Added+{name}+and+sent+the+invite", status_code=303)
        return RedirectResponse(f"/admin?msg=Added+{name}", status_code=303)

    @app.post("/admin/agents/{agent_id}/invite")
    def send_invite(request: Request, agent_id: str, csrf_token: str = Form(...), ctx=Depends(admin)):
        _, _, db = ctx
        check_csrf(request, csrf_token)
        agent = db.get(Realtor, agent_id)
        if agent is None:
            raise HTTPException(status_code=404)
        if agent.password_hash:
            app.state.send_set_password(db, agent, invite=False)
            return RedirectResponse(f"/admin?msg=Sent+{agent.name}+a+password+reset+link", status_code=303)
        invite(db, agent)
        return RedirectResponse(f"/admin?msg=Sent+{agent.name}+an+invite", status_code=303)

    @app.post("/admin/agents/{agent_id}/deactivate")
    def deactivate(request: Request, agent_id: str, csrf_token: str = Form(...), ctx=Depends(admin)):
        me, _, db = ctx
        check_csrf(request, csrf_token)
        agent = db.get(Realtor, agent_id)
        if agent is None:
            raise HTTPException(status_code=404)
        if agent.id == me.id:
            return RedirectResponse("/admin?err=You+can%27t+deactivate+your+own+account", status_code=303)
        if not agent.deactivated_at:
            agent.deactivated_at = now()
            agent.session_epoch = (agent.session_epoch or 0) + 1  # signs them out on every device
            log_event(db, "agent_deactivated", f"realtor:{me.id}", agent.id, None)
            db.commit()
        return RedirectResponse(f"/admin?msg=Deactivated+{agent.name}.+They%27re+signed+out+and+nothing+goes+out+"
                                "for+their+listings.", status_code=303)

    @app.post("/admin/agents/{agent_id}/reactivate")
    def reactivate(request: Request, agent_id: str, csrf_token: str = Form(...), ctx=Depends(admin)):
        me, _, db = ctx
        check_csrf(request, csrf_token)
        agent = db.get(Realtor, agent_id)
        if agent is None:
            raise HTTPException(status_code=404)
        if agent.deactivated_at:
            agent.deactivated_at = None
            log_event(db, "agent_reactivated", f"realtor:{me.id}", agent.id, None)
            db.commit()
        return RedirectResponse(f"/admin?msg=Reactivated+{agent.name}.+They+can+sign+in+again.", status_code=303)

    @app.post("/admin/agents/{agent_id}/comp")
    def comp_listing(request: Request, agent_id: str, csrf_token: str = Form(...), ctx=Depends(admin)):
        me, _, db = ctx
        check_csrf(request, csrf_token)
        agent = db.get(Realtor, agent_id)
        if agent is None:
            raise HTTPException(status_code=404)
        bl.comp(db, me, agent)
        db.commit()
        return RedirectResponse(f"/admin?msg=Gave+{agent.name}+a+free+listing", status_code=303)

    @app.post("/admin/refunds/{credit_id}/{op}")
    def refund_decide(request: Request, credit_id: str, op: str, csrf_token: str = Form(...), ctx=Depends(admin)):
        from listgents.app.db import ListingCredit
        from listgents.app.senders import Outgoing

        me, _, db = ctx
        check_csrf(request, csrf_token)
        c = db.get(ListingCredit, credit_id)
        if c is None or op not in ("refund", "decline"):
            raise HTTPException(status_code=404)
        agent = db.get(Realtor, c.realtor_id)
        amount = f"${(c.amount_cents or 0) / 100:,.2f}"
        if op == "decline":
            bl.decline_refund(db, me, c)
            db.commit()
            return RedirectResponse(f"/admin?msg=Declined.+Reply+to+{agent.name}+yourself+to+explain+why.#refunds",
                                    status_code=303)
        try:
            bl.issue_refund(db, app.state.stripe, me, c)
        except bl.BillingError as e:
            db.rollback()
            return RedirectResponse(f"/admin?err=Stripe+said:+{e}".replace(" ", "+") + "#refunds", status_code=303)
        first = agent.name.split()[0] if agent.name else "there"
        app.state.svc.outbox.send(db, agent, Outgoing(
            "email", agent.email,
            f"Hi {first},\n\nYour refund of {amount} is done. It goes back to the card you paid with and usually "
            "shows up in 5 to 10 business days." + (" The coordinator is paused for that listing." if c.listing_id
                                                    else "") + "\n\nThanks for trying Listgents.\n\nListgents",
            subject=f"Your {amount} refund is on its way"), purpose="account")
        db.commit()
        return RedirectResponse(f"/admin?msg=Refunded+{amount}+to+{agent.name}.#refunds", status_code=303)
