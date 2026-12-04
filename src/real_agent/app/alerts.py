"""Reaching the agent on their phone: urgent texts right away, and signed one-tap links.

Urgent heads-ups (a booked vendor backing out, a new price on a booked job, a listing going late)
are texted as soon as they appear, or held until the agent's quiet hours end. Each text carries a
link that opens a small page where the agent can act without signing in.

Links are compact signed tokens (`secrets.short_sign`), scoped to one message, one heads-up, or the
agent's whole queue, and they expire. They can only approve, edit or dismiss what they point at.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from real_agent.app import coordinator as co
from real_agent.app import secrets as sec
from real_agent.app.db import Nudge, Realtor, log_event, now
from real_agent.app.senders import Outgoing

log = logging.getLogger("real_agent.alerts")

URGENT = ("backed_out", "price_change", "late")
ACTION_TTL = 7 * 86400
NUDGE_TTL = 3 * 86400
QUEUE_TTL = 36 * 3600
SMS_TEXT_MAX = 220


def action_link(cfg, action_id: str) -> str:
    return f"{cfg.app_base_url}/m/a/{sec.short_sign(cfg.app_secret, 'm_action', action_id, ACTION_TTL)}"


def nudge_link(cfg, nudge_id: str) -> str:
    return f"{cfg.app_base_url}/m/n/{sec.short_sign(cfg.app_secret, 'm_nudge', nudge_id, NUDGE_TTL)}"


def queue_link(cfg, realtor_id: str) -> str:
    return f"{cfg.app_base_url}/m/q/{sec.short_sign(cfg.app_secret, 'm_queue', realtor_id, QUEUE_TTL)}"


def _local_hour(cfg, at: datetime | None, realtor: Realtor | None = None) -> int:
    from real_agent.app.account import tz_for

    return (at or datetime.now(timezone.utc)).astimezone(tz_for(cfg, realtor)).hour


def notify_pending(db: Session, svc, realtor: Realtor, at: datetime | None = None) -> int:
    """Text the agent every urgent heads-up not sent yet. Returns how many went out."""
    from real_agent.app.account import alert_channel
    from real_agent.app.proactive import Prefs

    st = co.settings_for(db, realtor.id)
    if st.urgent_alerts is False:
        return 0
    if Prefs.of(st).quiet(_local_hour(svc.cfg, at, realtor)):
        return 0  # held; the next sweep after quiet hours sends it
    sent = 0
    for n in db.scalars(select(Nudge).where(Nudge.realtor_id == realtor.id, Nudge.audience == "realtor",
                                            Nudge.status == "open", Nudge.kind.in_(URGENT),
                                            Nudge.notified_at.is_(None)).order_by(Nudge.created_at)):
        link = (f"{svc.cfg.app_base_url}/listings/{n.listing_id}" if n.kind == "late"
                else nudge_link(svc.cfg, n.id))
        text = n.text if len(n.text) <= SMS_TEXT_MAX else n.text[:SMS_TEXT_MAX - 1].rstrip() + "…"
        if alert_channel(realtor) == "sms":
            msg = Outgoing("sms", realtor.phone, f"Real: {text} {link}")
        else:
            msg = Outgoing("email", realtor.email, f"{n.text}\n\n{link}", subject=f"Needs you now: {text[:70]}")
        out = svc.outbox.send(db, realtor, msg, purpose="alert")
        n.notified_at = now()
        log_event(db, "alert_sent", "loop", realtor.id, None, listing_id=n.listing_id, key=n.key,
                  channel=msg.channel, status=out.status)
        sent += 1
    return sent
