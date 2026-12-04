"""Small crypto helpers: encrypt stored API keys and sign login/session tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from cryptography.fernet import Fernet


def _fernet(app_secret: str) -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(("enc:" + app_secret).encode()).digest())
    return Fernet(key)


def encrypt(app_secret: str, value: str) -> str:
    return _fernet(app_secret).encrypt(value.encode()).decode()


def decrypt(app_secret: str, token: str) -> str:
    return _fernet(app_secret).decrypt(token.encode()).decode()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(app_secret: str, purpose: str, data: dict, ttl_seconds: int) -> str:
    payload = {"p": purpose, "d": data, "exp": int(time.time()) + ttl_seconds}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    mac = hmac.new(app_secret.encode(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64(mac)}"


def short_sign(app_secret: str, purpose: str, ident: str, ttl_seconds: int) -> str:
    """A compact signed token for links in text messages: '<id>.<expiry>.<mac>' (~56 characters)."""
    exp = _b36(int(time.time()) + ttl_seconds)
    body = f"{ident}.{exp}"
    mac = hmac.new(app_secret.encode(), f"{purpose}:{body}".encode(), hashlib.sha256).digest()[:12]
    return f"{body}.{_b64(mac)}"


def short_verify(app_secret: str, purpose: str, token: str) -> str | None:
    """The id inside a short_sign token, or None if it's forged, for another purpose, or expired."""
    try:
        ident, exp, mac = token.split(".")
        expected = hmac.new(app_secret.encode(), f"{purpose}:{ident}.{exp}".encode(), hashlib.sha256).digest()[:12]
        if not hmac.compare_digest(_unb64(mac), expected) or int(exp, 36) < time.time():
            return None
        return ident
    except Exception:
        return None


def _b36(n: int) -> str:
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = chars[r] + out
    return out or "0"


def verify(app_secret: str, purpose: str, token: str) -> dict | None:
    try:
        body, mac = token.split(".", 1)
        expected = hmac.new(app_secret.encode(), body.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(mac), expected):
            return None
        payload = json.loads(_unb64(body))
        if payload.get("p") != purpose or payload.get("exp", 0) < time.time():
            return None
        return payload["d"]
    except Exception:
        return None


def mask(value: str | None) -> str:
    if not value:
        return ""
    return "•" * 6 + value[-4:] if len(value) > 4 else "•" * len(value)
