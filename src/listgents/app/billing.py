"""Pay per listing: an agent's first listing is free, each one after that is a one-time payment (Stripe Checkout).

A payment buys a listing credit; creating a listing past the free allowance uses one. Admins can also comp a
credit. Card details never touch Listgents: Stripe's hosted Checkout page takes them, and we learn about the
payment from the redirect back (checked against Stripe) and from Stripe's signed webhook, whichever comes
first. Both paths are idempotent.

Billing is off until STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET and STRIPE_PRICE_ID are set; with it off,
listings are unlimited, as in the pilot.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass
from datetime import timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from listgents.app.db import CoordListing, Event, ListingCredit, Realtor, log_event, now

API = "https://api.stripe.com/v1"


class BillingError(RuntimeError):
    pass


@dataclass
class Price:
    amount: int  # cents
    currency: str

    @property
    def label(self) -> str:
        sym = {"usd": "$", "cad": "CA$", "eur": "€", "gbp": "£"}.get(self.currency, self.currency.upper() + " ")
        whole = self.amount / 100
        return f"{sym}{whole:,.0f}" if whole == int(whole) else f"{sym}{whole:,.2f}"


@dataclass
class Card:
    id: str
    brand: str
    last4: str
    exp_month: int
    exp_year: int
    default: bool = False

    @property
    def label(self) -> str:
        names = {"visa": "Visa", "mastercard": "Mastercard", "amex": "American Express", "discover": "Discover",
                 "jcb": "JCB", "diners": "Diners Club", "unionpay": "UnionPay"}
        return names.get(self.brand.lower(), self.brand.title())

    @property
    def expires(self) -> str:
        return f"{self.exp_month:02d}/{self.exp_year}" if self.exp_year else ""


def invoice_rows(history: list, invoices: list[dict]) -> list[dict]:
    """One row per payment, newest first: our records (status, refunds) joined to Stripe's invoices (number, PDF)."""
    by_url = {i.get("hosted_invoice_url"): i for i in invoices if i.get("hosted_invoice_url")}
    rows = []
    for c in history:
        inv = by_url.get(c.receipt_url) or {}
        if c.status == "refunded" or c.refund_status == "refunded":
            status = "Refunded"
        elif c.refund_status == "requested":
            status = "Refund requested"
        elif c.source == "comp":
            status = "Complimentary"
        elif c.status == "pending":
            status = "Processing"
        else:
            status = "Paid"
        rows.append({"c": c, "number": inv.get("number"), "pdf": inv.get("invoice_pdf"),
                     "view": inv.get("hosted_invoice_url") or c.receipt_url, "status": status,
                     "total": c.amount_cents, "currency": c.currency or "usd"})
    return rows


