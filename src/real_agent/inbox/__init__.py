"""Inbound inquiry handling: parse, triage, draft, guard, send or queue."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from real_agent.inbox.parsers import RawEmail, RawSMS, parse_email, parse_sms
from real_agent.models import Inquiry

DEFAULT_INQUIRIES_PATH = Path(__file__).resolve().parents[3] / "data" / "sample_inquiries.json"


def load_inquiries(path: str | Path = DEFAULT_INQUIRIES_PATH) -> list[Inquiry]:
    """Load a JSON file of raw emails and texts and parse them into inquiries."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    inquiries = []
    for e in raw.get("emails", []):
        inquiries.append(parse_email(RawEmail(**{**e, "received_at": datetime.fromisoformat(e["received_at"])})))
    for s in raw.get("sms", []):
        inquiries.append(parse_sms(RawSMS(**{**s, "received_at": datetime.fromisoformat(s["received_at"])})))
    return sorted(inquiries, key=lambda i: i.received_at)
