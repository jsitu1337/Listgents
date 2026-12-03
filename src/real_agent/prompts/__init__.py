"""Prompts: the instructions Claude gets on each call, kept as markdown next to the code.

Edit the .md files to change how the agent writes; no code change needed. Each call sends
`coordinator.md` (who the agent is and its hard rules) followed by the file for the task at hand.
The facts for that call (names, dates, prices, the realtor's voice) are sent separately as data,
so the prompts never contain customer information.

`version(name)` is a short hash logged with every draft, so a change in wording can be traced to
the messages it produced.
"""

from __future__ import annotations

import hashlib
from functools import lru_cache
from importlib import resources


@lru_cache(maxsize=None)
def load(name: str) -> str:
    return (resources.files(__package__) / f"{name}.md").read_text(encoding="utf-8").strip()


def system_for(task: str) -> str:
    return load("coordinator") + "\n\n---\n\n" + load(task)


def version(task: str) -> str:
    return hashlib.sha1(system_for(task).encode()).hexdigest()[:8]
