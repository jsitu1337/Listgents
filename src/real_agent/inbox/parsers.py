"""Turn raw inbound messages (lead emails, texts) into Inquiry records.

Lead portals email the realtor a notification for each inquiry. The realtor
forwards those to us (or we read a connected inbox), and we parse them here.

IMPORTANT: the email layouts below are modeled on the common "Label: value"
structure of lead notifications. Before going live, collect real Zillow and
Realtor.com lead emails and add them as test fixtures; portals change their
templates without notice, so the parsers fall back to a generic parser and,
failing that, to treating the whole email as the message.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime

from real_agent.models import Inquiry


@dataclass
class RawEmail:
    from_addr: str
    subject: str
    body: str
    received_at: datetime
    reply_to: str | None = None


@dataclass
class RawSMS:
    from_number: str
    body: str
    received_at: datetime


SOURCE_SENDERS = {
    "zillow": ("zillow.com", "trulia.com"),
    "realtor_com": ("realtor.com",),
}

_FIELD_PATTERNS = {
    "name": r"(?:name|from|contact)",
    "email": r"(?:e-?mail(?: address)?)",
    "phone": r"(?:phone(?: number)?|mobile|cell)",
    "message": r"(?:message|comments?|inquiry|question)",
    "property_address": r"(?:property|address|listing|regarding|property address)",
}

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(r"(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
_URL_RE = re.compile(r"https?://\S+")
# "about 1418 Pacific Ave, Alameda, CA 94501" or "1418 Pacific Ave"
_ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+(?:[A-Z][\w.]*\s){1,4}"
    r"(?:Ave|Avenue|St|Street|Blvd|Boulevard|Rd|Road|Dr|Drive|Ct|Court|Ln|Lane|Way|Pl|Place|Ter|Terrace)\b"
    r"(?:\s*#\s*\w+)?"
)


def detect_source(email: RawEmail) -> str:
    sender = email.from_addr.lower()
    for source, domains in SOURCE_SENDERS.items():
        if any(sender.endswith("@" + d) or sender.endswith("." + d) for d in domains):
            return source
    return "email"


def _labeled_fields(body: str) -> dict[str, str]:
    """Pull 'Label: value' lines. Message can span lines until the next label or blank line."""
    fields: dict[str, str] = {}
    lines = body.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        matched = False
        for key, pat in _FIELD_PATTERNS.items():
            m = re.match(rf"^{pat}\s*:\s*(.*)$", line, re.IGNORECASE)
            if not m or key in fields:
                continue
            value = m.group(1).strip()
            if key == "message":
                # message continues on following lines until a blank line or another label
                extra = []
                j = i + 1
                while j < len(lines) and lines[j].strip() and not re.match(r"^[A-Za-z][\w\s-]{0,25}:\s", lines[j].strip()):
                    extra.append(lines[j].strip())
                    j += 1
                value = " ".join([value, *extra]).strip()
                i = j - 1
            if value:
                fields[key] = value
            matched = True
            break
        i += 1
    return fields


def _stable_id(prefix: str, *parts: str) -> str:
    return prefix + "_" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:10]


def parse_email(email: RawEmail) -> Inquiry:
    source = detect_source(email)
    fields = _labeled_fields(email.body)

    message = fields.get("message")
    if not message:
        # No labeled message: use the body minus obvious footer noise.
        message = email.body.split("\n--")[0].strip()

    lead_email = fields.get("email")
    if lead_email:
        m = _EMAIL_RE.search(lead_email)
        lead_email = m.group(0) if m else None
    if not lead_email and source == "email":
        # A direct email: the sender is the lead.
        lead_email = (email.reply_to or email.from_addr) or None
    if not lead_email and email.reply_to:
        lead_email = email.reply_to

    phone = fields.get("phone")
    if phone:
        m = _PHONE_RE.search(phone)
        phone = normalize_phone(m.group(0)) if m else None

    address = fields.get("property_address")
    if address:
        m = _ADDRESS_RE.search(address)
        address = m.group(0).strip() if m else address
    else:
        m = _ADDRESS_RE.search(email.subject) or _ADDRESS_RE.search(email.body)
        address = m.group(0).strip() if m else None

    url = _URL_RE.search(email.body)

    return Inquiry(
        id=_stable_id("inq", email.from_addr, email.subject, email.received_at.isoformat()),
        source=source,
        channel="email",
        received_at=email.received_at,
        message=message,
        name=fields.get("name"),
        email=lead_email,
        phone=phone,
        property_address=address,
        property_url=url.group(0).rstrip(".,)") if url else None,
        subject=email.subject,
        # Portal forms usually carry a texting consent checkbox; we can't see it in the
        # email, so treat email leads as NOT consented to SMS until confirmed.
        sms_consent=False,
    )


def parse_sms(sms: RawSMS) -> Inquiry:
    m = _ADDRESS_RE.search(sms.body)
    return Inquiry(
        id=_stable_id("sms", sms.from_number, sms.received_at.isoformat()),
        source="sms",
        channel="sms",
        received_at=sms.received_at,
        message=sms.body.strip(),
        phone=normalize_phone(sms.from_number),
        property_address=m.group(0).strip() if m else None,
        sms_consent=True,  # they texted us first; replying in-thread is expected
    )


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return raw.strip()
