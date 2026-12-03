# Prompts

What Claude is told, one file per job. Loaded by `real_agent.prompts.load()`.

| File | Used for | Called from |
| --- | --- | --- |
| `coordinator.md` | Who the agent is and the rules it never breaks. Sent with every writing call. | `app/writer.py` |
| `followup.md` | Nudging a vendor who hasn't answered a quote request | `app/proactive.py` |
| `checkin.md` | The day-before message to a booked vendor | `app/proactive.py` |
| `digest.md` | The realtor's morning summary | `app/proactive.py` |
| `vendor_reply.md` | Reading a vendor's reply into price, date and intent | `app/vendor_inbox.py` |
| `playbook.md` | Plain-English description of the proactive loop (for people; the code is the source of truth) | not sent |

How a call is built: system = `coordinator.md` + the task file. The user message is JSON with the
facts for this one message (names, dates, prices, the realtor's tone). Claude answers by calling a
tool, so the reply is structured, not free text.

Guardrails that don't depend on the prompt (in `app/writer.py`):
- The signature and the assistant note are added by code, never written by the model.
- Every dollar amount and calendar date in a draft must appear in the facts. If not, the draft is
  thrown away and a plain template is used instead, and the event is logged.
- Texts are capped in length.

Without `ANTHROPIC_API_KEY`, a rule-based stand-in answers the same calls with templates, so the
whole loop runs in test mode. With the key set, the same prompts go to Claude unchanged.
