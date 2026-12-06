"""What each listing costs in paid APIs, and the cap that keeps one listing from running past it.

Every paid call is written to `api_usage` with its listing (when there is one) and an estimated cost:

- Claude: from the tokens in each response.
- Google Places: vendor searches (Text Search, Enterprise fields) and address picks (Place Details Essentials).
- RentCast: home-details lookups.
- Texts (Twilio) and emails (Resend or Postmark).

The cap (LISTING_API_CAP_USD, $40 by default) is checked before the expensive calls on a listing:

- Claude falls back to the rule-based stand-in for that listing, so the work keeps moving.
- Google vendor search is refused for that listing ("add vendors by hand").
- Texts and emails still go out (the agent's vendors and seller must still hear back) and are still counted.

The founder gets one email when a listing first reaches the cap. Prices are list prices (no free tiers or volume
discounts), so these are slight overestimates; update PRICES when a provider changes its rates.
"""

from __future__ import annotations

import contextvars
import logging
import math
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Iterator

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from listgents.app.db import ApiUsage, Event, log_event, now

log = logging.getLogger("listgents.costs")

# Dollars, checked 2026-12-05.
CLAUDE_PER_MTOK = {  # model prefix: (input, output, cache read, cache write 5 min)
    "claude-sonnet-5": (2.00, 10.00, 0.20, 2.50),
    "claude-opus-5": (4.00, 20.00, 0.20, 5.00),
    "claude-haiku": (1.00, 5.00, 0.10, 1.25),
}
CLAUDE_DEFAULT = CLAUDE_PER_MTOK["claude-sonnet-5"]
PRICES = {
    ("google", "places_text_search_enterprise"): 0.035,  # $35 / 1,000 (phone, website and rating fields)
    ("google", "place_details_essentials"): 0.005,  # $5 / 1,000; the typing before it is free in a session
    ("google", "autocomplete_request"): 0.00283,  # $2.83 / 1,000, only billed without a session token
    ("rentcast", "property_lookup"): 0.20,  # overage rate per request beyond the plan's included requests
    ("twilio", "sms"): 0.0113,  # per segment: $0.0083 + about $0.003 carrier fee (US)
    ("resend", "email"): 0.0004,  # Pro: $20 / 50,000
    ("postmark", "email"): 0.0015,
}


class CostCapReached(RuntimeError):
    """This listing has spent its API budget; the caller falls back or skips."""


@dataclass
class Meter:
    """Who and what the paid calls in this block are for."""

    db: Session
    realtor_id: str | None = None
    listing_id: str | None = None
    purpose: str | None = None
    rows: list[ApiUsage] = field(default_factory=list)

    def assign(self, listing_id: str | None) -> None:
        """Tie calls made before the listing was known (e.g. reading a vendor reply) to it."""
        if not listing_id:
            return
        self.listing_id = listing_id
        for r in self.rows:
            if r.listing_id is None:
                r.listing_id = listing_id


# Set at startup (attach): how the cap email goes out, and the settings it reads.
_alert: dict[str, Any] = {"svc": None, "cfg": None}


def attach(svc: Any, cfg: Any) -> None:
    _alert["svc"], _alert["cfg"] = svc, cfg


def alert_to(cfg: Any) -> list[str]:
    """jason@listgents.com (COST_ALERT_EMAIL), plus NOTIFY_EMAIL if that's someone else."""
    out = []
    for a in (getattr(cfg, "cost_alert_email", ""), getattr(cfg, "notify_email", "")):
        for x in (a or "").split(","):
            x = x.strip()
            if x and x.lower() not in {o.lower() for o in out}:
                out.append(x)
    return out or [getattr(cfg, "support_email", "")]


_current: contextvars.ContextVar[Meter | None] = contextvars.ContextVar("listgents_meter", default=None)


@contextmanager
def metered(db: Session, realtor_id: str | None, listing_id: str | None = None,
            purpose: str | None = None) -> Iterator[Meter]:
    m = Meter(db, realtor_id, listing_id, purpose)
    token = _current.set(m)
    try:
        yield m
    finally:
        _current.reset(token)


def current() -> Meter | None:
    return _current.get()


