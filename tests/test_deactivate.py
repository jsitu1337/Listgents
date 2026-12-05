"""Admins can deactivate an account and reactivate it."""

import re
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))

from listgents.app import passwords as pw  # noqa: E402
from listgents.app.config import AppConfig  # noqa: E402
from listgents.app.db import MessageOut, Realtor  # noqa: E402
from listgents.app.proactive import sweep  # noqa: E402
from listgents.app.senders import Outgoing  # noqa: E402
from listgents.app.web import create_app  # noqa: E402


def setup(tmp_path):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/t.db", notify_email="jason@listgents.com")
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    with app.state.db.session() as s:
        boss = Realtor(name="Jason Situ", email="jason@listgents.com")
        agent = Realtor(name="Dana Cole", email="dana@realty.test")
        s.add_all([boss, agent])
        s.flush()
        pw.set_password(s, boss, "boss-password-1")
        pw.set_password(s, agent, "agent-password-1")
        s.commit()
        ids = boss.id, agent.id
    return app, ids


def login(app, email, password):
    c = TestClient(app)
    r = c.post("/login", data={"email": email, "password": password}, follow_redirects=False)
    return c, r


def token(c, path="/admin"):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get(path).text).group(1)


def test_deactivate_and_reactivate(tmp_path):
    app, (boss_id, agent_id) = setup(tmp_path)
    agent_c, r = login(app, "dana@realty.test", "agent-password-1")
    assert r.status_code == 303
    assert not agent_c.get("/listings", follow_redirects=False).headers.get("location", "").startswith("/login")
    boss, _ = login(app, "jason@listgents.com", "boss-password-1")
    t = token(boss)
    page = boss.get("/admin").text
    assert "Deactivate" in page
    # can't turn yourself off
    r = boss.post(f"/admin/agents/{boss_id}/deactivate", data={"csrf_token": t})
    assert "deactivate your own account" in r.text
    r = boss.post(f"/admin/agents/{agent_id}/deactivate", data={"csrf_token": t})
    assert "Deactivated Dana Cole" in r.text and "Reactivate" in r.text
    # signed out, can't sign back in, no reset link
    assert agent_c.get("/listings", follow_redirects=False).headers["location"].startswith("/login")
    _, r = login(app, "dana@realty.test", "agent-password-1")
    assert r.status_code == 403 and "turned off" in r.text
    _, r = login(app, "dana@realty.test", "wrong")
    assert r.status_code == 401  # a wrong password says nothing about the account
    TestClient(app).post("/forgot", data={"email": "dana@realty.test"})
    with app.state.db.session() as s:
        agent = s.get(Realtor, agent_id)
        assert not s.scalars(select(MessageOut).where(MessageOut.realtor_id == agent_id,
                                                      MessageOut.purpose == "password_reset")).all()
        old_token = pw.set_password_token(app.state.cfg.app_secret, agent, pw.RESET_TTL)
        # nothing goes out for them
        row = app.state.svc.outbox.send(s, agent, Outgoing("email", "vendor@x.test", "hi", "s"), purpose="coord")
        assert row.status == "failed" and "deactivated" in row.error
        assert sweep(s, app.state.svc, realtor_id=agent_id).realtors <= 1
    assert TestClient(app).get(f"/set-password?token={old_token}").status_code == 410
    # back on
    r = boss.post(f"/admin/agents/{agent_id}/reactivate", data={"csrf_token": t})
    assert "Reactivated Dana Cole" in r.text
    _, r = login(app, "dana@realty.test", "agent-password-1")
    assert r.status_code == 303