class Stripe:
    def __init__(self, cfg, http: httpx.Client | None = None):
        self.cfg = cfg
        self.http = http or httpx.Client(timeout=15)
        self._price: tuple[float, Price] | None = None

    @property
    def enabled(self) -> bool:
        c = self.cfg
        return bool(c.stripe_secret_key and c.stripe_webhook_secret and c.stripe_price_id)

    def _call(self, method: str, path: str, data=None, params=None) -> dict:
        try:
            r = self.http.request(method, f"{API}{path}", data=data, params=params,
                                  auth=(self.cfg.stripe_secret_key, ""))
        except httpx.HTTPError:
            raise BillingError("Couldn't reach Stripe. Try again in a minute.")
        body = r.json() if r.content else {}
        if r.status_code >= 300:
            msg = (body.get("error") or {}).get("message") or f"Stripe error {r.status_code}"
            raise BillingError(msg)
        return body

    def price(self) -> Price:
        """The listing price from Stripe (cached 10 minutes), so the amount shown always matches the charge."""
        if self._price and time.time() - self._price[0] < 600:
            return self._price[1]
        p = self._call("GET", f"/prices/{self.cfg.stripe_price_id}")
        if p.get("type") != "one_time" or p.get("unit_amount") is None:
            raise BillingError("STRIPE_PRICE_ID must be a one-time price with a fixed amount.")
        price = Price(int(p["unit_amount"]), p.get("currency", "usd"))
        self._price = (time.time(), price)
        return price

    def checkout(self, realtor: Realtor, success_url: str, cancel_url: str) -> str:
        """A Checkout page for one listing credit; returns its URL."""
        data = {
            "mode": "payment",
            "line_items[0][price]": self.cfg.stripe_price_id,
            "line_items[0][quantity]": "1",
            "client_reference_id": realtor.id,
            "metadata[realtor_id]": realtor.id,
            "payment_intent_data[metadata][realtor_id]": realtor.id,
            "payment_intent_data[description]": "Listgents: one listing",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "allow_promotion_codes": "true",
            "invoice_creation[enabled]": "true",  # a PDF invoice and receipt for their books
        }
        if realtor.stripe_customer_id:
            data["customer"] = realtor.stripe_customer_id
            data["saved_payment_method_options[payment_method_save]"] = "enabled"  # "save this card" box
        else:
            data["customer_email"] = realtor.email
            data["customer_creation"] = "always"
        return self._call("POST", "/checkout/sessions", data=data)["url"]

    # --- cards on file and invoices ---------------------------------------------------------------
    def ensure_customer(self, realtor: Realtor) -> str:
        """The agent's Stripe customer, created the first time they add a card or pay."""
        if not realtor.stripe_customer_id:
            c = self._call("POST", "/customers", data={"email": realtor.email, "name": realtor.name,
                                                       "metadata[realtor_id]": realtor.id})
            realtor.stripe_customer_id = c["id"]
        return realtor.stripe_customer_id

    def cards(self, customer: str) -> list["Card"]:
        cust = self._call("GET", f"/customers/{customer}")
        default = ((cust.get("invoice_settings") or {}).get("default_payment_method"))
        default = default.get("id") if isinstance(default, dict) else default
        pms = self._call("GET", f"/customers/{customer}/payment_methods", params={"type": "card", "limit": 20})
        out = []
        for pm in pms.get("data") or []:
            c = pm.get("card") or {}
            out.append(Card(pm["id"], (c.get("brand") or "card"), c.get("last4") or "????",
                            int(c.get("exp_month") or 0), int(c.get("exp_year") or 0), pm["id"] == default))
        if out and not any(c.default for c in out):
            out[0].default = True  # Stripe uses the newest card when none is set
        return sorted(out, key=lambda c: not c.default)

    def card_setup(self, realtor: Realtor) -> dict:
        """Start saving a card from our own form (Stripe's card fields). Returns the SetupIntent's client secret.
        Cards only, so the form shows card fields plus Apple Pay / Google Pay where the device has them
        (allowed_payment_method_types replaces payment_method_types in 2026-09-30.endive)."""
        si = self._call("POST", "/setup_intents", data={
            "customer": self.ensure_customer(realtor), "usage": "on_session",
            "allowed_payment_method_types[0]": "card",  # card + Apple/Google Pay (they ride on card); no Klarna etc.
            "metadata[realtor_id]": realtor.id, "metadata[purpose]": "add_card"})
        return {"id": si["id"], "client_secret": si["client_secret"]}

    def finish_card_setup(self, realtor: Realtor, setup_intent: str, make_default: bool) -> str | None:
        """The card form finished: check the SetupIntent is this agent's and succeeded. Returns the card's id."""
        si = self._call("GET", f"/setup_intents/{setup_intent}")
        cust = si.get("customer")
        cust = cust.get("id") if isinstance(cust, dict) else cust
        if cust != realtor.stripe_customer_id or si.get("status") != "succeeded":
            return None
        pm = si.get("payment_method")
        pm = pm.get("id") if isinstance(pm, dict) else pm
        if not pm:
            return None
        cards = self.cards(realtor.stripe_customer_id)
        if make_default or len(cards) <= 1:  # the first card is always the default
            self.make_default(realtor.stripe_customer_id, pm)
        try:  # so Checkout offers it when they pay for a listing
            self._call("POST", f"/payment_methods/{pm}", data={"allow_redisplay": "always"})
        except BillingError:
            pass
        return pm

    def add_card_checkout(self, realtor: Realtor, success_url: str, cancel_url: str) -> str:
        """A Stripe page where the agent adds a card (no charge); returns its URL."""
        return self._call("POST", "/checkout/sessions", data={
            # payment_method_types was removed for Checkout in API 2026-09-30.endive; allowed_* replaces it
            "mode": "setup", "customer": self.ensure_customer(realtor), "currency": "usd",
            "managed_payments[enabled]": "false",  # Managed Payments (on by default) refuses setup mode
            "allowed_payment_method_types[0]": "card", "client_reference_id": realtor.id,
            "metadata[realtor_id]": realtor.id, "metadata[purpose]": "add_card",
            "success_url": success_url, "cancel_url": cancel_url})["url"]

    def finish_add_card(self, realtor: Realtor, session_id: str) -> str | None:
        """After the add-card page: make the new card the default and show it at checkout. Returns its id."""
        s = self._call("GET", f"/checkout/sessions/{session_id}", params={"expand[]": ["setup_intent"]})
        if s.get("mode") != "setup" or s.get("customer") != realtor.stripe_customer_id:
            return None
        si = s.get("setup_intent") if isinstance(s.get("setup_intent"), dict) else {}
        pm = si.get("payment_method")
        pm = pm.get("id") if isinstance(pm, dict) else pm
        if not pm or si.get("status") != "succeeded":
            return None
        self.make_default(realtor.stripe_customer_id, pm)
        try:  # so Checkout offers it next time; older API versions don't have this field
            self._call("POST", f"/payment_methods/{pm}", data={"allow_redisplay": "always"})
        except BillingError:
            pass
        return pm

    def _own(self, customer: str, pm: str) -> dict:
        p = self._call("GET", f"/payment_methods/{pm}")
        if p.get("customer") != customer:
            raise BillingError("That card isn't on your account.")
        return p

    def make_default(self, customer: str, pm: str) -> None:
        self._own(customer, pm)
        self._call("POST", f"/customers/{customer}", data={"invoice_settings[default_payment_method]": pm})

    def remove_card(self, customer: str, pm: str) -> None:
        self._own(customer, pm)
        self._call("POST", f"/payment_methods/{pm}/detach")

    def invoices(self, customer: str) -> list[dict]:
        return self._call("GET", "/invoices", params={"customer": customer, "limit": 50}).get("data") or []

    def refund(self, payment_intent: str, credit_id: str) -> dict:
        return self._call("POST", "/refunds", data={"payment_intent": payment_intent, "reason": "requested_by_customer",
                                                    "metadata[credit_id]": credit_id})

    def session(self, session_id: str) -> dict:
        return self._call("GET", f"/checkout/sessions/{session_id}",
                          params={"expand[]": ["payment_intent.latest_charge", "invoice"]})


