# Real

An AI agent layer for realtors. It reads the data in a realtor's CRM and
turns it into short, usable summaries: who needs a call today, where each
deal stands, which leads have gone quiet, and everything about one client.

The goal is to fit inside the workflows and CRMs realtors already use rather
than ask them to adopt a new system. This first version is **read-only**.

## How it works

```
question ──► RealtorAgent (Claude) ──► tools ──► CRMConnector ──► CRM data
                    ▲                     │
                    └──── tool results ◄──┘
```

- **`connectors/`**: one adapter per CRM, all mapping onto a shared data
  model (`models.py`: Contact, Activity, Listing, Deal). For now there is
  `JsonCRMConnector`, which reads fictional sample data from
  `data/sample_crm.json`. Real CRMs plug in by subclassing `CRMConnector`.
- **`tools.py`**: read-only tools Claude can call: `search_contacts`,
  `get_contact_details`, `list_recent_activity`, `list_listings`, `list_deals`.
- **`agent.py`**: the agent loop, system prompt and ready-made requests
  (`brief`, `pipeline`, `stale`). It keeps conversation history, so
  follow-up questions work.
- **`cli.py`**: command line interface.

## Quick start

```bash
pip install -e ".[dev]"
cp .env.example .env        # add your ANTHROPIC_API_KEY

# The sample data is dated late Nov 2026; pin "today" so the dates line up.
real-agent --today 2026-12-01 brief
real-agent --today 2026-12-01 stale
real-agent --today 2026-12-01 contact "Linda Park"
real-agent --today 2026-12-01 ask "Who is looking in Alameda under 1.2M?"
real-agent --today 2026-12-01 chat
```

Add `-v` to see which tools were called and how many tokens were used.

Run the tests (no API key needed; they use a fake client):

```bash
pytest
```

## Roadmap

1. **Read and summarize** (this version): briefings, contact summaries, stale lead detection.
2. **Real CRM connectors**: e.g. Follow Up Boss, kvCORE/BoldTrail, Lofty, plus email and calendar.
3. **Drafting**: follow-up emails and texts in the realtor's voice, for them to review.
4. **Approved actions**: log activities, update stages and send messages, each behind a human-approval step.
5. **Proactive mode**: scheduled briefings and alerts (deadlines, quiet leads, new inbound).
