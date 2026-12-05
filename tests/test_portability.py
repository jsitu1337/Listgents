"""Windows compatibility: no platform-only strftime codes anywhere in the app."""

import re
from datetime import date, datetime
from pathlib import Path

from listgents.dates import fmt

SRC = Path(__file__).resolve().parents[1] / "src" / "listgents"


def test_fmt_without_padding():
    assert fmt(date(2026, 12, 9), "%a %b %-d") == "Wed Dec 9"
    assert fmt(datetime(2026, 3, 5, 7, 4), "%-m/%-d %-I:%M %p") == "3/5 7:04 AM"
    assert fmt(datetime(2026, 3, 5, 0, 30), "%-I:%M %p") == "12:30 AM"
    assert fmt(None, "%b %-d") == ""


def test_no_unportable_strftime_codes():
    """`%-d` and friends crash on Windows ("Invalid format string"); route them through fmt()."""
    bad = []
    for p in list(SRC.rglob("*.py")) + list(SRC.rglob("*.html")):
        if p.name == "dates.py":
            continue
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"%-[a-zA-Z]", line) and "fmt(" not in line and "|fmt" not in line and "|local(" not in line:
                bad.append(f"{p.relative_to(SRC)}:{n}: {line.strip()}")
    assert bad == [], "Use listgents.dates.fmt instead:\n" + "\n".join(bad)
