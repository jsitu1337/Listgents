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

from listgents.app import i18n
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

    def page(request: Request, code: str = "en", **ctx):
        _ = i18n.translator(code)
        site = seo.base_url(cfg)
        faqs = [{"q": _(f["q"]), "text": _(f["text"]), "html": _(f["html"])} for f in seo.FAQS]
        demo = [{**v, "tab": _(v["tab"]), "title": _(v["title"])} for v in DEMO_VIDEOS]
        resp = render(request, "landing.html", {
            "volumes": VOLUMES, "demo": demo, "calendly": CALENDLY, "faqs": faqs, "site": site,
            "jsonld": seo.structured_data(cfg, demo, faqs=faqs, lang=i18n.BY_CODE[code]["html"],
                                          path=i18n.path_for(code)),
            "legal_name": cfg.legal_name, **i18n.context(code, site), **ctx})
        resp.headers["Vary"] = "Accept-Language, Cookie"
        return resp

    @app.get("/", response_class=HTMLResponse)
    def landing(request: Request):
        if signed_in(request):
            return RedirectResponse("/listings", status_code=303)
        # A saved choice wins; otherwise a first visit follows the browser's language.
        chosen = request.cookies.get(i18n.COOKIE)
        if chosen not in i18n.BY_CODE:
            chosen = i18n.from_header(request.headers.get("accept-language", ""))
        if chosen and chosen != "en":
            return RedirectResponse(i18n.path_for(chosen), status_code=302, headers={"Vary": "Accept-Language, Cookie"})
        return page(request, sent=request.query_params.get("sent") == "1")

    def localized(code: str):
        def view(request: Request):
            if signed_in(request):
                return RedirectResponse("/listings", status_code=303)
            return page(request, code, sent=request.query_params.get("sent") == "1")
        return view

    for code in i18n.CODES[1:]:
        app.add_api_route(f"/{code}/", localized(code), methods=["GET"], response_class=HTMLResponse,
                          include_in_schema=False)
        app.add_api_route(f"/{code}", (lambda c: lambda: RedirectResponse(f"/{c}/", status_code=301))(code),
                          methods=["GET"], include_in_schema=False)

    @app.get("/lang/{code}", include_in_schema=False)
    def choose_language(code: str):
        """The language picker: remember the choice for a year and open that version of the page."""
        if code not in i18n.BY_CODE:
            return RedirectResponse("/", status_code=303)
        resp = RedirectResponse(i18n.path_for(code), status_code=303)
        resp.set_cookie(i18n.COOKIE, code, max_age=365 * 86400, samesite="lax", secure=cfg.app_base_url.startswith("https"))
        return resp

    @app.post("/pilot", response_class=HTMLResponse)
    async def pilot(request: Request):
        form = await request.form()
        code = form.get("lang") if form.get("lang") in i18n.BY_CODE else "en"
        done = i18n.path_for(code) + "?sent=1#pilot"
        if (form.get("website") or "").strip():  # honeypot: people never see this field
            return RedirectResponse(done, status_code=303)
        _ = i18n.translator(code)
        vals = {k: (form.get(k) or "").strip() for k in
                ("name", "email", "brokerage", "city", "listings_per_year", "phone", "note")}
        errors = []
        if not vals["name"]:
            errors.append(_("Add your name."))
        if not EMAIL.match(vals["email"]):
            errors.append(_("Add an email we can reach you at."))
        if vals["listings_per_year"] and vals["listings_per_year"] not in VOLUMES:
            vals["listings_per_year"] = ""
        if errors:
            return page(request, code, errors=errors, form=vals)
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
                      listings=row.listings_per_year, lang=code)
            db.commit()
            if is_new and svc is not None and cfg.notify_email:
                lines = [f"{k.replace('_', ' ').title()}: {getattr(row, k)}" for k in
                         ("name", "email", "brokerage", "city", "listings_per_year", "phone", "note") if getattr(row, k)]
                if code != "en":
                    lines.append(f"Page language: {i18n.BY_CODE[code]['name']}")
                status = svc.outbox.send_system(cfg.notify_email, f"New early-access request: {row.name}",
                                                "Someone asked for early access on listgents.com.\n\n" + "\n".join(lines))
                log_event(db, "pilot_notified", f"pilot:{row.id}", None, None, status=status)
                db.commit()
        return RedirectResponse(done, status_code=303)