def cap_usd(cfg: Any) -> float:
    return float(getattr(cfg, "listing_api_cap_usd", 40.0) or 0)


def spent(db: Session, listing_id: str) -> float:
    return float(db.scalar(select(func.coalesce(func.sum(ApiUsage.cost_usd), 0))
                           .where(ApiUsage.listing_id == listing_id)) or 0)


def over_cap(db: Session, cfg: Any, listing_id: str | None) -> bool:
    cap = cap_usd(cfg)
    return bool(listing_id) and cap > 0 and spent(db, listing_id) >= cap


def check(db: Session, cfg: Any, listing_id: str | None, svc: Any = None, provider: str = "") -> None:
    """Raise CostCapReached when this listing is at its cap (and tell the founder the first time)."""
    if not over_cap(db, cfg, listing_id):
        return
    _alert_once(db, cfg, listing_id, svc, provider)
    raise CostCapReached(f"Listing {listing_id} reached its ${cap_usd(cfg):,.0f} API budget.")


def _alert_once(db: Session, cfg: Any, listing_id: str, svc: Any = None, provider: str = "") -> None:
    """Email the founder the first time a listing passes its cap (once per listing, ever)."""
    already = any((e.detail or {}).get("listing_id") == listing_id for e in db.scalars(
        select(Event).where(Event.kind == "api_cap_reached").order_by(Event.at.desc()).limit(500)))
    if already:
        return
    from listgents.app.db import CoordListing, Realtor

    cfg = cfg or _alert["cfg"]
    svc = svc or _alert["svc"]
    listing = db.get(CoordListing, listing_id)
    agent = db.get(Realtor, listing.realtor_id) if listing else None
    where = f"{listing.address}{', ' + listing.city if listing.city else ''}" if listing else listing_id
    total, cap = spent(db, listing_id), cap_usd(cfg)
    by = dict(db.execute(select(ApiUsage.provider, func.sum(ApiUsage.cost_usd))
                         .where(ApiUsage.listing_id == listing_id).group_by(ApiUsage.provider)).all())
    names = {"anthropic": "Claude", "google": "Google", "rentcast": "RentCast", "twilio": "Texts",
             "resend": "Email", "postmark": "Email"}
    lines = "\n".join(f"- {names.get(k, k)}: ${float(v):,.2f}" for k, v in sorted(by.items(), key=lambda kv: -kv[1]))
    statuses = []
    if svc is not None and getattr(svc, "outbox", None) is not None:
        for to in alert_to(cfg):
            statuses.append(svc.outbox.send_system(
                to, f"Listgents: {where} passed its ${cap:,.0f} API budget",
                f"The listing at {where}{f' ({agent.name}, {agent.email})' if agent else ''} has used ${total:,.2f} "
                f"in paid API calls, past its cap of ${cap:,.0f}.\n\n{lines}\n\n"
                "From now on, for this listing only:\n"
                "- Claude calls use the basic rule-based stand-in (less accurate quote reading and drafts).\n"
                "- Finding new vendors on Google is off; the agent can still add vendors by hand.\n"
                "- Texts and emails still go out.\n\n"
                f"Every call is in the api_usage table in Supabase (listing_id = {listing_id}); totals per listing are "
                "in the listing_api_costs view. To change the cap, set LISTING_API_CAP_USD in Render."))
    log_event(db, "api_cap_reached", "system", listing.realtor_id if listing else None, None,
              listing_id=listing_id, provider=provider, spent=round(total, 2), alert=statuses or "logged")


def claude_cost(model: str, usage: Any) -> tuple[int, int, float]:
    def n(k: str) -> int:
        return int(getattr(usage, k, 0) or 0)

    rates = next((v for k, v in CLAUDE_PER_MTOK.items() if (model or "").startswith(k)), CLAUDE_DEFAULT)
    inp, out, cr, cw = n("input_tokens"), n("output_tokens"), n("cache_read_input_tokens"), \
        n("cache_creation_input_tokens")
    cost = (inp * rates[0] + out * rates[1] + cr * rates[2] + cw * rates[3]) / 1_000_000
    return inp + cr + cw, out, cost


def sms_segments(body: str) -> int:
    body = body or ""
    gsm = all(ord(c) < 128 for c in body)
    single, multi = (160, 153) if gsm else (70, 67)
    return 1 if len(body) <= single else math.ceil(len(body) / multi)


