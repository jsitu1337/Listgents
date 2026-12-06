"""What the agent tells the coordinator about a home, and the prep it suggests from that.

The agent pastes notes or uploads an inspection report or disclosures. The coordinator reads it and suggests
checklist items to add, details to pass to each vendor, and heads-ups for the team. Nothing changes until the
agent applies a suggestion; vendor details they apply go out with that vendor's quote requests.
"""

from __future__ import annotations

import io
import json
import re
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from listgents.app import coordinator as co
from listgents.app.property_data import summary as home_summary
from listgents.app.db import CoordListing, CoordTask, Realtor, log_event, now
from listgents.prompts import load as load_prompt

MAX_CHARS = 60_000  # about 15k tokens: a long inspection report fits
MAX_UPLOAD = 15 * 1024 * 1024
MAX_EACH = 8
SYSTEM = load_prompt("listing_context")

TOOL = {
    "name": "suggest_prep",
    "description": "Record prep suggestions for this listing from the agent's notes.",
    "input_schema": {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "Two or three plain sentences."},
            "add": {"type": "array", "items": {"type": "object", "properties": {
                "item": {"type": "string", "description": "Catalog key not on the plan yet."},
                "reason": {"type": "string"},
                "vendor_note": {"type": "string", "description": "Details for the vendor, or empty."}},
                "required": ["item", "reason"]}},
            "note": {"type": "array", "items": {"type": "object", "properties": {
                "item": {"type": "string", "description": "Catalog key on the plan."},
                "vendor_note": {"type": "string"},
                "reason": {"type": "string"}},
                "required": ["item", "vendor_note"]}},
            "watch": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "add", "note", "watch"],
    },
}


class ContextError(ValueError):
    pass


def extract_text(filename: str, data: bytes) -> str:
    """Text from an uploaded PDF or text file."""
    if len(data) > MAX_UPLOAD:
        raise ContextError("That file is over 15 MB. Upload a smaller copy or paste the key findings.")
    name = (filename or "").lower()
    if name.endswith(".pdf") or data[:5] == b"%PDF-":
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
        except Exception:  # noqa: BLE001 - any unreadable PDF gets the same answer
            raise ContextError("Couldn't open that PDF. Try another copy, or paste the key findings.")
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if len(text) < 40:
            raise ContextError("That PDF looks like scanned images, so there's no text to read. Paste the key "
                               "findings instead.")
        return text
    if name.endswith((".txt", ".md", ".csv")) or not name:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("latin-1")
    raise ContextError("Upload a PDF or a text file.")


def add_text(listing: CoordListing, text: str, source: str | None = None) -> None:
    text = (text or "").strip()
    if not text:
        return
    block = f"--- From {source} ---\n{text}" if source else text
    merged = f"{listing.context.rstrip()}\n\n{block}" if listing.context else block
    if len(merged) > MAX_CHARS:
        raise ContextError(f"That's more than the coordinator can read at once ({MAX_CHARS // 1000}k characters). "
                           "Trim the notes or upload only the summary pages.")
    listing.context = merged


def _plan(db: Session, listing: CoordListing) -> dict[str, CoordTask]:
    return {t.key: t for t in db.scalars(select(CoordTask).where(CoordTask.listing_id == listing.id))
            if t.status != "skipped"}


def payload(db: Session, listing: CoordListing) -> dict:
    plan = _plan(db, listing)
    return {
        "home": {"address": listing.address, "city": listing.city, "summary": home_summary(listing) or None},
        "catalog": [{"key": i.key, "title": i.title, "trade": co.TRADES.get(i.trade) if i.trade else None,
                     "on_plan": i.key in plan, "details_vendor_gets": plan[i.key].notes if i.key in plan else None}
                    for i in co.OPTIONAL],
        "notes": listing.context or "",
    }


