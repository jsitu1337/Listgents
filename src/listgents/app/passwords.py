"""Passwords for agent sign-in: hashing, rules, set-password links and login throttling.

Hashes use scrypt from the standard library. A set-password link (invite or reset) carries a
fingerprint of the current password hash, so it stops working the moment a password is set: every
link is single-use without storing tokens.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from listgents.app import secrets as sec
from listgents.app.db import Event, Realtor, log_event, now

MIN_LENGTH = 10
INVITE_TTL = 7 * 24 * 3600  # invite links last a week
RESET_TTL = 60 * 60  # reset links last an hour
LOCK_AFTER = 5  # failed sign-ins for one email ...
LOCK_WINDOW = timedelta(minutes=15)  # ... within this window lock it for the rest of the window
RESETS_PER_HOUR = 3

_N, _R, _P = 2 ** 14, 8, 1


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(digest)}"


def check_password(password: str, stored: str | None) -> bool:
    if not stored or not password:
        return False
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(_unb64(digest)))
        return hmac.compare_digest(got, _unb64(digest))
    except Exception:
        return False


def problem_with(password: str, confirm: str, email: str) -> str | None:
    """A plain-language reason the password can't be used, or None."""
    if len(password) < MIN_LENGTH:
        return f"Use at least {MIN_LENGTH} characters."
    if password != confirm:
        return "The two passwords don't match."
    if password.strip().lower() == (email or "").strip().lower():
        return "Pick something other than your email address."
    if len(set(password)) < 4:
        return "That's too easy to guess. Mix in a few different characters."
    return None


def _fingerprint(realtor: Realtor) -> str:
    return hashlib.sha256((realtor.password_hash or "none").encode()).hexdigest()[:12]


def set_password_token(app_secret: str, realtor: Realtor, ttl: int) -> str:
    return sec.sign(app_secret, "setpw", {"rid": realtor.id, "fp": _fingerprint(realtor)}, ttl)


def realtor_for_token(db: Session, app_secret: str, token: str) -> Realtor | None:
    data = sec.verify(app_secret, "setpw", token or "")
    realtor = db.get(Realtor, data["rid"]) if data else None
    if realtor is None or data.get("fp") != _fingerprint(realtor):
        return None  # expired, tampered, or already used
    return realtor


def set_password(db: Session, realtor: Realtor, password: str) -> None:
    first = realtor.password_hash is None
    realtor.password_hash = hash_password(password)
    realtor.password_set_at = now()
    realtor.session_epoch = (realtor.session_epoch or 0) + 1  # signs out other devices
    log_event(db, "password_set" if first else "password_changed", f"realtor:{realtor.id}", realtor.id, None)


def _recent(db: Session, kind: str, email: str, window: timedelta) -> int:
    return db.scalar(select(func.count()).select_from(Event).where(
        Event.kind == kind, Event.actor == f"login:{email}", Event.at > now() - window)) or 0


def locked(db: Session, email: str) -> bool:
    return _recent(db, "login_failed", email, LOCK_WINDOW) >= LOCK_AFTER


def record_failure(db: Session, email: str) -> None:
    log_event(db, "login_failed", f"login:{email}", None, None)


def may_send_reset(db: Session, email: str) -> bool:
    return _recent(db, "password_reset_sent", email, timedelta(hours=1)) < RESETS_PER_HOUR


def record_reset(db: Session, realtor: Realtor) -> None:
    log_event(db, "password_reset_sent", f"login:{realtor.email.lower()}", realtor.id, None)
