"""The web service: webhooks, realtor login, the approval app, settings, briefing and dev tools."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets as pysecrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import func, select

from listgents.agent import PRESETS, RealtorAgent
from listgents.app import account as acct
from listgents.app import passwords as pw
from listgents.app import resend_email
from listgents.app.llm_guard import attach_alerts
from listgents.app import secrets as sec
from listgents.app.config import AppConfig
from listgents.app.crm import connector_for
from listgents.app.db import (
    Action, Channel, CrmConnection, Database, Nudge, VendorMessage, Event, InquiryRow, Job, MessageOut, RawMessage, Realtor, log_event, now,
)
from listgents.app.ingest import ingest_postmark, ingest_twilio
from listgents.app.seed import e164, seed_demo
from listgents.app.senders import Outgoing
from listgents.app.service import ActionError, Services, approve, llm_settings, reject
from listgents.app.migrate import prepare as prepare_db
from listgents.app.web_account import TABS as ACCOUNT_TABS
from listgents.app.web_account import mount as mount_account
from listgents.app.web_landing import mount as mount_landing
from listgents.app.web_admin import mount as mount_admin
from listgents.app.web_billing import mount as mount_billing
from listgents.app.web_listings import mount as mount_listings
from listgents.app.web_mobile import mount as mount_mobile
from listgents.app.web_onboarding import mount as mount_onboarding
from listgents.app.worker import run_once, start_thread
from listgents.dates import fmt

log = logging.getLogger("listgents.web")
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
SESSION_COOKIE = "listgents_session"
SESSION_TTL = 30 * 24 * 3600
LOGIN_TTL = 15 * 60
STATUSES = ["pending", "sent", "ignored", "rejected", "error", "all"]
SAMPLES_PATH = Path(__file__).resolve().parents[3] / "data" / "sample_inquiries.json"


# --- template helpers -------------------------------------------------------

def _nl2br(text: str | None) -> Markup:
    return Markup("<br>".join(escape(text or "").split("\n")))


def _ago(dt: datetime | None) -> str:
    if not dt:
        return ""
    secs = (now() - dt).total_seconds()
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 86400:
        return f"{int(secs // 3600)} h ago"
    return fmt(dt, "%b %-d")


TEMPLATES.env.filters["nl2br"] = _nl2br
TEMPLATES.env.filters["fmt"] = fmt
TEMPLATES.env.filters["phone"] = lambda p: (f"({p[2:5]}) {p[5:8]}-{p[8:]}" if p and len(p) == 12 and p.startswith("+1")
                                            else (p or ""))
TEMPLATES.env.filters["ago"] = _ago
SOURCE_LABELS = {"zillow": "Zillow", "realtor_com": "Realtor.com", "sms": "Text", "email": "Email", "website": "Website"}
TEMPLATES.env.filters["source"] = lambda s: SOURCE_LABELS.get(s, (s or "").replace("_", " "))
TEMPLATES.env.filters["label"] = lambda s: (s or "").replace("_", " ")


# --- app --------------------------------------------------------------------

def create_app(cfg: AppConfig | None = None, services: Services | None = None, start_worker: bool | None = None) -> FastAPI:
    cfg = cfg or AppConfig.from_env()
    database = Database(cfg.database_url)
    prepare_db(database, cfg.database_url, cfg.auto_migrate)
    if cfg.dev_mode:
        with database.session() as db:
            if db.scalar(select(func.count()).select_from(Realtor)) == 0:
                seed_demo(db)
    svc = services or Services.from_config(cfg)
    from listgents.app import costs as _costs

    _costs.attach(svc, cfg)  # emails COST_ALERT_EMAIL when a listing passes its API cap
    attach_alerts(svc, database, cfg)  # email NOTIFY_EMAIL if the Claude API runs out of credit
    try:
        tz = ZoneInfo(cfg.timezone)
    except Exception:
        tz = ZoneInfo("UTC")
    def _local(dt, pattern="%b %-d, %-I:%M %p"):  # rendered with fmt(), safe on Windows
        return fmt(dt.replace(tzinfo=dt_timezone.utc).astimezone(tz), pattern) if dt else ""

    TEMPLATES.env.filters["local"] = _local
    for w in cfg.warnings:
        log.warning(w)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = None
        if start_worker if start_worker is not None else cfg.run_worker_in_process:
            _, stop = start_thread(database, svc)
        yield
        if stop:
            stop.set()

    app = FastAPI(title="Listgents", lifespan=lifespan, docs_url="/api/docs" if cfg.dev_mode else None, redoc_url=None)
    app.state.cfg, app.state.db, app.state.svc = cfg, database, svc

    def get_db():
        with database.session() as db:
            yield db

    def render(request: Request, name: str, ctx: dict, status_code: int = 200):
        # Agents only see a warning when it's true for them: in production, only if email can't go out.
        # Optional connections (texting, Follow Up Boss) being off isn't "test mode".
        not_live = [i for i in cfg.integration_status() if not i["live"]]
        base = {"cfg": cfg, "dummy": not_live if cfg.dev_mode else [],
                "email_off": not cfg.dev_mode and not cfg.email_send_live,
                "realtor": ctx.get("realtor"), "csrf": ctx.get("csrf", ""), "needs_count": 0, "leads_count": 0}
        if ctx.get("realtor"):
            r = ctx["realtor"]
            on_legal = request.url.path.startswith(("/account/legal", "/terms", "/privacy"))
            base["terms_due"] = bool(r.onboarded_at) and not acct.terms_current(r) and not on_legal
            base["deleting"] = acct.deletion_date(r)
            with database.session() as s:
                rid = ctx["realtor"].id
                base["needs_count"] = (s.scalar(select(func.count()).select_from(Action).where(
                    Action.realtor_id == rid, Action.status == "pending")) or 0) + (s.scalar(
                    select(func.count()).select_from(VendorMessage).where(
                        VendorMessage.realtor_id == rid, VendorMessage.status == "review")) or 0) + (s.scalar(
                    select(func.count()).select_from(Nudge).where(
                        Nudge.realtor_id == rid, Nudge.audience == "realtor", Nudge.status == "open")) or 0)
                if cfg.leads_enabled:
                    base["leads_count"] = s.scalar(select(func.count()).select_from(InquiryRow).where(
                        InquiryRow.realtor_id == rid, InquiryRow.status == "pending")) or 0
        return TEMPLATES.TemplateResponse(request, name, {**base, **ctx}, status_code=status_code)

    # --- sessions ------------------------------------------------------------
    def csrf_for(token: str) -> str:
        return hmac.new(cfg.app_secret.encode(), ("csrf:" + token).encode(), hashlib.sha256).hexdigest()[:32]

    def current(request: Request, db=Depends(get_db)):
        token = request.cookies.get(SESSION_COOKIE, "")
        data = sec.verify(cfg.app_secret, "session", token) if token else None
        realtor = db.get(Realtor, data["rid"]) if data else None
        if realtor is not None and data.get("e", 0) != (realtor.session_epoch or 0):
            realtor = None  # signed out everywhere since this cookie was made
        if realtor is not None and realtor.deactivated_at:
            realtor = None
        if realtor is None:
            nxt = quote(str(request.url.path))
            raise HTTPException(status_code=303, headers={"Location": f"/login?next={nxt}"})
        return realtor, csrf_for(token), db

    def check_csrf(request: Request, sent: str) -> None:
        token = request.cookies.get(SESSION_COOKIE, "")
        if not token or not hmac.compare_digest(sent or "", csrf_for(token)):
            raise HTTPException(status_code=403, detail="Form expired. Go back and try again.")

    def start_session(realtor: Realtor, nxt: str = "/listings") -> RedirectResponse:
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/listings"
        resp = RedirectResponse(nxt, status_code=303)
        token = sec.sign(cfg.app_secret, "session", {"rid": realtor.id, "e": realtor.session_epoch or 0,
                                                     "n": pysecrets.token_hex(4)}, SESSION_TTL)
        resp.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="lax",
                        secure=cfg.app_base_url.startswith("https://"))
        return resp

    def require_dev():
        if not cfg.dev_mode:
            raise HTTPException(status_code=404)

    # --- health ----------------------------------------------------------------
    @app.get("/healthz")
    def healthz(db=Depends(get_db)):
        queued = db.scalar(select(func.count()).select_from(Job).where(Job.status == "queued"))
        return {"ok": True, "dev_mode": cfg.dev_mode, "queued_jobs": queued,
                "integrations": {i["name"]: ("live" if i["live"] else "dummy") for i in cfg.integration_status()}}

    def notify_unmatched(db, result) -> None:
        """With leads off, someone who isn't a vendor wrote to the agent's Listgents number or address:
        pass it on by email so nothing is lost. Vendor replies never come through here."""
        if result.status != "unmatched" or not result.realtor_id:
            return
        realtor = db.get(Realtor, result.realtor_id)
        if realtor is None or not realtor.email:
            return
        who = pretty_phone(result.sender) if (result.sender or "").startswith("+") else (result.sender or "someone")
        where = "text to your Listgents number" if (result.sender or "").startswith("+") else "email to Listgents"
        body = (f"New {where} from {who}. They aren't one of your vendors, so Listgents didn't act on it.\n\n"
                + (f"Subject: {result.subject}\n" if result.subject else "")
                + f"\"{(result.text or '').strip()[:1500]}\"\n\n"
                "If they should be a vendor, add them on the Vendors page and their next message will be read as a reply.\n"
                f"{cfg.app_base_url}/vendors")
        svc.outbox.send(db, realtor, Outgoing("email", realtor.email, body, f"New message from {who}"),
                        purpose="unmatched_alert")
        db.commit()

    @app.middleware("http")
    async def leads_off(request: Request, call_next):
        # The lead-response pages are parked for the listing-coordinator pilot.
        if not cfg.leads_enabled and request.url.path.startswith(("/inbox", "/i/", "/briefing")):
            return RedirectResponse("/listings", status_code=303)
        return await call_next(request)

    # --- webhooks ------------------------------------------------------------
    @app.post("/webhooks/postmark/inbound")
    async def postmark_inbound(request: Request, db=Depends(get_db)):
        if cfg.postmark_webhook_auth:
            expected = "Basic " + base64.b64encode(
                f"{cfg.postmark_inbound_user}:{cfg.postmark_inbound_password}".encode()).decode()
            if not hmac.compare_digest(request.headers.get("authorization", ""), expected):
                raise HTTPException(status_code=401)
        elif not cfg.dev_mode:
            raise HTTPException(status_code=401, detail="Inbound webhook auth is not configured.")
        try:
            payload = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Expected JSON.")
        result = ingest_postmark(db, payload, create_leads=cfg.leads_enabled)
        notify_unmatched(db, result)
        # Always 200 for handled cases so Postmark doesn't retry a duplicate or an unknown address.
        return {"ok": True, "status": result.status, "inquiry_id": result.inquiry_id}

    @app.post("/webhooks/resend")
    async def resend_inbound(request: Request, db=Depends(get_db)):
        body = await request.body()
        if cfg.resend_webhook_secret:
            if not resend_email.verify_webhook(cfg.resend_webhook_secret, request.headers, body):
                raise HTTPException(status_code=401)
        elif not cfg.dev_mode:
            raise HTTPException(status_code=401, detail="Resend webhook secret is not configured.")
        try:
            event = json.loads(body)
        except Exception:
            raise HTTPException(status_code=400, detail="Expected JSON.")
        if event.get("type") != "email.received":
            return {"ok": True, "status": "ignored"}  # delivery events etc.: nothing to do yet
        data = event.get("data") or {}
        client = svc.outbox.resend
        if client is not None and data.get("email_id"):
            try:
                email = client.get_received(data["email_id"])
            except Exception as e:
                # A non-2xx makes Resend retry later, which is what we want if the fetch failed.
                log_event(db, "resend_fetch_failed", "webhook", None, None, email_id=data.get("email_id"),
                          error=str(e)[:200])
                db.commit()
                raise HTTPException(status_code=502, detail="Could not fetch the email from Resend.")
        else:  # dev mode without a key: use what the event carries
            email = {**data, "id": data.get("email_id")}
        result = ingest_postmark(db, resend_email.to_inbound_payload(email, cfg.inbound_address), provider="resend",
                                 create_leads=cfg.leads_enabled)
        notify_unmatched(db, result)
        return {"ok": True, "status": result.status, "inquiry_id": result.inquiry_id}

    @app.post("/webhooks/twilio/sms")
    async def twilio_sms(request: Request, db=Depends(get_db)):
        form = {k: v for k, v in (await request.form()).items()}
        if cfg.twilio_webhook_auth:
            url = cfg.app_base_url + request.url.path + (f"?{request.url.query}" if request.url.query else "")
            if not twilio_signature_ok(cfg.twilio_auth_token, url, form, request.headers.get("x-twilio-signature", "")):
                raise HTTPException(status_code=403)
        elif not cfg.dev_mode:
            raise HTTPException(status_code=403, detail="Twilio signature checking is not configured.")
        result = ingest_twilio(db, form, create_leads=cfg.leads_enabled)
        notify_unmatched(db, result)
        reply = ""
        if result.status == "help":
            realtor = db.get(Realtor, result.realtor_id)
            reply = f"<Message>{escape(realtor.name)}'s line. Reply STOP to opt out.</Message>"
        return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{reply}</Response>',
                        media_type="application/xml")

    # --- login -----------------------------------------------------------------
    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/listings", db=Depends(get_db)):
        demo = db.scalars(select(Realtor).order_by(Realtor.created_at)).all() if cfg.dev_mode else []
        return render(request, "login.html", {"next": next, "demo": demo, "error": None, "email": ""})

    def send_set_password(db, realtor: Realtor, *, invite: bool) -> None:
        """Email an invite (new agent) or a reset link (existing agent) to set a password."""
        token = pw.set_password_token(cfg.app_secret, realtor, pw.INVITE_TTL if invite else pw.RESET_TTL)
        link = f"{cfg.app_base_url}/set-password?token={token}"
        first = realtor.name.split()[0] if realtor.name else "there"
        if invite:
            subject = "You're invited to Listgents"
            body = (f"Hi {first},\n\nYou're approved for the Listgents pilot. Listgents is your AI listing "
                    "coordinator: it gets quotes from your vendors, books the ones that keep your go-live date, "
                    "and follows up so you don't have to.\n\n"
                    f"Create your password to get started:\n{link}\n\n"
                    "This link works once and expires in 7 days. After that, sign in any time at "
                    f"{cfg.app_base_url}/login\n\nQuestions? Just reply to this email.\n\nJason Situ\nFounder, Listgents")
            realtor.invited_at = now()
        else:
            subject = "Reset your Listgents password"
            body = (f"Hi {first},\n\nUse this link to set a new Listgents password:\n{link}\n\n"
                    "It works once and expires in 1 hour. If you didn't ask for this, you can ignore this email; "
                    "your password won't change.")
            pw.record_reset(db, realtor)
        svc.outbox.send(db, realtor, Outgoing("email", realtor.email, body, subject=subject),
                        purpose="invite" if invite else "password_reset")
        db.commit()

    app.state.send_set_password = send_set_password

    @app.post("/login")
    def login_submit(request: Request, email: str = Form(...), password: str = Form(""),
                     next: str = Form("/listings"), db=Depends(get_db)):
        addr = email.strip().lower()
        if pw.locked(db, addr):
            return render(request, "login.html", {"next": next, "email": email, "demo": [], "error":
                          "Too many tries. Wait 15 minutes, or reset your password below."}, status_code=429)
        realtor = db.scalar(select(Realtor).where(func.lower(Realtor.email) == addr))
        if realtor is None or not pw.check_password(password, realtor.password_hash):
            pw.record_failure(db, addr)
            db.commit()
            return render(request, "login.html", {"next": next, "email": email, "demo": [], "error":
                          "That email and password don't match an approved Listgents account."}, status_code=401)
        if realtor.deactivated_at:
            return render(request, "login.html", {"next": next, "email": email, "demo": [], "error":
                          f"This account is turned off. Questions? Email {cfg.support_email}."}, status_code=403)
        log_event(db, "login_ok", f"realtor:{realtor.id}", realtor.id, None)
        db.commit()
        return start_session(realtor, next)

    @app.get("/auth")
    def auth_retired():
        # Emailed sign-in links were replaced by passwords; old links land on the sign-in page.
        return RedirectResponse("/login?expired=1", status_code=303)

    @app.get("/forgot", response_class=HTMLResponse)
    def forgot_page(request: Request, email: str = ""):
        return render(request, "forgot.html", {"email": email, "sent": False})

    @app.post("/forgot", response_class=HTMLResponse)
    def forgot_submit(request: Request, email: str = Form(...), db=Depends(get_db)):
        addr = email.strip().lower()
        realtor = db.scalar(select(Realtor).where(func.lower(Realtor.email) == addr))
        if realtor is not None and not realtor.deactivated_at and pw.may_send_reset(db, addr):
            send_set_password(db, realtor, invite=False)
        # Same answer either way, so this page can't be used to find out who has an account.
        return render(request, "forgot.html", {"email": email, "sent": True})

    @app.get("/set-password", response_class=HTMLResponse)
    def set_password_page(request: Request, token: str = "", db=Depends(get_db)):
        realtor = pw.realtor_for_token(db, cfg.app_secret, token)
        if realtor is not None and realtor.deactivated_at:
            realtor = None
        return render(request, "set_password.html", {"token": token, "who": realtor, "error": None,
                                                      "min": pw.MIN_LENGTH},
                      status_code=200 if realtor else 410)

    @app.post("/set-password", response_class=HTMLResponse)
    def set_password_submit(request: Request, token: str = Form(...), password: str = Form(...),
                            confirm: str = Form(...), db=Depends(get_db)):
        realtor = pw.realtor_for_token(db, cfg.app_secret, token)
        if realtor is not None and realtor.deactivated_at:
            realtor = None
        if realtor is None:
            return render(request, "set_password.html", {"token": token, "who": None, "error": None,
                                                         "min": pw.MIN_LENGTH}, status_code=410)
        problem = pw.problem_with(password, confirm, realtor.email)
        if problem:
            return render(request, "set_password.html", {"token": token, "who": realtor, "error": problem,
                                                         "min": pw.MIN_LENGTH}, status_code=400)
        pw.set_password(db, realtor, password)
        db.commit()
        return start_session(realtor, "/listings")

    @app.get("/account/password")
    def change_password(request: Request, ctx=Depends(current)):
        realtor, _, db = ctx
        token = pw.set_password_token(cfg.app_secret, realtor, pw.RESET_TTL)
        return RedirectResponse(f"/set-password?token={token}", status_code=303)

    @app.post("/login/dev")
    def login_dev(realtor_id: str = Form(...), db=Depends(get_db), _=Depends(require_dev)):
        realtor = db.get(Realtor, realtor_id)
        if not realtor:
            raise HTTPException(status_code=404)
        return start_session(realtor)

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    # --- approval app ----------------------------------------------------------
    @app.get("/inbox", response_class=HTMLResponse)
    def inbox(request: Request, status: str = "pending", ctx=Depends(current)):
        realtor, csrf, db = ctx
        status = status if status in STATUSES else "pending"
        stmt = select(InquiryRow).where(InquiryRow.realtor_id == realtor.id)
        if status != "all":
            stmt = stmt.where(InquiryRow.status == status)
        if status == "pending":
            stmt = stmt.order_by(InquiryRow.urgency_rank, InquiryRow.received_at)
        else:
            stmt = stmt.order_by(InquiryRow.received_at.desc())
        items = db.scalars(stmt.limit(200)).all()
        counts = dict(db.execute(select(InquiryRow.status, func.count()).where(InquiryRow.realtor_id == realtor.id)
                                 .group_by(InquiryRow.status)).all())
        processing = counts.get("received", 0) + counts.get("processing", 0)
        return render(request, "inbox.html", {"realtor": realtor, "csrf": csrf, "items": items, "status": status,
                                              "counts": counts, "statuses": STATUSES, "processing": processing})

    @app.get("/i/{inquiry_id}", response_class=HTMLResponse)
    def inquiry_page(request: Request, inquiry_id: str, ctx=Depends(current), error: str = ""):
        realtor, csrf, db = ctx
        row = db.get(InquiryRow, inquiry_id)
        if row is None or row.realtor_id != realtor.id:
            raise HTTPException(status_code=404)
        events = db.scalars(select(Event).where(Event.inquiry_id == row.id).order_by(Event.at, Event.id)).all()
        sent = db.scalars(select(MessageOut).where(MessageOut.inquiry_id == row.id, MessageOut.purpose == "reply")
                          .order_by(MessageOut.created_at)).all()
        raw = db.get(RawMessage, row.raw_message_id) if row.raw_message_id else None
        return render(request, "inquiry.html", {"realtor": realtor, "csrf": csrf, "row": row, "events": events,
                                                "sent": sent, "raw": raw, "error": error})

    @app.post("/i/{inquiry_id}/approve")
    def approve_route(request: Request, inquiry_id: str, body: str = Form(...), subject: str = Form(None),
                      csrf_token: str = Form(...), ctx=Depends(current)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        try:
            approve(db, svc, realtor, inquiry_id, body=body, subject=subject)
        except ActionError as e:
            return RedirectResponse(f"/i/{inquiry_id}?error={quote(str(e))}", status_code=303)
        return RedirectResponse("/inbox?done=sent", status_code=303)

    @app.post("/i/{inquiry_id}/reject")
    def reject_route(request: Request, inquiry_id: str, csrf_token: str = Form(...), reason: str = Form(""),
                     ctx=Depends(current)):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        try:
            reject(db, realtor, inquiry_id, reason or None)
        except ActionError as e:
            return RedirectResponse(f"/i/{inquiry_id}?error={quote(str(e))}", status_code=303)
        return RedirectResponse("/inbox?done=rejected", status_code=303)

    # --- settings ----------------------------------------------------------------
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, ctx=Depends(current), saved: int = 0):
        realtor, csrf, db = ctx
        channels = {c.kind: c.value for c in db.scalars(select(Channel).where(Channel.realtor_id == realtor.id))}
        crm = db.scalar(select(CrmConnection).where(CrmConnection.realtor_id == realtor.id))
        key_mask = sec.mask(sec.decrypt(cfg.app_secret, crm.api_key_encrypted)) if crm and crm.api_key_encrypted else ""
        return render(request, "settings.html", {
            "tabs": ACCOUNT_TABS, "tab": "connections",
            "realtor": realtor, "csrf": csrf, "channels": channels, "crm": crm, "key_mask": key_mask, "saved": saved,
            "forward_to": cfg.inbound_address_for(channels.get("email_inbound", "")),
            "sms_webhook": f"{cfg.app_base_url}/webhooks/twilio/sms",
            "email_webhook": f"{cfg.app_base_url}/webhooks/" + ("resend" if cfg.resend_api_key else "postmark/inbound")})

    @app.post("/settings")
    def settings_save(request: Request, ctx=Depends(current), csrf_token: str = Form(...),
                      ai_disclosure: str = Form(""),
                      mode: str = Form("draft_only"), email_from: str = Form(""), sms_number: str = Form(""),
                      crm_kind: str = Form("local"), crm_api_key: str = Form("")):
        realtor, _, db = ctx
        check_csrf(request, csrf_token)
        if cfg.leads_enabled:
            realtor.ai_disclosure = ai_disclosure.strip()
            realtor.mode = mode if mode in ("draft_only", "auto_safe") else "draft_only"
        for kind, value in (("email_from", email_from.strip().lower()), ("sms_number", e164(sms_number))):
            ch = db.scalar(select(Channel).where(Channel.realtor_id == realtor.id, Channel.kind == kind))
            if value:
                taken = db.scalar(select(Channel).where(Channel.kind == kind, Channel.value == value,
                                                        Channel.realtor_id != realtor.id))
                if taken:
                    raise HTTPException(status_code=409, detail=f"{value} belongs to another account.")
                if ch:
                    ch.value = value
                else:
                    db.add(Channel(realtor_id=realtor.id, kind=kind, value=value))
            elif ch:
                db.delete(ch)
        crm = db.scalar(select(CrmConnection).where(CrmConnection.realtor_id == realtor.id))
        if cfg.leads_enabled:
            if crm is None:
                crm = CrmConnection(realtor_id=realtor.id)
                db.add(crm)
            crm.kind = crm_kind if crm_kind in ("local", "followupboss") else "local"
            if crm_api_key.strip():
                crm.api_key_encrypted = sec.encrypt(cfg.app_secret, crm_api_key.strip())
        log_event(db, "settings_saved", f"realtor:{realtor.id}", realtor.id, None, mode=realtor.mode,
                  crm=crm.kind if crm else None)
        db.commit()
        return RedirectResponse("/settings?saved=1", status_code=303)

    # --- briefing (the read-and-summarize agent) ---------------------------------
    @app.get("/briefing", response_class=HTMLResponse)
    def briefing_page(request: Request, ctx=Depends(current)):
        realtor, csrf, db = ctx
        return render(request, "briefing.html", {"realtor": realtor, "csrf": csrf, "answer": None,
                                                 "question": "", "presets": PRESETS})

    @app.post("/briefing", response_class=HTMLResponse)
    def briefing_run(request: Request, ctx=Depends(current), csrf_token: str = Form(...),
                     preset: str = Form(""), question: str = Form("")):
        realtor, csrf, db = ctx
        check_csrf(request, csrf_token)
        prompt = PRESETS.get(preset) or question.strip() or PRESETS["brief"]
        agent = RealtorAgent(connector_for(db, cfg, realtor.id), client=svc.llm, settings=llm_settings(cfg))
        from listgents.app.costs import metered

        with metered(db, realtor.id, None, "briefing"):
            result = agent.ask(prompt)
        log_event(db, "briefing_run", f"realtor:{realtor.id}", realtor.id, None, preset=preset or None,
                  tools=[c.name for c in result.tool_calls])
        db.commit()
        return render(request, "briefing.html", {"realtor": realtor, "csrf": csrf, "answer": result,
                                                 "question": question, "presets": PRESETS, "preset": preset})

    # --- dev tools -------------------------------------------------------------------
    @app.get("/dev", response_class=HTMLResponse)
    def dev_page(request: Request, db=Depends(get_db), _=Depends(require_dev), msg: str = ""):
        realtors = db.scalars(select(Realtor).order_by(Realtor.created_at)).all()
        chans = db.scalars(select(Channel)).all()
        outbox = db.scalars(select(MessageOut).order_by(MessageOut.created_at.desc()).limit(40)).all()
        jobs = dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all())
        samples = json.loads(SAMPLES_PATH.read_text(encoding="utf-8")) if SAMPLES_PATH.exists() else {"emails": [], "sms": []}
        names = {r.id: r.name for r in realtors}
        return render(request, "dev.html", {"realtors": realtors, "chans": chans, "outbox": outbox, "jobs": jobs,
                                            "samples": samples, "names": names, "msg": msg,
                                            "integrations": cfg.integration_status()})

    @app.post("/dev/simulate/email")
    def dev_sim_email(db=Depends(get_db), _=Depends(require_dev), mailbox_hash: str = Form(...),
                      from_addr: str = Form(...), subject: str = Form(""), body: str = Form(...)):
        payload = {"From": from_addr, "FromFull": {"Email": from_addr, "Name": ""}, "Subject": subject,
                   "TextBody": body, "MailboxHash": mailbox_hash, "MessageID": "sim-" + pysecrets.token_hex(8),
                   "Date": now().strftime("%a, %d %b %Y %H:%M:%S +0000"),
                   "ToFull": [{"Email": f"leads+{mailbox_hash}@inbound.example", "MailboxHash": mailbox_hash}]}
        r = ingest_postmark(db, payload)
        return RedirectResponse(f"/dev?msg={quote('Email: ' + r.status)}", status_code=303)

    @app.post("/dev/simulate/sms")
    def dev_sim_sms(db=Depends(get_db), _=Depends(require_dev), to: str = Form(...), from_number: str = Form(...),
                    body: str = Form(...)):
        r = ingest_twilio(db, {"To": to, "From": from_number, "Body": body,
                               "MessageSid": "SMsim" + pysecrets.token_hex(8)})
        return RedirectResponse(f"/dev?msg={quote('Text: ' + r.status)}", status_code=303)

    @app.post("/dev/simulate/samples")
    def dev_sim_samples(db=Depends(get_db), _=Depends(require_dev)):
        samples = json.loads(SAMPLES_PATH.read_text(encoding="utf-8"))
        statuses = []
        for e in samples["emails"]:
            statuses.append(ingest_postmark(db, {
                "From": e["from_addr"], "FromFull": {"Email": e["from_addr"]}, "Subject": e["subject"],
                "TextBody": e["body"], "MailboxHash": "alex-demo", "MessageID": "sim-" + pysecrets.token_hex(8),
                "Date": now().strftime("%a, %d %b %Y %H:%M:%S +0000")}).status)
        for s in samples["sms"]:
            statuses.append(ingest_twilio(db, {"To": "+15105550199", "From": s["from_number"], "Body": s["body"],
                                               "MessageSid": "SMsim" + pysecrets.token_hex(8)}).status)
        return RedirectResponse(f"/dev?msg={quote(f'{len(statuses)} sample messages: ' + ', '.join(statuses))}",
                                status_code=303)

    @app.post("/dev/run-worker")
    def dev_run_worker(_=Depends(require_dev)):
        n = run_once(database, svc)
        return RedirectResponse(f"/dev?msg={quote(f'Worker ran {n} job(s).')}", status_code=303)

    @app.post("/dev/reset")
    def dev_reset(_=Depends(require_dev)):
        database.drop_all()
        database.create_all()
        with database.session() as db:
            seed_demo(db)
        return RedirectResponse("/dev?msg=Database+reset+and+demo+data+loaded.", status_code=303)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if exc.status_code == 303:
            return RedirectResponse(exc.headers["Location"], status_code=303)
        if request.url.path.startswith("/webhooks") or request.url.path == "/healthz":
            return JSONResponse({"ok": False, "detail": exc.detail}, status_code=exc.status_code)
        return render(request, "error.html", {"code": exc.status_code, "detail": exc.detail}, status_code=exc.status_code)

    mount_billing(app, current=current, render=render, check_csrf=check_csrf, cfg=cfg, get_db=get_db)
    mount_listings(app, current=current, render=render, check_csrf=check_csrf, svc=svc, cfg=cfg, database=database)
    mount_onboarding(app, current=current, render=render, check_csrf=check_csrf, cfg=cfg)
    mount_landing(app, render=render, cfg=cfg, database=database, session_cookie=SESSION_COOKIE, svc=svc)
    mount_account(app, current=current, render=render, check_csrf=check_csrf, cfg=cfg, svc=svc, database=database)
    mount_mobile(app, render=render, svc=svc, cfg=cfg, database=database)
    mount_admin(app, current=current, render=render, check_csrf=check_csrf, cfg=cfg)
    return app


def pretty_phone(e164_number: str | None) -> str:
    """+15105550199 -> (510) 555-0199; anything else comes back as given."""
    n = e164_number or ""
    if n.startswith("+1") and len(n) == 12 and n[2:].isdigit():
        return f"({n[2:5]}) {n[5:8]}-{n[8:]}"
    return n


def twilio_signature_ok(auth_token: str, url: str, params: dict, signature: str) -> bool:
    """Twilio's documented scheme: HMAC-SHA1 over the URL plus sorted key+value pairs, base64."""
    data = url + "".join(k + str(params[k]) for k in sorted(params))
    digest = hmac.new(auth_token.encode(), data.encode(), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature or "")
