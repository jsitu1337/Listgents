"""Service configuration.

Every credential defaults to blank. A blank credential switches that part of
the system into a dummy mode instead of failing:

  ANTHROPIC_API_KEY blank      -> rule-based mock model (no API calls)
  POSTMARK_SERVER_TOKEN blank  -> email is logged to the outbox, not sent
  TWILIO_* blank               -> texts are logged to the outbox, not sent
  POSTMARK_INBOUND_* blank     -> inbound email webhook accepted without auth (DEV_MODE only)
  TWILIO_AUTH_TOKEN blank      -> inbound SMS webhook accepted without signature (DEV_MODE only)

Outside DEV_MODE, unauthenticated webhooks are refused and APP_SECRET is required.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEV_SECRET = "dev-only-insecure-secret-change-me"


def _env(name: str, default: str = "") -> str:
    """A blank value counts as unset, so `KEY=` in .env falls back to the default."""
    return os.environ.get(name, "").strip() or default


def _flag(name: str, default: bool) -> bool:
    v = _env(name)
    if not v:
        return default
    return v.lower() in {"1", "true", "yes", "on"}


@dataclass
class AppConfig:
    # --- core ---------------------------------------------------------
    dev_mode: bool = True
    app_base_url: str = "http://localhost:8000"
    app_secret: str = ""
    database_url: str = "sqlite:///./.listgents/listgents.db"
    run_worker_in_process: bool = True
    auto_migrate: bool = True  # apply pending migrations on start; off = refuse to start on an old schema
    sweep_minutes: int = 15  # how often the worker runs the proactive loop; 0 = never
    timezone: str = "America/Los_Angeles"  # how times are shown in the app

    # --- account and legal ----------------------------------------------
    legal_name: str = "Listgents"  # the company named in the Terms and Privacy Policy
    support_email: str = "support@listgents.com"
    governing_state: str = "California"

    # --- Claude -------------------------------------------------------
    anthropic_api_key: str = ""
    model: str = "claude-sonnet-5-5"

    # --- Postmark (email in and out) -------------------------------------
    postmark_server_token: str = ""
    postmark_inbound_user: str = ""
    postmark_inbound_password: str = ""
    # Your server's inbound address, e.g. "abc123@inbound.postmarkapp.com".
    # Each realtor's forwarding address becomes "abc123+<hash>@inbound.postmarkapp.com".
    postmark_inbound_address: str = ""
    default_from_email: str = ""

    # --- Resend (email in and out; preferred over Postmark when its key is set) ------
    resend_api_key: str = ""
    resend_webhook_secret: str = ""  # whsec_... from the webhook's page in Resend
    # Where vendor replies land, e.g. "reply@abc123.resend.app" or "reply@in.listgents.com".
    # Each realtor's address becomes "reply+<hash>@...".
    resend_inbound_address: str = ""
    notify_email: str = ""  # you: gets an email for each early-access request
    # Most a single listing may spend on paid APIs (Claude, Google, RentCast, texts, email), in dollars.
    listing_api_cap_usd: float = 40.0
    cost_alert_email: str = "jason@listgents.com"  # gets an email when a listing passes its API cap

    # --- Twilio (texts in and out) --------------------------------------
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_messaging_service_sid: str = ""

    # --- Follow Up Boss (system registration, per-realtor keys live in the DB)
    followupboss_system: str = ""
    # Lead response (Leads inbox, Briefing, Follow Up Boss). Off for the listing-coordinator pilot; the
    # code stays so it can come back. Defaults on here so older tests keep covering it; from_env reads
    # LEADS_ENABLED, which is off unless set.
    leads_enabled: bool = True
    admin_emails: str = ""
    rentcast_api_key: str = ""  # home details by address (public records); blank = agents type them in
    stripe_secret_key: str = ""  # billing is off until the key, webhook secret and price are all set
    stripe_webhook_secret: str = ""
    stripe_price_id: str = ""  # a one-time price: what each listing after the free ones costs
    stripe_publishable_key: str = ""  # pk_...: shows Stripe's card form in a pop-up; without it, a Stripe page
    free_listings: int = 1
    google_places_api_key: str = ""  # finds local vendors near a listing; blank = the feature is hidden
    vendor_searches_per_month: int = 500  # Google's Text Search (Enterprise) is free for the first 1,000 a month
    property_lookups_per_month: int = 45  # stay under the free plan's 50  # comma-separated; who can approve agents at /admin (falls back to NOTIFY_EMAIL)
    followupboss_system_key: str = ""

    warnings: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "AppConfig":
        try:
            from dotenv import load_dotenv

            load_dotenv()
        except ImportError:
            pass
        dev = _flag("DEV_MODE", True)
        cfg = cls(
            dev_mode=dev,
            app_base_url=_env("APP_BASE_URL", "http://localhost:8000").rstrip("/"),
            app_secret=_env("APP_SECRET"),
            database_url=_env("DATABASE_URL", "sqlite:///./.listgents/listgents.db"),
            run_worker_in_process=_flag("RUN_WORKER_IN_PROCESS", dev),
            auto_migrate=_flag("AUTO_MIGRATE", True),
            sweep_minutes=int(_env("SWEEP_MINUTES", "15")),
            timezone=_env("APP_TIMEZONE", "America/Los_Angeles"),
            legal_name=_env("LEGAL_NAME", "Listgents"),
            support_email=_env("SUPPORT_EMAIL", "support@listgents.com"),
            governing_state=_env("GOVERNING_STATE", "California"),
            anthropic_api_key=_env("ANTHROPIC_API_KEY"),
            model=_env("LISTGENTS_MODEL") or _env("REAL_AGENT_MODEL", "claude-sonnet-5-5"),  # old name still read
            postmark_server_token=_env("POSTMARK_SERVER_TOKEN"),
            postmark_inbound_user=_env("POSTMARK_INBOUND_USER"),
            postmark_inbound_password=_env("POSTMARK_INBOUND_PASSWORD"),
            postmark_inbound_address=_env("POSTMARK_INBOUND_ADDRESS"),
            default_from_email=_env("DEFAULT_FROM_EMAIL"),
            resend_api_key=_env("RESEND_API_KEY"),
            leads_enabled=_env("LEADS_ENABLED", "false").lower() in ("1", "true", "yes", "on"),
            admin_emails=_env("ADMIN_EMAILS"),
            rentcast_api_key=_env("RENTCAST_API_KEY"),
            property_lookups_per_month=int(_env("PROPERTY_LOOKUPS_PER_MONTH", "45") or 45),
            google_places_api_key=_env("GOOGLE_PLACES_API_KEY"),
            stripe_secret_key=_env("STRIPE_SECRET_KEY"),
            stripe_webhook_secret=_env("STRIPE_WEBHOOK_SECRET"),
            stripe_price_id=_env("STRIPE_PRICE_ID"),
            stripe_publishable_key=_env("STRIPE_PUBLISHABLE_KEY"),
            free_listings=int(_env("FREE_LISTINGS", "1") or 1),
            vendor_searches_per_month=int(_env("VENDOR_SEARCHES_PER_MONTH", "500") or 500),
            resend_webhook_secret=_env("RESEND_WEBHOOK_SECRET"),
            resend_inbound_address=_env("RESEND_INBOUND_ADDRESS"),
            notify_email=_env("NOTIFY_EMAIL"),
            listing_api_cap_usd=float(_env("LISTING_API_CAP_USD", "40") or 40),
            cost_alert_email=_env("COST_ALERT_EMAIL", "jason@listgents.com"),
            twilio_account_sid=_env("TWILIO_ACCOUNT_SID"),
            twilio_auth_token=_env("TWILIO_AUTH_TOKEN"),
            twilio_messaging_service_sid=_env("TWILIO_MESSAGING_SERVICE_SID"),
            followupboss_system=_env("FOLLOWUPBOSS_SYSTEM"),
            followupboss_system_key=_env("FOLLOWUPBOSS_SYSTEM_KEY"),
        )
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if not self.app_secret:
            if not self.dev_mode:
                raise RuntimeError("APP_SECRET is required when DEV_MODE is off.")
            self.app_secret = DEV_SECRET
            self.warnings.append("APP_SECRET is blank; using an insecure development secret.")
        if self.database_url.startswith("sqlite:///"):
            path = self.database_url.removeprefix("sqlite:///")
            if path and path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
        # Supabase and Heroku-style URLs; use the psycopg 3 driver.
        for prefix in ("postgres://", "postgresql://"):
            if self.database_url.startswith(prefix):
                self.database_url = "postgresql+psycopg://" + self.database_url.removeprefix(prefix)

    # --- which parts are live -----------------------------------------
    @property
    def llm_live(self) -> bool:
        return bool(self.anthropic_api_key)

    @property
    def email_send_live(self) -> bool:
        return bool(self.resend_api_key or self.postmark_server_token)

    def is_admin(self, email: str | None) -> bool:
        allowed = {e.strip().lower() for e in (self.admin_emails or self.notify_email or "").split(",") if e.strip()}
        return bool(email) and email.strip().lower() in allowed

    @property
    def email_provider(self) -> str:
        """resend | postmark | dry_run"""
        if self.resend_api_key:
            return "resend"
        return "postmark" if self.postmark_server_token else "dry_run"

    @property
    def inbound_address(self) -> str:
        return self.resend_inbound_address or self.postmark_inbound_address

    @property
    def sms_send_live(self) -> bool:
        return bool(self.twilio_account_sid and self.twilio_auth_token)

    @property
    def postmark_webhook_auth(self) -> bool:
        return bool(self.postmark_inbound_user and self.postmark_inbound_password)

    @property
    def twilio_webhook_auth(self) -> bool:
        return bool(self.twilio_auth_token)

    def integration_status(self) -> list[dict]:
        return [
            {"name": "Claude (reading replies and drafting)", "live": self.llm_live,
             "dummy": "Rule-based mock model, no API calls", "needs": "ANTHROPIC_API_KEY"},
            {"name": f"Email sending ({'Resend' if self.resend_api_key else 'Postmark'})", "live": self.email_send_live,
             "dummy": "Logged to the outbox, not sent", "needs": "RESEND_API_KEY, DEFAULT_FROM_EMAIL"},
            {"name": "Text sending (Twilio)", "live": self.sms_send_live,
             "dummy": "Logged to the outbox, not sent", "needs": "TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN"},
            {"name": "Inbound email webhook auth", "live": bool(self.resend_webhook_secret) or self.postmark_webhook_auth,
             "dummy": "Accepted without auth (dev mode only)", "needs": "RESEND_WEBHOOK_SECRET"},
            {"name": "Inbound text webhook signature", "live": self.twilio_webhook_auth,
             "dummy": "Accepted without signature (dev mode only)", "needs": "TWILIO_AUTH_TOKEN"},
        ] + ([{"name": "Follow Up Boss system headers", "live": bool(self.followupboss_system),
               "dummy": "CRM data comes from the local database", "needs": "FOLLOWUPBOSS_SYSTEM, FOLLOWUPBOSS_SYSTEM_KEY"}]
             if self.leads_enabled else [])

    def inbound_address_for(self, mailbox_hash: str) -> str:
        if not self.inbound_address or "@" not in self.inbound_address:
            return f"leads+{mailbox_hash}@inbound.example (set RESEND_INBOUND_ADDRESS)"
        local, domain = self.inbound_address.split("@", 1)
        return f"{local}+{mailbox_hash}@{domain}"
