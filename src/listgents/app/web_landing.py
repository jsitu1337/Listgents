"""The public landing page at /, and its early-access form.

Signed-in agents skip it and go straight to their listings. "Sign in" goes to /login.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from listgents.app import secrets as sec
from listgents.app import web_seo as seo
from listgents.app.db import PilotRequest, Realtor, log_event

STATIC = Path(__file__).parent / "static"
VOLUMES = ["1–5", "6–15", "16–40", "40+"]
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DEMO_VIDEOS = [  # hosted from /static/demo so they play on the page (no Drive sign-in, works on phones)
    {"key": "overview", "tab": "1-minute overview", "src": "/static/demo/listgents-overview.mp4",
     "poster": "/static/demo/overview-poster.webp",
     "title": "Listgents in one minute: texting vendors, reading replies and building the prep plan"},
    {"key": "walkthrough", "tab": "Inside the app", "src": "/static/demo/listgents-walkthrough.mp4",
     "poster": "/static/demo/walkthrough-poster.webp",
     "title": "A narrated walkthrough of the Listgents app: dashboard, quotes, drafts and the prep schedule"},
]
CALENDLY = "https://calendly.com/jsitu-ca/30min"


def mount(app: FastAPI, *, render, cfg, database, session_cookie: str, svc=None) -> None:
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    seo.mount(app, cfg=cfg, demo_videos=DEMO_VIDEOS)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(STATIC / "brand" / "favicon.ico", media_type="image/x-icon",
                            headers={"Cache-Control": "public, max-age=604800"})

    def signed_in(request: Request) -> bool:
        token = request.cookies.get(session_cookie, "")
        data = sec.verify(cfg.app_secret, "session", token) if token else None
        if not data:
            return False
        with database.session() as db:
            r = db.get(Realtor, data["rid"])
            return r is not None and data.get("e", 0) == (r.session_epoch or 0)

    def page(request: Request, **ctx):
        return render(request, "landing.html", {"volumes": VOLUMES, "demo": DEMO_VIDEOS, "calendly": CALENDLY,
                                                "faqs": seo.FAQS, "site": seo.base_url(cfg),
                                                "jsonld": seo.structured_data(cfg, DEMO_VIDEOS),
                                                "legal_name": cfg.legal_name, **ctx})

    @app.get("/", response_class=HTMLResponse)
    def landing(request: Request):
        if signed_in(request):
            return RedirectResponse("/listings", status_code=303)
        return page(request, sent=request.query_params.get("sent") == "1")

    @app.post("/pilot", response_class=HTMLResponse)
    async def pilot(request: Request):
        form = await request.form()
        if (form.get("website") or "").strip():  # honeypot: people never see this field
            return RedirectResponse("/?sent=1#pilot", status_code=303)
        vals = {k: (form.get(k) or "").strip() for k in
                ("name", "email", "brokerage", "city", "listings_per_year", "phone", "note")}
        errors = []
        if not vals["name"]:
            errors.append("Add your name.")
        if not EMAIL.match(vals["email"]):
            errors.append("Add an email we can reach you at.")
        if vals["listings_per_year"] and vals["listings_per_year"] not in VOLUMES:
            vals["listings_per_year"] = ""
        if errors:
            return page(request, errors=errors, form=vals)
        with database.session() as db:
            email = vals["email"].lower()
            row = db.scalar(select(PilotRequest).where(PilotRequest.email == email))
            is_new = row is None
            if row is None:
                row = PilotRequest(email=email)
                db.add(row)
            row.name = vals["name"][:120]
            for k, n in (("brokerage", 160), ("city", 120), ("listings_per_year", 16), ("phone", 32)):
                setattr(row, k, vals[k][:n] or None)
            row.note = vals["note"][:2000] or None
            db.flush()
            log_event(db, "pilot_requested", f"pilot:{row.id}", None, None, brokerage=row.brokerage,
                      listings=row.listings_per_year)
            db.commit()
            if is_new and svc is not None and cfg.notify_email:
                lines = [f"{k.replace('_', ' ').title()}: {getattr(row, k)}" for k in
                         ("name", "email", "brokerage", "city", "listings_per_year", "phone", "note") if getattr(row, k)]
                status = svc.outbox.send_system(cfg.notify_email, f"New early-access request: {row.name}",
                                                "Someone asked for early access on listgents.com.\n\n" + "\n".join(lines))
                log_event(db, "pilot_notified", f"pilot:{row.id}", None, None, status=status)
                db.commit()
        return RedirectResponse("/?sent=1#pilot", status_code=303)
