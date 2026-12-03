"""Writes the coordinator's own messages (follow-ups, check-ins, the morning digest).

`draft()` sends the prompt from `real_agent/prompts/` plus the facts for one message to the model
(Claude, or the rule-based stand-in without an API key) and gets back a subject and body through
the `write_message` tool. Code then:

  1. checks that every dollar amount and calendar date in the body appears in the facts, and
     falls back to the plain template if not (so the model can't invent a price or a date);
  2. caps texts at a safe length;
  3. appends the agent's signature and assistant note itself.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from real_agent import prompts

log = logging.getLogger("real_agent.writer")
SMS_MAX = 480

WRITE_TOOL = {
    "name": "write_message",
    "description": "Return the message to send.",
    "input_schema": {
        "type": "object",
        "properties": {
            "subject": {"type": ["string", "null"], "description": "Email subject, or null for a text."},
            "body": {"type": "string", "description": "The message text, without a signature."},
        },
        "required": ["subject", "body"],
    },
}


@dataclass
class Draft:
    subject: str | None
    body: str  # with signature added
    source: str  # model | template | template_after_guardrail
    prompt_version: str
    problems: list[str]


# --- templates: what the stand-in writes, and the fallback when a draft fails the checks ----------

def template(kind: str, ctx: dict) -> dict:
    f, ch = ctx["facts"], ctx.get("channel", "email")
    first = f.get("vendor_first") or "there"
    if kind == "followup":
        if f.get("nth", 1) >= 2:
            body = (f"Hi {first}, checking one last time on {f['job_lower']} at {f['address']}. If the timing "
                    f"doesn't work for you this round, no problem, I'll line up someone else. Could you let me "
                    f"know either way?")
        else:
            body = (f"Hi {first}, just following up on my note about {f['job_lower']} at {f['address']}. "
                    f"Could you send a price and your earliest date when you get a chance?")
        subject = None if ch == "sms" else f"Re: {f.get('original_subject') or f['job'] + ' at ' + f['address']}"
        return {"subject": subject, "body": body}
    if kind == "checkin":
        access = f" Access: {f['access']}" if f.get("access") else ""
        body = (f"Hi {first}, checking in about tomorrow, {f['visit_day']}, for {f['job_lower']} at "
                f"{f['address']}.{access} Could you reply to confirm you're still on?")
        return {"subject": None if ch == "sms" else f"Tomorrow: {f['job']} at {f['address']}", "body": body}
    if kind == "digest":
        return {"subject": f.get("subject"), "body": _digest_text(f, ch)}
    raise ValueError(f"No template for {kind}")


def _digest_text(f: dict, channel: str) -> str:
    sections = [("Needs you", f.get("needs_you") or []), ("Visits today", f.get("today") or []),
                ("Heads-up", f.get("heads_up") or []), ("Done since yesterday", f.get("done") or [])]
    if channel == "sms":
        n = len(f.get("needs_you") or [])
        first = (f.get("needs_you") or f.get("heads_up") or [None])[0]
        if not n and not first:
            return f"Good morning {f['realtor_first']}. Nothing needs you today."
        return (f"Good morning {f['realtor_first']}. {n} thing{'s' if n != 1 else ''} need{'s' if n == 1 else ''} you"
                f"{', ' + str(len(f.get('today') or [])) + ' visits today' if f.get('today') else ''}."
                + (f" First: {first}" if first else ""))
    lines = [f"Good morning {f['realtor_first']}. Here's {f['date_text']}."]
    if not any(items for _, items in sections):
        lines.append("\nNothing needs you today.")
    for label, items in sections:
        if items:
            lines.append(f"\n{label}")
            lines.extend(f"- {i}" for i in items)
    return "\n".join(lines)


# --- guardrails ----------------------------------------------------------------------------

_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.\d\d)?")
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_DATE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b|\b(\d{1,2})/(\d{1,2})\b", re.I)


def _money(text: str) -> set[int]:
    return {int(m.group(1).replace(",", "")) for m in _MONEY.finditer(text)}


def _dates(text: str) -> set[tuple[int, int]]:
    out = set()
    for m in _DATE.finditer(text):
        if m.group(1):
            out.add((_MONTHS.index(m.group(1).lower()[:3]) + 1, int(m.group(2))))
        else:
            out.add((int(m.group(3)), int(m.group(4))))
    for iso in re.findall(r"\b\d{4}-(\d{2})-(\d{2})\b", text):
        out.add((int(iso[0]), int(iso[1])))
    return out


def check(body: str, facts: dict, channel: str) -> list[str]:
    source = json.dumps(facts, default=str)
    problems = []
    extra_money = _money(body) - _money(source)
    if extra_money:
        problems.append("price not in the facts: " + ", ".join(f"${m:,}" for m in sorted(extra_money)))
    extra_dates = _dates(body) - _dates(source)
    if extra_dates:
        problems.append("date not in the facts: " + ", ".join(f"{m}/{d}" for m, d in sorted(extra_dates)))
    if not body.strip():
        problems.append("empty")
    if channel == "sms" and len(body) > SMS_MAX:
        problems.append(f"text is {len(body)} characters")
    return problems


def _sign(ctx: dict, body: str) -> str:
    r = ctx.get("realtor") or {}
    if ctx.get("audience") == "realtor":
        return body
    parts = [body.rstrip()]
    if ctx.get("channel") == "sms":
        parts.append(f"- {(r.get('name') or '').split()[0]}" if r.get("name") else "")
        return " ".join(p for p in parts if p)
    if r.get("signature") or r.get("name"):
        parts.append(r.get("signature") or r.get("name"))
    if r.get("ai_disclosure"):
        parts.append(r["ai_disclosure"])
    return "\n\n".join(parts)


def draft(llm, settings, kind: str, ctx: dict) -> Draft:
    """ctx: {facts: {...}, realtor: {name, tone, signature, ai_disclosure}, channel, audience}"""
    from real_agent.inbox.llm import call_structured

    channel = ctx.get("channel", "email")
    version = prompts.version(kind)
    payload = {"kind": kind, "channel": channel, "facts": ctx["facts"],
               "voice": (ctx.get("realtor") or {}).get("tone")}
    source = "model"
    try:
        out, _ = call_structured(llm, settings, system=prompts.system_for(kind), user=json.dumps(payload, default=str),
                                 tool=WRITE_TOOL, max_tokens=900)
        body, subject = (out.get("body") or "").strip(), out.get("subject")
        problems = check(body, ctx["facts"], channel)
    except Exception as e:  # a failed call must not stop the loop
        log.warning("draft %s failed: %s", kind, e)
        body, subject, problems = "", None, [f"model call failed: {e}"]
    if problems:
        log.info("draft %s fell back to the template: %s", kind, "; ".join(problems))
        t = template(kind, ctx)
        body, subject, source = t["body"], t["subject"], "template_after_guardrail"
    if channel == "sms":
        subject = None
    elif not subject:
        subject = template(kind, ctx)["subject"]
    return Draft(subject, _sign(ctx, body), source, version, problems)
