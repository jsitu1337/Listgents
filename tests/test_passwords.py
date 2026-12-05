"""Invite-only onboarding with passwords: admin approves, agent sets a password, signs in."""

import re
import sys
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_app import make_app, outbox, sign_in  # noqa: E402

from listgents.app import passwords as pw  # noqa: E402
from listgents.app.db import PilotRequest, Realtor  # noqa: E402

ADMIN = "alex@example.com"  # the demo agent doubles as the admin in these tests


def app_with_admin(tmp_path):
    return make_app(tmp_path, admin_emails=ADMIN)


def csrf(c, path="/admin"):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get(path).text).group(1)


def link_in(msg):
    return re.search(r"/set-password\?token=\S+", msg.body).group(0)


def test_hashing():
    h = pw.hash_password("correct horse battery")
    assert h.startswith("scrypt$") and "correct" not in h
    assert pw.check_password("correct horse battery", h)
    assert not pw.check_password("correct horse batterY", h)
    assert not pw.check_password("anything", None)
    assert pw.hash_password("same") != pw.hash_password("same")  # salted
    assert pw.problem_with("short", "short", "a@b.com")
    assert pw.problem_with("long enough one", "long enough two", "a@b.com") == "The two passwords don't match."
    assert pw.problem_with("aaaaaaaaaaaa", "aaaaaaaaaaaa", "a@b.com")
    assert pw.problem_with("a good long one", "a good long one", "a@b.com") is None


