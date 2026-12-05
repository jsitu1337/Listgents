"""Notes and inspection reports about a home: reading them, suggesting prep, applying and dismissing."""

import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import TODAY, db_with_demo, make_client, task  # noqa: E402

from listgents.app import coordinator as co  # noqa: E402
from listgents.app import listing_context as lc  # noqa: E402
from listgents.app.config import AppConfig  # noqa: E402
from listgents.app.db import Action, CoordListing  # noqa: E402
from listgents.app.service import Services  # noqa: E402

NOTES = ("Roof is about 20 years old and leaked in the back bedroom last winter. Seller is leaving the garage "
         "full of furniture. Scuffed walls in the hallway and stairs. Dog at home on weekdays.")


def tiny_pdf(text: str) -> bytes:
    """A one-page PDF with real text, no libraries needed."""
    stream = f"BT /F1 12 Tf 50 750 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def setup():
    s, alex = db_with_demo()
    l = co.create_listing(s, alex, address="401 Kitty Hawk Rd", city="Alameda",
                          target_live=TODAY + timedelta(days=30), scope={"paint", "inspection"}, today=TODAY,
                          draft_requests=False)
    return s, alex, l, Services.from_config(AppConfig())


def test_reads_notes_into_suggestions():
    s, alex, l, svc = setup()
    lc.add_text(l, NOTES)
    lc.read(s, svc, alex, l)
    got = {(i["kind"], i["key"]) for i in lc.open_suggestions(l)}
    assert ("add", "roof_repair") in got and ("add", "junk") in got
    assert ("note", "paint") in got  # paint is already on the plan: details for the painter instead
    assert any(i["kind"] == "watch" and "Dog" in i["reason"] for i in lc.open_suggestions(l))
    assert all(k not in ("paint", "inspection") for kind, k in got if kind == "add")


def test_model_output_is_checked():
    s, alex, l, _ = setup()
    summary, out = lc._clean({"summary": "x", "add": [
        {"item": "paint", "reason": "already on"}, {"item": "nope", "reason": "?"},
        {"item": "live", "reason": "core"}, {"item": "windows", "reason": "dirty", "vendor_note": "Hard water spots"},
        {"item": "windows", "reason": "dup"}],
        "note": [{"item": "windows", "vendor_note": "Second floor too"}, {"item": "sewer", "vendor_note": "x"},
                 {"item": "inspection", "vendor_note": ""}],
        "watch": ["Tenant until the 10th", ""]}, s, l)
    assert [(o["kind"], o["key"]) for o in out] == [("add", "windows"), ("watch", None)]
    assert out[0]["note"] == "Hard water spots"


def test_apply_add_puts_task_on_plan_with_vendor_details():
    s, alex, l, svc = setup()
    lc.add_text(l, NOTES)
    lc.read(s, svc, alex, l)
    (roof,) = [i for i in lc.open_suggestions(l) if i["key"] == "roof_repair"]
    msg = lc.apply(s, alex, l, roof["id"], TODAY, note="Leak over the back bedroom ceiling. Roof about 20 years old.")
    assert "Added roof repairs to the plan" in msg
    t = task(s, l, "roof_repair")
    assert t.status == "todo" and t.notes == "Leak over the back bedroom ceiling. Roof about 20 years old."
    reqs = s.scalars(select(Action).where(Action.task_id == t.id, Action.kind == "quote_request")).all()
    assert reqs and "Leak over the back bedroom ceiling" in reqs[0].body
    assert lc.apply(s, alex, l, roof["id"], TODAY) == "Already done."
    assert task(s, l, "paint").status == "todo"  # the rest of the plan is untouched


def test_apply_note_and_dismiss_and_reread_keeps_history():
    s, alex, l, svc = setup()
    lc.add_text(l, NOTES)
    lc.read(s, svc, alex, l)
    (note,) = [i for i in lc.open_suggestions(l) if i["kind"] == "note"]
    lc.apply(s, alex, l, note["id"], TODAY)
    assert "Scuffed walls" in task(s, l, "paint").notes
    (junk,) = [i for i in lc.open_suggestions(l) if i["key"] == "junk"]
    lc.dismiss(s, alex, l, junk["id"])
    assert all(i["key"] != "junk" for i in lc.open_suggestions(l))
    lc.read(s, svc, alex, l)  # reading again doesn't re-suggest the note already applied
    assert not [i for i in lc.open_suggestions(l) if i["kind"] == "note" and i["key"] == "paint"]
    assert {i["status"] for i in l.context_suggestions} >= {"applied", "dismissed", "new"}


def test_pdf_and_bad_files():
    text = lc.extract_text("report.pdf", tiny_pdf("Peeling exterior paint on the south side."))
    assert "Peeling exterior paint" in text
    with pytest.raises(lc.ContextError, match="PDF or a text file"):
        lc.extract_text("photo.jpg", b"\xff\xd8\xff")
    with pytest.raises(lc.ContextError, match="open that PDF"):
        lc.extract_text("broken.pdf", b"%PDF-1.4 nonsense")
    l = CoordListing(address="1 A St")
    with pytest.raises(lc.ContextError, match="more than the coordinator can read"):
        lc.add_text(l, "x" * (lc.MAX_CHARS + 1))


def test_routes(tmp_path):
    app, c, token = make_client(tmp_path)
    r = c.post("/listings/new", data={"csrf_token": token, "address": "401 Kitty Hawk Rd", "city": "Alameda",
                                      "scope": ["paint"], "target_live": (TODAY + timedelta(days=30)).isoformat(),
                                      "context": "Seller is leaving the garage full of furniture."},
               files={"context_file": ("inspection.pdf", tiny_pdf("Roof leak at the rear bedroom ceiling, active staining noted."), "application/pdf")},
               follow_redirects=False)
    assert "read=1" in r.headers["location"]
    lid = r.headers["location"].split("/")[2].split("?")[0]
    page = c.get(f"/listings/{lid}").text
    assert "About this home" in page and "Add roof repairs" in page and "Add junk haul-away" in page
    assert "--- From inspection.pdf ---" in page  # the report text is kept with the notes
    with app.state.db.session() as s:
        ideas = {i["key"]: i["id"] for i in lc.open_suggestions(s.get(CoordListing, lid))}
    r = c.post(f"/listings/{lid}/context/{ideas['junk']}/apply", data={"csrf_token": token,
                                                                       "note": "Garage full of furniture."})
    assert "Added junk haul-away to the plan" in r.text
    r = c.post(f"/listings/{lid}/context/{ideas['roof_repair']}/dismiss", data={"csrf_token": token})
    assert "Dismissed." in r.text and "Add roof repairs" not in r.text
    r = c.post(f"/listings/{lid}/context", data={"csrf_token": token, "context": "Scuffed walls in the hallway."})
    assert "suggestion" in r.text and "Tell the painter" in r.text
    r = c.post(f"/listings/{lid}/context", data={"csrf_token": token, "context": ""})
    assert "Notes cleared." in r.text
    r = c.post(f"/listings/{lid}/context", data={"csrf_token": token, "context": "x"},
               files={"context_file": ("pic.jpg", b"\xff\xd8\xff", "image/jpeg")})
    assert "Upload a PDF or a text file" in r.text