def verify_webhook(secret: str, header: str | None, body: bytes, tolerance: int = 300,
                   at: float | None = None) -> bool:
    """Stripe-Signature: t=<unix>,v1=<hex hmac of "t.body">."""
    if not secret or not header:
        return False
    parts: dict[str, list[str]] = {}
    for item in header.split(","):
        k, _, v = item.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        ts = int(parts["t"][0])
    except (KeyError, ValueError):
        return False
    if abs((at or time.time()) - ts) > tolerance:
        return False
    want = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(want, sig) for sig in parts.get("v1", []))


def sign_webhook(secret: str, body: bytes, at: int | None = None) -> str:
    """For tests and local tries: the header Stripe would send."""
    ts = at or int(time.time())
    return f"t={ts},v1=" + hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()


# --- allowance ----------------------------------------------------------------------------------------

def exempt(cfg, stripe: Stripe, realtor: Realtor) -> bool:
    """No paywall: billing not set up, demo accounts, and admins."""
    return (not stripe.enabled or realtor.email.lower().endswith("@example.com") or cfg.is_admin(realtor.email))


def listings_made(db: Session, realtor_id: str) -> int:
    """Listings the agent has, plus ones they deleted after something went out for them (so deleting and
    re-creating can't reuse the free listing)."""
    have = db.scalar(select(func.count()).select_from(CoordListing).where(
        CoordListing.realtor_id == realtor_id, CoordListing.stage != "draft")) or 0  # drafts are free
    gone = db.scalar(select(func.count()).select_from(Event).where(Event.realtor_id == realtor_id,
                                                                    Event.kind == "listing_deleted")) or 0
    return have + gone