def record(db: Session, provider: str, sku: str, *, realtor_id: str | None = None, listing_id: str | None = None,
           purpose: str | None = None, units: int = 1, cost: float | None = None,
           input_tokens: int | None = None, output_tokens: int | None = None) -> ApiUsage:
    m = current()
    if m is not None and m.db is db:
        realtor_id = realtor_id or m.realtor_id
        listing_id = listing_id or m.listing_id
        purpose = purpose or m.purpose
    if cost is None:
        cost = PRICES.get((provider, sku), 0.0) * units
    row = ApiUsage(at=now(), realtor_id=realtor_id, listing_id=listing_id, provider=provider, sku=sku,
                   purpose=(purpose or None) and purpose[:48], units=units, input_tokens=input_tokens,
                   output_tokens=output_tokens, cost_usd=round(cost, 5))
    db.add(row)
    db.flush()
    if m is not None and m.db is db:
        m.rows.append(row)
    cfg = _alert["cfg"]
    if listing_id and cost and cfg is not None and cap_usd(cfg) > 0:
        total = spent(db, listing_id)
        if total >= cap_usd(cfg) > total - float(row.cost_usd):  # this call crossed the line
            try:
                _alert_once(db, cfg, listing_id, None, provider)
            except Exception:  # the alert must never break the work
                log.exception("Could not send the API budget alert")
    return row


def attach_recent(db: Session, realtor_id: str, listing_id: str, within: timedelta = timedelta(hours=2)) -> int:
    """A new listing takes the address picks and home lookups its agent made while filling in the form."""
    res = db.execute(update(ApiUsage).where(
        ApiUsage.realtor_id == realtor_id, ApiUsage.listing_id.is_(None),
        ApiUsage.purpose.in_(("address_pick", "home_lookup")), ApiUsage.at >= now() - within,
    ).values(listing_id=listing_id))
    return res.rowcount or 0


def summary(db: Session) -> dict:
    """For /admin: average and top cost per listing so far."""
    per = (select(ApiUsage.listing_id, func.sum(ApiUsage.cost_usd).label("total"))
           .where(ApiUsage.listing_id.is_not(None)).group_by(ApiUsage.listing_id).subquery())
    n, avg, top = db.execute(select(func.count(), func.avg(per.c.total), func.max(per.c.total))).one()
    unassigned = db.scalar(select(func.coalesce(func.sum(ApiUsage.cost_usd), 0)).where(ApiUsage.listing_id.is_(None)))
    month = db.scalar(select(func.coalesce(func.sum(ApiUsage.cost_usd), 0)).where(
        ApiUsage.at >= now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)))
    capped = db.scalar(select(func.count()).select_from(Event).where(Event.kind == "api_cap_reached"))
    return {"listings": int(n or 0), "avg": float(avg or 0), "max": float(top or 0),
            "other": float(unassigned or 0), "month": float(month or 0), "capped": int(capped or 0)}


class _Messages:
    def __init__(self, m: "MeteredLLM"):
        self._m = m

    def create(self, **kwargs) -> Any:
        return self._m._create(**kwargs)


class MeteredLLM:
    """Wraps the real Claude client: checks the listing's budget before a call and records what it cost."""

    def __init__(self, client: Any, cfg: Any, svc: Any = None):
        self.client, self.cfg, self.svc = client, cfg, svc
        self.messages = _Messages(self)

    def _create(self, **kwargs) -> Any:
        m = current()
        if m is not None and m.listing_id:
            check(m.db, self.cfg, m.listing_id, self.svc, "anthropic")
        response = self.client.messages.create(**kwargs)
        model = kwargs.get("model") or getattr(response, "model", "") or ""
        if m is not None:
            try:
                inp, out, cost = claude_cost(model, getattr(response, "usage", None))
                record(m.db, "anthropic", model[:64] or "claude", units=1, cost=cost,
                       input_tokens=inp, output_tokens=out)
            except Exception:  # metering must never break the work
                log.exception("Could not record a Claude call's cost")
        else:
            log.info("Claude call with no meter (not tied to an agent or listing): %s", model)
        return response
