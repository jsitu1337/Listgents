"""Bulk vendor import: pasted lines or a CSV export (phone contacts, a spreadsheet, a CRM).

Each row is: name, company, trade, email, phone, preferred. A header row with those words is
recognized and may put the columns in any order. Trades are matched loosely ("Painting",
"house cleaner", "Termite"). Rows that can't be used come back with a reason instead of
being guessed at.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from listgents.app.coordinator import TRADES
from listgents.app.db import Vendor
from listgents.app.seed import e164
from listgents.app.coordinator import parse_areas

COLUMNS = ["name", "company", "trade", "email", "phone", "preferred", "areas"]
HEADER_WORDS = {"name": "name", "contact": "name", "company": "company", "business": "company",
                "trade": "trade", "service": "trade", "category": "trade", "type": "trade",
                "email": "email", "e-mail": "email", "phone": "phone", "mobile": "phone", "cell": "phone",
                "preferred": "preferred", "favorite": "preferred", "cities": "areas", "city": "areas",
                "areas": "areas", "area": "areas", "service area": "areas", "service areas": "areas",
                "cities served": "areas", "service cities": "areas"}
# Most specific first: "pest inspection" must not become "inspector".
SYNONYMS = [
    ("pest", "pest_inspector"), ("termite", "pest_inspector"),
    ("roof", "roofer"),
    ("sewer", "plumber"), ("plumb", "plumber"),
    ("electric", "electrician"),
    ("inspect", "inspector"),
    ("handy", "handyman"), ("repair", "handyman"),
    ("paint", "painter"),
    ("floor", "flooring"), ("hardwood", "flooring"), ("tile", "flooring"),
    ("carpet", "carpet_cleaner"),
    ("window", "window_washer"),
    ("pressure", "pressure_washer"), ("power wash", "pressure_washer"), ("powerwash", "pressure_washer"),
    ("junk", "junk_removal"), ("haul", "junk_removal"), ("removal", "junk_removal"),
    ("landscap", "landscaper"), ("garden", "landscaper"), ("yard", "landscaper"), ("lawn", "landscaper"),
    ("stag", "stager"),
    ("photo", "photographer"), ("video", "photographer"), ("media", "photographer"), ("3d", "photographer"),
    ("sign", "sign_installer"), ("lockbox", "sign_installer"),
    ("clean", "cleaner"), ("maid", "cleaner"),
]
YES = {"y", "yes", "true", "1", "x", "preferred", "★", "*"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def match_trade(raw: str | None) -> str | None:
    t = (raw or "").strip().lower()
    if not t:
        return None
    if t in TRADES:
        return t
    for key, label in TRADES.items():
        if t == label.lower() or t == key.replace("_", " "):
            return key
    for word, key in SYNONYMS:
        if word in t:
            return key
    return None


@dataclass
class ImportResult:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    skipped: list[tuple[int, str, str]] = field(default_factory=list)  # (row number, text, reason)

    def summary(self) -> str:
        bits = []
        if self.added:
            bits.append(f"Added {len(self.added)} vendor{'s' if len(self.added) != 1 else ''}")
        if self.updated:
            bits.append(f"updated {len(self.updated)} already on your list")
        if self.skipped:
            bits.append(f"skipped {len(self.skipped)} row{'s' if len(self.skipped) != 1 else ''}")
        return (", ".join(bits) + ".") if bits else "Nothing to import."


def _rows(text: str) -> list[list[str]]:
    text = text.lstrip("﻿").strip()
    if not text:
        return []
    sample = text[:2000]
    delim = "\t" if sample.count("\t") > sample.count(",") else ","
    return [[c.strip() for c in row] for row in csv.reader(io.StringIO(text), delimiter=delim) if any(c.strip() for c in row)]


def parse(text: str) -> tuple[list[dict], list[tuple[int, str, str]]]:
    rows = _rows(text)
    if not rows:
        return [], []
    order = COLUMNS
    first = [c.lower() for c in rows[0]]
    if sum(1 for c in first if c in HEADER_WORDS) >= 2:
        order = [HEADER_WORDS.get(c, "") for c in first]
        rows = rows[1:]
        start = 2
    else:
        start = 1
    good, bad = [], []
    for n, row in enumerate(rows, start):
        rec = {k: "" for k in COLUMNS}
        for col, val in zip(order, row):
            if col:
                rec[col] = val
        line = ", ".join(row)
        if not rec["name"] and not rec["company"]:
            bad.append((n, line, "no name"))
            continue
        trade = match_trade(rec["trade"])
        if not trade:
            bad.append((n, line, f"couldn't tell the trade from \"{rec['trade']}\"" if rec["trade"] else "no trade"))
            continue
        email = rec["email"].lower()
        if email and not EMAIL_RE.match(email):
            bad.append((n, line, f"\"{rec['email']}\" isn't an email address"))
            continue
        phone = e164(rec["phone"]) if rec["phone"] else None
        if rec["phone"] and (not phone or len(phone) < 11):
            bad.append((n, line, f"\"{rec['phone']}\" isn't a phone number"))
            continue
        if not email and not phone:
            bad.append((n, line, "no email or phone, so the agent couldn't reach them"))
            continue
        good.append({"name": rec["name"] or rec["company"], "company": rec["company"] or None, "trade": trade,
                     "email": email or None, "phone": phone,
                     "preferred": rec["preferred"].strip().lower() in YES,
                     "areas": parse_areas(rec["areas"]) or None})
    return good, bad


def import_vendors(db: Session, realtor_id: str, text: str, prefers_text: bool = False) -> ImportResult:
    good, bad = parse(text)
    result = ImportResult(skipped=bad)
    for r in good:
        conds = [c for c in ((Vendor.email == r["email"]) if r["email"] else None,
                             (Vendor.phone == r["phone"]) if r["phone"] else None) if c is not None]
        existing = db.scalar(select(Vendor).where(Vendor.realtor_id == realtor_id, or_(*conds))) if conds else None
        if existing:
            existing.trade = r["trade"]
            existing.company = r["company"] or existing.company
            existing.preferred = existing.preferred or r["preferred"]
            existing.email = existing.email or r["email"]
            existing.phone = existing.phone or r["phone"]
            existing.service_areas = r["areas"] or existing.service_areas
            existing.removed_at = None  # re-adding someone puts them back on the list
            result.updated.append(existing.company or existing.name)
            continue
        prefers = "sms" if (prefers_text and r["phone"]) or not r["email"] else "email"
        db.add(Vendor(realtor_id=realtor_id, name=r["name"], company=r["company"], trade=r["trade"],
                      email=r["email"], phone=r["phone"], preferred=r["preferred"], prefers=prefers,
                      service_areas=r["areas"]))
        result.added.append(r["company"] or r["name"])
    db.flush()
    return result
