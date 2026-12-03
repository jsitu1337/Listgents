"""Date formatting that works the same on Windows, macOS and Linux.

`strftime("%-d")` (no leading zero) is a glibc/BSD extension; Windows raises
"Invalid format string". Use `fmt(d, "%b %-d")` instead of `d.strftime(...)` or
f"{d:%b %-d}" anywhere a no-padding code is needed.
"""

from __future__ import annotations

from datetime import date, datetime

_NOPAD = {
    "%-d": lambda d: str(d.day),
    "%-m": lambda d: str(d.month),
    "%-H": lambda d: str(d.hour),
    "%-I": lambda d: str(d.hour % 12 or 12),
    "%-M": lambda d: str(d.minute),
}


def fmt(d: date | datetime | None, pattern: str) -> str:
    if d is None:
        return ""
    for code, value in _NOPAD.items():
        if code in pattern:
            pattern = pattern.replace(code, value(d))
    return d.strftime(pattern)