def test_full_onboarding_flow(tmp_path):
    app, c = app_with_admin(tmp_path)
    with app.state.db.session() as s:
        s.add(PilotRequest(name="Pat Agent", email="Pat@Example.org", brokerage="Bayside", phone="510-555-0177"))
        s.commit()
    sign_in(c, app, ADMIN)
    page = c.get("/admin").text
    assert "Pat Agent" in page and "Approve and invite" in page
    rid = re.search(r"/admin/requests/([0-9a-f]+)/approve", page).group(1)
    r = c.post(f"/admin/requests/{rid}/approve", data={"csrf_token": csrf(c)}, follow_redirects=False)
    assert r.status_code == 303
    with app.state.db.session() as s:
        pat = s.scalar(select(Realtor).where(Realtor.email == "pat@example.org"))
        assert pat and pat.brokerage == "Bayside" and pat.phone == "+15105550177" and pat.invited_at
        assert s.scalar(select(PilotRequest)).status == "pilot"
    (invite,) = outbox(app, "invite")
    assert invite.to == "pat@example.org" and "invited" in invite.subject.lower()

    c.cookies.clear()
    # can't sign in before setting a password
    r = c.post("/login", data={"email": "pat@example.org", "password": "anything at all"})
    assert r.status_code == 401 and "approved Listgents account" in r.text
    # set it from the invite
    link = link_in(invite)
    page = c.get(link)
    assert page.status_code == 200 and "Welcome to Listgents, Pat" in page.text
    token = link.split("token=")[1]
    bad = c.post("/set-password", data={"token": token, "password": "short", "confirm": "short"})
    assert bad.status_code == 400 and "at least" in bad.text
    r = c.post("/set-password", data={"token": token, "password": "bayside listings 1", "confirm": "bayside listings 1"},
               follow_redirects=False)
    assert r.status_code == 303 and c.get("/listings", follow_redirects=False).status_code in (200, 303)
    assert "/login" not in c.get("/listings", follow_redirects=False).headers.get("location", "")
    # the invite link is now used up
    assert c.get(link).status_code == 410

    c.cookies.clear()
    r = c.post("/login", data={"email": "PAT@example.org", "password": "bayside listings 1", "next": "/vendors"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/vendors"


def test_unapproved_and_wrong_password_get_the_same_error(tmp_path):
    app, c = make_app(tmp_path)
    with app.state.db.session() as s:
        alex = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com"))
        alex.password_hash = pw.hash_password("the right password")
        s.commit()
    nobody = c.post("/login", data={"email": "stranger@example.net", "password": "whatever 123"})
    wrong = c.post("/login", data={"email": "alex@example.com", "password": "the wrong password"})
    import html
    for r in (nobody, wrong):
        assert r.status_code == 401 and "don't match an approved Listgents account" in html.unescape(r.text)
    ok = c.post("/login", data={"email": "alex@example.com", "password": "the right password"}, follow_redirects=False)
    assert ok.status_code == 303


def test_lockout_after_repeated_failures(tmp_path):
    app, c = make_app(tmp_path)
    with app.state.db.session() as s:
        s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).password_hash = pw.hash_password("right one 123")
        s.commit()
    for _ in range(pw.LOCK_AFTER):
        c.post("/login", data={"email": "alex@example.com", "password": "nope nope nope"})
    r = c.post("/login", data={"email": "alex@example.com", "password": "right one 123"})
    assert r.status_code == 429 and "Too many tries" in r.text


def test_forgot_password_is_quiet_and_limited(tmp_path):
    app, c = make_app(tmp_path)
    a = c.post("/forgot", data={"email": "alex@example.com"}).text
    b = c.post("/forgot", data={"email": "stranger@example.net"}).text
    assert "If alex@example.com belongs" in a and "If stranger@example.net belongs" in b
    assert len(outbox(app, "password_reset")) == 1
    for _ in range(5):
        c.post("/forgot", data={"email": "alex@example.com"})
    assert len(outbox(app, "password_reset")) == pw.RESETS_PER_HOUR


def test_reset_signs_out_other_devices(tmp_path):
    app, c = make_app(tmp_path)
    sign_in(c, app)
    assert c.get("/account").status_code == 200
    other = c  # the already-signed-in "other device"
    c2 = type(c)(app)
    c2.post("/forgot", data={"email": "alex@example.com"})
    token = link_in(outbox(app, "password_reset")[-1]).split("token=")[1]
    c2.post("/set-password", data={"token": token, "password": "brand new pass 9", "confirm": "brand new pass 9"})
    assert other.get("/account", follow_redirects=False).status_code == 303  # old session ended


def test_change_password_from_profile(tmp_path):
    app, c = make_app(tmp_path)
    sign_in(c, app)
    assert "Change password" in c.get("/account").text
    r = c.get("/account/password", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/set-password?token=")
    assert "Set a new password" in c.get(r.headers["location"]).text or "Welcome" in c.get(r.headers["location"]).text


def test_admin_is_hidden_from_everyone_else(tmp_path):
    app, c = app_with_admin(tmp_path)
    sign_in(c, app, "sam@example.com")
    assert c.get("/admin").status_code == 404
    assert "Admin: agents" not in c.get("/account").text
    c.cookies.clear()
    sign_in(c, app, ADMIN)
    assert "Admin: agents" in c.get("/account").text


def test_admin_adds_agent_and_resends(tmp_path):
    app, c = app_with_admin(tmp_path)
    sign_in(c, app, ADMIN)
    r = c.post("/admin/agents", data={"csrf_token": csrf(c), "name": "Robin Lee", "email": "robin@realty.test",
                                      "brokerage": "Compass", "send": "1"}, follow_redirects=False)
    assert r.status_code == 303 and "sent" in r.headers["location"]
    dup = c.post("/admin/agents", data={"csrf_token": csrf(c), "name": "Robin", "email": "ROBIN@realty.test"},
                 follow_redirects=False)
    assert "already" in dup.headers["location"]
    with app.state.db.session() as s:
        robin = s.scalar(select(Realtor).where(Realtor.email == "robin@realty.test"))
    c.post(f"/admin/agents/{robin.id}/invite", data={"csrf_token": csrf(c)})
    assert [m.to for m in outbox(app, "invite")] == ["robin@realty.test", "robin@realty.test"]
    assert "Invited" in c.get("/admin").text
