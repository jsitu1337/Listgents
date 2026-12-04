"""Resend: send email, fetch received email, and check webhook signatures.

Receiving works in two steps. Resend POSTs an `email.received` event that carries the
email's id, addresses and subject but no body; we then GET /emails/receiving/{id} for the
text, HTML and headers, and hand the result to the same pipeline Postmark used.

Webhooks are signed the Standard Webhooks way (Resend uses Svix): the secret is
"whsec_" + base64 key, the signed content is "{svix-id}.{svix-timestamp}.{raw body}",
HMAC-SHA256, base64, and the svix-signature header holds space-separated "v1,<sig>" entries.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from email.utils import parseaddr

import httpx

API = "https://api.resend.com"
TOLERANCE_S = 5 * 60  # reject webhooks older or newer than five minutes (replays)


class ResendError(RuntimeError):
    pass


class ResendClient:
    def __init__(self, api_key: str, http: httpx.Client | None = None):
        self.api_key = api_key
        self.http = http or httpx.Client(base_url=API, timeout=15)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    @staticmethod
    def _error(r: httpx.Response) -> ResendError:
        try:
            data = r.json()
        except Exception:
            data = {}
        msg = data.get("message") or data.get("name") or r.text[:200]
        return ResendError(f"Resend {r.status_code}: {msg}")

    def send(self, msg) -> str:
        """`msg` is a senders.Outgoing. Returns Resend's email id."""
        body = {"from": msg.from_, "to": [msg.to], "subject": msg.subject or "", "text": msg.body}
        if msg.reply_to:
            body["reply_to"] = msg.reply_to
        r = self.http.post(f"{API}/emails", headers=self._headers(), json=body)
        if r.status_code >= 300:
            raise self._error(r)
        return r.json().get("id", "")

    def get_received(self, email_id: str) -> dict:
        r = self.http.get(f"{API}/emails/receiving/{email_id}", headers=self._headers())
        if r.status_code >= 300:
            raise self._error(r)
        return r.json()


def verify_webhook(secret: str, headers, body: bytes, now: float | None = None) -> bool:
    """True when the svix-* headers prove Resend sent exactly this body, recently."""
    msg_id, ts, sigs = (headers.get("svix-id"), headers.get("svix-timestamp"), headers.get("svix-signature"))
    if not (secret and msg_id and ts and sigs):
        return False
    try:
        sent_at = int(ts)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - sent_at) > TOLERANCE_S:
        return False
    key = secret.split("_", 1)[1] if secret.startswith("whsec_") else secret
    try:
        key_bytes = base64.b64decode(key)
    except Exception:
        return False
    signed = f"{msg_id}.{ts}.".encode() + body
    expected = base64.b64encode(hmac.new(key_bytes, signed, hashlib.sha256).digest()).decode()
    for part in sigs.split():
        version, _, sig = part.partition(",")
        if version == "v1" and hmac.compare_digest(sig, expected):
            return True
    return False


def sign_webhook(secret: str, msg_id: str, ts: int, body: bytes) -> str:
    """For tests and local tools: the svix-signature value Resend would send."""
    key = base64.b64decode(secret.split("_", 1)[1] if secret.startswith("whsec_") else secret)
    sig = base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    return f"v1,{sig}"


def _addresses(value) -> list[str]:
    if not value:
        return []
    items = value if isinstance(value, list) else [value]
    return [parseaddr(x)[1].lower() for x in items if isinstance(x, str) and parseaddr(x)[1]]


def mailbox_hash(email: dict, inbound_address: str) -> str | None:
    """The +hash on whichever recipient is our inbound address ("reply+<hash>@domain")."""
    if not inbound_address or "@" not in inbound_address:
        return None
    local, domain = inbound_address.lower().split("@", 1)
    for addr in _addresses(email.get("to")) + _addresses(email.get("received_for")) + _addresses(email.get("cc")):
        a_local, _, a_domain = addr.partition("@")
        if a_domain == domain and a_local.startswith(local + "+"):
            return a_local[len(local) + 1:] or None
    return None


def to_inbound_payload(email: dict, inbound_address: str) -> dict:
    """A received Resend email in the shape the inbound pipeline reads (Postmark's field names)."""
    headers = email.get("headers") or {}
    from_raw = headers.get("from") or email.get("from") or ""
    name, addr = parseaddr(from_raw)
    reply_to = email.get("reply_to") or []
    return {
        "MessageID": email.get("message_id") or email.get("id"),
        "From": from_raw,
        "FromFull": {"Email": addr or email.get("from") or "", "Name": name},
        "To": ", ".join(email.get("to") or []),
        "MailboxHash": mailbox_hash(email, inbound_address),
        "Subject": email.get("subject") or "",
        "TextBody": email.get("text") or "",
        "HtmlBody": email.get("html") or "",
        "ReplyTo": reply_to[0] if isinstance(reply_to, list) and reply_to else (reply_to or ""),
        "Date": email.get("created_at"),
        "ResendId": email.get("id"),
        "Authentication": email.get("authentication") or {},
    }