def open_credits(db: Session, realtor_id: str) -> list[ListingCredit]:
    return db.scalars(select(ListingCredit).where(
        ListingCredit.realtor_id == realtor_id, ListingCredit.status.in_(("paid", "comped")),
        ListingCredit.listing_id.is_(None)).order_by(ListingCredit.created_at)).all()


@dataclass
class Allowance:
    exempt: bool
    made: int
    free: int
    credits: int

    @property
    def free_left(self) -> int:
        return max(self.free - self.made, 0)

    @property
    def can_create(self) -> bool:
        return self.exempt or self.free_left > 0 or self.credits > 0


def allowance(db: Session, cfg, stripe: Stripe, realtor: Realtor) -> Allowance:
    return Allowance(exempt(cfg, stripe, realtor), listings_made(db, realtor.id), cfg.free_listings,
                     len(open_credits(db, realtor.id)))


def use_credit(db: Session, cfg, stripe: Stripe, realtor: Realtor, listing: CoordListing) -> ListingCredit | None:
    """Call right after creating a listing. Uses a credit when the listing is past the free allowance."""
    if exempt(cfg, stripe, realtor) or listings_made(db, realtor.id) <= cfg.free_listings:
        return None
    credits = open_credits(db, realtor.id)
    if not credits:
        raise BillingError("No listing credit left.")
    c = credits[0]
    c.listing_id = listing.id
    log_event(db, "listing_credit_used", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              credit=c.id, source=c.source)
    return c


# --- recording payments ---------------------------------------------------------------------------------

def record_session(db: Session, s: dict, via: str) -> ListingCredit | None:
    """Turn a Checkout Session into a credit (once). Returns the credit, or None if it isn't ours or unpaid."""
    rid = s.get("client_reference_id") or (s.get("metadata") or {}).get("realtor_id")
    realtor = db.get(Realtor, rid) if rid else None
    if realtor is None or s.get("mode") != "payment":
        return None
    c = db.scalar(select(ListingCredit).where(ListingCredit.stripe_session_id == s["id"]))
    if c is None:
        c = ListingCredit(realtor_id=realtor.id, source="stripe", stripe_session_id=s["id"], status="pending")
        db.add(c)
    pi = s.get("payment_intent")
    pi_id = pi.get("id") if isinstance(pi, dict) else pi
    charge = (pi.get("latest_charge") if isinstance(pi, dict) else None) or {}
    inv = s.get("invoice") if isinstance(s.get("invoice"), dict) else {}
    c.payment_intent = pi_id or c.payment_intent
    c.amount_cents = s.get("amount_total") if s.get("amount_total") is not None else c.amount_cents
    c.currency = s.get("currency") or c.currency
    c.receipt_url = (inv or {}).get("hosted_invoice_url") or (charge.get("receipt_url") if isinstance(charge, dict)
                                                              else None) or c.receipt_url
    cust = s.get("customer")
    cust_id = cust.get("id") if isinstance(cust, dict) else cust
    if cust_id and not realtor.stripe_customer_id:
        realtor.stripe_customer_id = cust_id
    if s.get("payment_status") in ("paid", "no_payment_required") and c.status == "pending":
        c.status, c.paid_at = "paid", now()
        log_event(db, "listing_paid", via, realtor.id, None, credit=c.id, amount=c.amount_cents,
                  currency=c.currency, session=s["id"])
    db.flush()
    return c


