"""Public landing page: shown to visitors, skipped for signed-in agents, early-access form."""

from fastapi.testclient import TestClient
from sqlalchemy import select

from listgents.app.config import AppConfig
from listgents.app.db import PilotRequest, Realtor
from listgents.app.web import create_app


def make(tmp_path):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/l.db")
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    return app, TestClient(app)


def test_visitors_see_landing_with_sign_in_link(tmp_path):
    app, c = make(tmp_path)
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 200
    assert 'class="signin" href="/login"' in r.text and "Get early access" in r.text
    assert 'href="/terms"' in r.text and 'href="/privacy"' in r.text
    assert c.get("/static/landing/dashboard.webp").status_code == 200
    assert c.get("/login").status_code == 200


def test_signed_in_agents_skip_to_listings(tmp_path):
    app, c = make(tmp_path)
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).id
    c.post("/login/dev", data={"realtor_id": rid})
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/listings"


def test_pilot_form_saves_once_per_email(tmp_path):
    app, c = make(tmp_path)
    r = c.post("/pilot", data={"name": "Pat Agent", "email": "Pat@Example.com", "brokerage": "Bayside",
                               "listings_per_year": "6–15"}, follow_redirects=False)
    assert r.status_code == 303 and "sent=1" in r.headers["location"]
    c.post("/pilot", data={"name": "Pat A.", "email": "pat@example.com", "city": "Fremont"})
    with app.state.db.session() as s:
        rows = s.scalars(select(PilotRequest)).all()
    assert len(rows) == 1 and rows[0].name == "Pat A." and rows[0].city == "Fremont"
    assert "on the list" in c.get("/?sent=1").text


def test_pilot_form_validates_and_ignores_bots(tmp_path):
    app, c = make(tmp_path)
    r = c.post("/pilot", data={"name": "", "email": "nope"})
    assert r.status_code == 200 and "Add your name." in r.text and "Add an email" in r.text
    c.post("/pilot", data={"name": "Bot", "email": "bot@example.com", "website": "spam.example"})
    with app.state.db.session() as s:
        assert s.scalars(select(PilotRequest)).all() == []


def test_favicon_served_and_linked(tmp_path):
    from fastapi.testclient import TestClient
    from listgents.app.config import AppConfig
    from listgents.app.web import create_app
    c = TestClient(create_app(AppConfig(database_url=f"sqlite:///{tmp_path}/f.db"), start_worker=False))
    r = c.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"] == "image/x-icon"
    for path in ("/static/brand/icon.svg", "/static/brand/icon-32.png", "/static/brand/apple-touch-icon.png"):
        assert c.get(path).status_code == 200, path
    for page in ("/", "/login", "/terms"):
        assert 'href="/static/brand/icon.svg"' in c.get(page).text, page


def test_demo_videos_on_page_and_streamable(tmp_path):
    from fastapi.testclient import TestClient
    from listgents.app.config import AppConfig
    from listgents.app.web import create_app
    c = TestClient(create_app(AppConfig(database_url=f"sqlite:///{tmp_path}/d.db"), start_worker=False))
    page = c.get("/").text
    assert page.count('id="demo"') == 1 and "data-play" not in page and "drive.google.com" not in page
    assert "calendly.com/jsitu-ca" in page
    for v in ("listgents-overview.mp4", "listgents-walkthrough.mp4"):
        assert v in page
        r = c.get(f"/static/demo/{v}", headers={"Range": "bytes=0-1023"})
        assert r.status_code == 206 and len(r.content) == 1024  # Safari and iPhones need byte ranges
    assert c.get("/static/demo/overview-poster.webp").status_code == 200