def _clean(data: dict, db: Session, listing: CoordListing) -> tuple[str, list[dict]]:
    plan = _plan(db, listing)
    out, seen = [], set()

    def sid():
        return secrets.token_hex(4)

    def text(v, n=400):
        return re.sub(r"\s+", " ", str(v or "")).strip()[:n]

    adding = set()
    for a in (data.get("add") or [])[:MAX_EACH]:
        k = a.get("item")
        if k not in co.ITEMS or co.ITEMS[k].group == "core" or k in plan or ("add", k) in seen:
            continue
        seen.add(("add", k))
        adding.add(k)
        out.append({"id": sid(), "kind": "add", "key": k, "reason": text(a.get("reason"), 240),
                    "note": text(a.get("vendor_note")) if co.ITEMS[k].trade else "", "status": "new"})
    for n in (data.get("note") or [])[:MAX_EACH]:
        k, note = n.get("item"), text(n.get("vendor_note"))
        if k not in co.ITEMS or not co.ITEMS[k].trade or not note or ("note", k) in seen:
            continue
        if k in adding:  # fold into the add suggestion
            for s in out:
                if s["kind"] == "add" and s["key"] == k and not s["note"]:
                    s["note"] = note
            continue
        if k not in plan:
            continue
        have = (plan[k].notes or "").lower()
        if note.lower() in have:
            continue
        seen.add(("note", k))
        out.append({"id": sid(), "kind": "note", "key": k, "reason": text(n.get("reason"), 240), "note": note,
                    "status": "new"})
    for w in (data.get("watch") or [])[:MAX_EACH]:
        w = text(w, 240)
        if w:
            out.append({"id": sid(), "kind": "watch", "key": None, "reason": w, "note": "", "status": "new"})
    return text(data.get("summary"), 700), out


def read(db: Session, svc, realtor: Realtor, listing: CoordListing) -> list[dict]:
    """Have the coordinator read the notes and replace its open suggestions with fresh ones."""
    from listgents.app.service import llm_settings
    from listgents.inbox.llm import call_structured

    if not (listing.context or "").strip():
        listing.context_summary, listing.context_suggestions, listing.context_read_at = None, None, None
        return []
    from listgents.app.costs import metered

    with metered(db, realtor.id, listing.id, "context_read"):
        data, _ = call_structured(svc.llm, llm_settings(svc.cfg), system=SYSTEM,
                                  user=json.dumps(payload(db, listing)), tool=TOOL, max_tokens=2500)
    summary, fresh = _clean(data, db, listing)
    done = [s for s in (listing.context_suggestions or []) if s["status"] != "new"]
    listing.context_summary = summary or None
    listing.context_suggestions = done + fresh
    listing.context_read_at = now()
    log_event(db, "context_read", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
              add=[s["key"] for s in fresh if s["kind"] == "add"],
              note=[s["key"] for s in fresh if s["kind"] == "note"], watch=sum(s["kind"] == "watch" for s in fresh))
    return fresh


def open_suggestions(listing: CoordListing) -> list[dict]:
    order = {"add": 0, "note": 1, "watch": 2}
    return sorted((s for s in (listing.context_suggestions or []) if s["status"] == "new"),
                  key=lambda s: order.get(s["kind"], 3))


def _find(listing: CoordListing, sid: str) -> dict:
    for s in listing.context_suggestions or []:
        if s["id"] == sid:
            return s
    raise ContextError("That suggestion is gone. Refresh the page.")


def _set(listing: CoordListing, sid: str, status: str) -> None:
    listing.context_suggestions = [{**s, "status": status} if s["id"] == sid else s
                                   for s in listing.context_suggestions or []]