def record_refund(db: Session, charge: dict) -> ListingCredit | None:
    pi = charge.get("payment_intent")
    c = db.scalar(select(ListingCredit).where(ListingCredit.payment_intent == pi)) if pi else None
    if c is None or not charge.get("refunded"):
        return c
    if c.status != "refunded":
        c.status = "refunded"
        c.refund_status, c.refund_decided_at = "refunded", c.refund_decided_at or now()
        log_event(db, "listing_refunded", "stripe", c.realtor_id, None, credit=c.id, listing_id=c.listing_id)
    return c


def comp(db: Session, admin: Realtor, realtor: Realtor, note: str = "") -> ListingCredit:
    c = ListingCredit(realtor_id=realtor.id, source="comp", status="comped", amount_cents=0, currency="usd",
                      note=(note or f"Comped by {admin.name}")[:200], paid_at=now())
    db.add(c)
    db.flush()
    log_event(db, "listing_comped", f"realtor:{admin.id}", realtor.id, None, credit=c.id)
    return c


def history(db: Session, realtor_id: str) -> list[ListingCredit]:
    return db.scalars(select(ListingCredit).where(ListingCredit.realtor_id == realtor_id,
                                                  ListingCredit.status != "pending")
                      .order_by(ListingCredit.created_at.desc())).all()


# --- refunds ------------------------------------------------------------------------------------------

REFUND_DAYS_USED = 7  # after creating the paid listing
REFUND_DAYS_UNUSED = 30  # after paying, for a credit not used yet


def refund_deadline(db: Session, c: ListingCredit):
    """When this payment stops being refundable, or None if it never was (comped, refunded, unpaid)."""
    if c.source != "stripe" or c.status != "paid" or not c.payment_intent:
        return None
    if c.listing_id:
        listing = db.get(CoordListing, c.listing_id)
        return listing.created_at + timedelta(days=REFUND_DAYS_USED) if listing else None
    return (c.paid_at or c.created_at) + timedelta(days=REFUND_DAYS_UNUSED)


def can_request_refund(db: Session, c: ListingCredit) -> bool:
    d = refund_deadline(db, c)
    return d is not None and now() <= d and c.refund_status in (None, "declined")


def request_refund(db: Session, realtor: Realtor, c: ListingCredit, reason: str) -> None:
    if c.realtor_id != realtor.id or not can_request_refund(db, c):
        raise BillingError("This payment can't be refunded anymore. Email us if something went wrong.")
    c.refund_status, c.refund_requested_at, c.refund_decided_at = "requested", now(), None
    c.refund_reason = (reason or "").strip()[:2000] or None
    log_event(db, "refund_requested", f"realtor:{realtor.id}", realtor.id, None, credit=c.id,
              listing_id=c.listing_id)


def issue_refund(db: Session, stripe: Stripe, admin: Realtor, c: ListingCredit) -> None:
    """Refund through Stripe. A refunded listing is paused so nothing more goes out for it."""
    if c.status == "refunded":
        return
    if c.source != "stripe" or not c.payment_intent:
        raise BillingError("Only card payments can be refunded.")
    stripe.refund(c.payment_intent, c.id)
    c.status, c.refund_status, c.refund_decided_at = "refunded", "refunded", now()
    if c.listing_id:
        from listgents.app import coordinator as co

        listing = db.get(CoordListing, c.listing_id)
        realtor = db.get(Realtor, c.realtor_id)
        if listing and not listing.paused_at:
            co.pause_listing(db, realtor, listing)
    log_event(db, "listing_refunded", f"realtor:{admin.id}", c.realtor_id, None, credit=c.id,
              listing_id=c.listing_id)


def decline_refund(db: Session, admin: Realtor, c: ListingCredit) -> None:
    c.refund_status, c.refund_decided_at = "declined", now()
    log_event(db, "refund_declined", f"realtor:{admin.id}", c.realtor_id, None, credit=c.id)


def refund_requests(db: Session) -> list[ListingCredit]:
    return db.scalars(select(ListingCredit).where(ListingCredit.refund_status == "requested")
                      .order_by(ListingCredit.refund_requested_at)).all()