def apply(db: Session, realtor: Realtor, listing: CoordListing, sid: str, today=None, svc=None,
          note: str | None = None) -> str:
    """Apply one suggestion; returns a line for the agent. `note` is the agent's edit of the vendor details."""
    s = _find(listing, sid)
    if s["status"] != "new":
        return "Already done."
    item = co.ITEMS.get(s["key"] or "")
    note = (note if note is not None else s["note"]).strip()
    if s["kind"] == "add" and item:
        plan = _plan(db, listing)
        wanted = {k for k in plan if k in co.SCOPE_OPTIONS} | {item.key}
        co.set_checklist(db, realtor, listing, wanted, {item.key: note} if note else {}, today, svc=svc)
        _set(listing, sid, "applied")
        log_event(db, "context_applied", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
                  what="add", item=item.key)
        return f"Added {item.title.lower()} to the plan." + (" The vendor details go with the quote request."
                                                             if note and item.trade else "")
    if s["kind"] == "note" and item:
        t = _plan(db, listing).get(item.key)
        if t is None:
            raise ContextError(f"{item.title} isn't on the plan anymore.")
        if note and note.lower() not in (t.notes or "").lower():
            t.notes = f"{t.notes.rstrip()}\n{note}" if t.notes else note
        _set(listing, sid, "applied")
        log_event(db, "context_applied", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id,
                  what="note", item=item.key)
        who = co.TRADES.get(item.trade, "vendor").lower()
        return f"Added to the {who}'s details for {item.title.lower()}. Requests from now on include it."
    _set(listing, sid, "applied")
    return "Noted."


def dismiss(db: Session, realtor: Realtor, listing: CoordListing, sid: str) -> None:
    _find(listing, sid)
    _set(listing, sid, "dismissed")
    log_event(db, "context_dismissed", f"realtor:{realtor.id}", realtor.id, None, listing_id=listing.id, id=sid)


# --- the stand-in when Claude isn't connected: keyword rules -------------------------------------------

RULES = [  # (pattern, item) - most specific first
    (r"\broof\b.*\b(leak|missing|damaged|worn|end of life|replace)|\b(leak|stain)\w*\b.*\bceiling", "roof_repair"),
    (r"\broof\b", "roof_insp"),
    (r"termite|wood[- ]destroying|dry ?rot|\bpests?\b|rodent", "pest"),
    (r"sewer|lateral", "sewer"),
    (r"outlet|gfci|electrical|wiring|breaker|panel|light fixture", "electrical"),
    (r"leak|faucet|drip|plumbing|water heater|toilet|drain", "plumbing"),
    (r"peeling|exterior paint|siding|fading|trim paint", "ext_paint"),
    (r"scuff|\bpaint|walls?\b.*(mark|stain|crack)", "paint"),
    (r"carpet", "carpet_clean"),
    (r"hardwood|floor(ing|s)?\b|scratch", "floors"),
    (r"leaving (behind|the)|furniture left|junk|debris|haul", "junk"),
    (r"overgrown|weeds|yard|lawn|landscap|hedges?", "landscaping"),
    (r"driveway|moss|walkway|patio stain|pressure wash", "power_wash"),
    (r"window", "windows"),
    (r"vacant|empty house|moved out|no furniture", "staging"),
    (r"(door|cabinet|hinge|handle|caulk|drywall|patch|hole)", "repairs"),
]
WATCH = r"\b(dog|cat|pets?|tenant|occupied|lockbox|gate code|hoa|no work|before \d|after \d|weekends?|" \
        r"quiet hours|asbestos|mold|lead paint|gas smell)\b"


def mock_suggest(p: dict) -> dict:
    notes = p.get("notes") or ""
    on = {c["key"]: c for c in p.get("catalog", [])}
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", notes) if len(s.strip()) > 3]
    add, note, watch, used = [], [], [], set()
    for sent in sentences:
        low = sent.lower()
        if re.search(WATCH, low):
            watch.append(sent)
        for pat, key in RULES:
            if key in used or key not in on or not re.search(pat, low):
                continue
            used.add(key)
            if on[key]["on_plan"]:
                if on[key]["trade"]:
                    note.append({"item": key, "vendor_note": sent, "reason": "From your notes."})
            else:
                add.append({"item": key, "reason": f"Your notes say: \"{sent[:160]}\"",
                            "vendor_note": sent if on[key]["trade"] else ""})
            break
    return {"summary": "", "add": add, "note": note, "watch": watch[:MAX_EACH]}
